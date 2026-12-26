from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from django.db.models import Max, Q, QuerySet, Sum
from django.utils import timezone

from apps.finance.models import AccountsPayable, PurchaseOrderUpcomingEntry
from apps.finance.services.period_service import COMPANY_TZ, period_bounds, period_for
from apps.inventory.models import StockMovement, StockValueEntry
from apps.marketplace.models import BusinessEntity
from apps.sales.models import SalesOrderItem
from core.models import Company

INVENTORY_BLOCK = "Inventory"
UPCOMING_BLOCK = "Upcoming Inventory"
STARTING_LABEL = StockValueEntry.Cause.STARTING_BALANCE.label


class StockRow(TypedDict):
    timestamp: datetime | None
    label: str
    amount: Decimal


class EntityStock(TypedDict):
    inventory: Decimal | None
    upcoming_inventory: Decimal | None
    # Owed for goods received and not fully paid.
    supplier_payable: Decimal | None
    # WIB date of the entity's starting balance, also when this month has values.
    available_from: str | None


def _money_entries(
    company: Company, entities: list[BusinessEntity], until: datetime
) -> QuerySet[PurchaseOrderUpcomingEntry]:
    """Supplier money that makes up Upcoming Inventory, up to `until`."""
    return PurchaseOrderUpcomingEntry.objects.filter(
        company=company,
        purchase_order__company=company,
        purchase_order__buying_entity__in=entities,
        occurred_at__lte=until,
    ).exclude(kind=PurchaseOrderUpcomingEntry.Kind.GOODS_SPREAD)


def _order_balances(
    company: Company,
    entities: list[BusinessEntity],
    until: datetime,
    values: QuerySet[StockValueEntry],
    received: set[tuple[str, str]] | None = None,
) -> defaultdict[tuple[str, str, str], Decimal]:
    """Money up to `until` less received cost in `values`, per (entity, order id, order number).

    Upcoming Inventory is these balances with each one floored at zero.
    `received`, when given, collects the (entity, order id) pairs that have received goods.
    """
    balances: defaultdict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    for row in (
        _money_entries(company, entities, until)
        .values(
            "purchase_order__buying_entity_id",
            "purchase_order_id",
            "purchase_order__purchase_order_number",
        )
        .annotate(total=Sum("amount"))
        .order_by()
    ):
        key = (
            str(row["purchase_order__buying_entity_id"]),
            str(row["purchase_order_id"]),
            row["purchase_order__purchase_order_number"],
        )
        balances[key] += row["total"]
    for row in (
        values.filter(purchase_order_detail__purchase_order_id__isnull=False)
        .values(
            "owner_id",
            "purchase_order_detail__purchase_order_id",
            "purchase_order_detail__purchase_order__purchase_order_number",
        )
        .annotate(total=Sum("received_cost"))
        .order_by()
    ):
        key = (
            str(row["owner_id"]),
            str(row["purchase_order_detail__purchase_order_id"]),
            row["purchase_order_detail__purchase_order__purchase_order_number"],
        )
        balances[key] -= row["total"]
        if received is not None:
            received.add(key[:2])
    return balances


def _shortfall(balance: Decimal) -> Decimal:
    """What the zero floor adds back to one order's balance."""
    return max(Decimal("0"), -balance)


def financial_position_stock_rows(
    company: Company,
    entities: list[BusinessEntity],
    period: str,
    stocks: dict[str, EntityStock],
) -> dict[str, dict[str, list[StockRow]]]:
    """Inventory and Upcoming Inventory ledger rows per entity id, for one month."""
    start, end = period_bounds(company, period)
    values = StockValueEntry.objects.filter(company=company, owner__in=entities)
    month = list(
        values.filter(owner_period=period)
        .values(
            "owner_id",
            "cause",
            "source_id",
            "occurred_at",
            "purchase_order_detail__purchase_order_id",
            "purchase_order_detail__purchase_order__purchase_order_number",
        )
        .annotate(remaining=Sum("remaining_cost"), received=Sum("received_cost"))
        .order_by()
    )
    cause = StockValueEntry.Cause
    sale_causes = (cause.SALE, cause.CANCEL, cause.RETURN)
    items = {
        str(item_id): (seller_id, channel_id)
        for item_id, seller_id, channel_id in SalesOrderItem.objects.filter(
            company=company,
            pk__in={row["source_id"] for row in month if row["cause"] in sale_causes},
        ).values_list("pk", "business_entity_id", "sales_order__sales_channel_id")
    }
    endorsements = {
        str(movement_id)
        for movement_id in StockMovement.objects.filter(
            company=company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            pk__in={row["source_id"] for row in month if row["cause"] == cause.ADJUSTMENT},
        ).values_list("pk", flat=True)
    }
    # The month holding the entity's starting balance has no opening figure.
    starting = {str(row["owner_id"]) for row in month if row["cause"] == cause.STARTING_BALANCE}
    # Keyed by (entity, block, label, timestamp, source): source keeps single events apart.
    amounts: defaultdict[tuple[str, str, str, datetime | None, str], Decimal] = defaultdict(Decimal)
    kinds = PurchaseOrderUpcomingEntry.Kind
    adjustment_kinds = (kinds.SHORT_RECEIPT_LOSS, kinds.CREDIT_WRITE_OFF, kinds.CREDIT_CONFIRMED)

    now = timezone.now()
    at_start = _order_balances(
        company, entities, min(start, now), values.filter(owner_period__lt=period)
    )
    at_end = _order_balances(
        company, entities, min(end, now), values.filter(owner_period__lte=period)
    )
    for (entity_id, _, _), balance in at_start.items():
        if entity_id in starting:
            amounts[entity_id, UPCOMING_BLOCK, STARTING_LABEL, None, ""] += balance
    for row in (
        values.filter(owner_period__lt=period)
        .values("owner_id")
        .annotate(remaining=Sum("remaining_cost"))
        .order_by()
    ):
        entity_id = str(row["owner_id"])
        if entity_id in starting:
            amounts[entity_id, INVENTORY_BLOCK, STARTING_LABEL, None, ""] += row["remaining"]

    for entry in (
        _money_entries(company, entities, min(end, now))
        .filter(occurred_at__gt=start)
        .select_related("purchase_order")
    ):
        entity_id = str(getattr(entry.purchase_order, "buying_entity_id"))
        label = (
            "Adjustment"
            if entry.kind in adjustment_kinds
            else f"{entry.purchase_order.purchase_order_number}: {entry.get_kind_display()}"
        )
        amounts[entity_id, UPCOMING_BLOCK, label, entry.occurred_at, str(entry.pk)] += entry.amount

    for row in month:
        entity_id = str(row["owner_id"])
        order_id = row["purchase_order_detail__purchase_order_id"]
        number = row["purchase_order_detail__purchase_order__purchase_order_number"]
        timestamp: datetime | None = row["occurred_at"]
        label = cause(row["cause"]).label
        if row["cause"] == cause.STARTING_BALANCE:
            label, timestamp = STARTING_LABEL, None
        elif row["cause"] in sale_causes:
            seller_id, channel_id = items.get(row["source_id"], (None, ""))
            if seller_id is not None and str(seller_id) != entity_id:
                label, timestamp = "Stock transfer", end
            else:
                label, timestamp = f"Sales COGS {channel_id}".rstrip(), None
        else:
            if row["cause"] == cause.ADJUSTMENT and row["source_id"] in endorsements:
                label = "Endorse"
            elif row["cause"] == cause.GOODS_SETTLEMENT:
                label = kinds.GOODS_SPREAD.label
            if number and row["cause"] in (
                cause.RECEIPT,
                cause.RECEIPT_CORRECTION,
                cause.GOODS_SETTLEMENT,
                cause.FREIGHT_SETTLEMENT,
            ):
                label = f"{number}: {label}"
        source = row["source_id"] if row["cause"] == cause.ADJUSTMENT else ""
        amounts[entity_id, INVENTORY_BLOCK, label, timestamp, source] += row["remaining"]
        if order_id is None:
            continue
        amounts[entity_id, UPCOMING_BLOCK, label, timestamp, source] -= row["received"]

    # Upcoming never goes below zero per purchase order, so rows add back the change in shortfall.
    for key, balance in at_end.items():
        entity_id, _, number = key
        # No closing figure (before the starting balance, or a future month): nothing to tie to.
        if stocks[entity_id]["upcoming_inventory"] is None:
            continue
        change = _shortfall(balance)
        if entity_id not in starting:
            change -= _shortfall(at_start.get(key, Decimal("0")))
        if change:
            label = f"{number}: Received before payment"
            amounts[entity_id, UPCOMING_BLOCK, label, None, ""] += change

    result: dict[str, dict[str, list[StockRow]]] = {
        str(entity.pk): {INVENTORY_BLOCK: [], UPCOMING_BLOCK: []} for entity in entities
    }
    for (entity_id, block, label, timestamp, _), amount in amounts.items():
        if amount:
            result[entity_id][block].append(
                {"timestamp": timestamp, "label": label, "amount": amount}
            )
    for blocks in result.values():
        for rows in blocks.values():
            rows.sort(key=lambda row: (row["timestamp"] or end, row["label"], row["amount"]))
    return result


def financial_position_stock(
    company: Company, entities: list[BusinessEntity], period: str
) -> dict[str, EntityStock]:
    """Month-end stock and supplier debt per entity, keyed by entity id."""
    result: dict[str, EntityStock] = {
        str(entity.pk): {
            "inventory": None,
            "upcoming_inventory": None,
            "supplier_payable": None,
            "available_from": None,
        }
        for entity in entities
    }
    now = timezone.now()
    if period > period_for(company, now):
        return result
    cutoff = min(period_bounds(company, period)[1], now)
    rows = StockValueEntry.objects.filter(company=company, owner__in=entities)
    # owner_period, not occurred_at: rows written after a close move on, so a closed month holds.
    starting = Q(cause=StockValueEntry.Cause.STARTING_BALANCE)
    totals = {
        str(row["owner_id"]): row
        for row in rows.values("owner_id")
        .annotate(
            inventory=Sum("remaining_cost", filter=Q(owner_period__lte=period)),
            starting_period=Max("owner_period", filter=starting),
            starting_at=Max("occurred_at", filter=starting),
        )
        .order_by()
    }
    # Payments with a finance action are already in the entries; the others are only here.
    plain_paid = {
        (str(row["purchase_order__buying_entity_id"]), str(row["purchase_order_id"])): row["total"]
        for row in AccountsPayable.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity__in=entities,
        )
        .values("purchase_order__buying_entity_id", "purchase_order_id")
        .annotate(
            total=Sum(
                "payments__amount",
                filter=Q(
                    payments__company=company,
                    payments__finance_action__isnull=True,
                    payments__payment_date__lte=cutoff.astimezone(COMPANY_TZ).date(),
                ),
                default=Decimal("0"),
            )
        )
        .order_by()
    }
    received: set[tuple[str, str]] = set()
    balances = _order_balances(
        company, entities, cutoff, rows.filter(owner_period__lte=period), received
    )
    for entity_id, stock in result.items():
        total = totals.get(entity_id)
        if total and total["starting_at"]:
            stock["available_from"] = total["starting_at"].astimezone(COMPANY_TZ).date().isoformat()
            if total["starting_period"] > period:
                continue
        stock["inventory"] = (total and total["inventory"]) or Decimal("0")
        stock["upcoming_inventory"] = sum(
            (
                max(Decimal("0"), balance)
                for key, balance in balances.items()
                if key[0] == entity_id
            ),
            Decimal("0"),
        )
        # Per order, so an overpaid order never offsets another order's debt.
        stock["supplier_payable"] = sum(
            (
                max(Decimal("0"), -balance - plain_paid[(owner, order)])
                for (owner, order, _), balance in balances.items()
                if owner == entity_id
                and (owner, order) in plain_paid
                and (owner, order) in received
            ),
            Decimal("0"),
        )
    return result
