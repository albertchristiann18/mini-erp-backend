from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from django.db.models import Max, Q, Sum
from django.utils import timezone

from apps.finance.models import AccountsPayable, PurchaseOrderUpcomingEntry
from apps.finance.report_selectors import sales_postings
from apps.finance.services.period_service import COMPANY_TZ, period_bounds, period_for
from apps.inventory.models import ProductCogs, StockMovement, StockValueEntry
from apps.marketplace.models import BusinessEntity
from core.models import Company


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


def financial_position_stock_rows(
    company: Company,
    entity: BusinessEntity,
    start: datetime,
    end: datetime,
    *,
    include_receipts: bool,
) -> dict[str, list[StockRow]]:
    rows: dict[str, list[StockRow]] = {"Inventory": [], "Upcoming Inventory": []}
    kinds = PurchaseOrderUpcomingEntry.Kind
    entries = (
        PurchaseOrderUpcomingEntry.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity=entity,
            occurred_at__gt=start,
            occurred_at__lte=end,
            kind__in=[
                kinds.GOODS_PAYMENT,
                kinds.FREIGHT_PAYMENT,
                kinds.SUPPLIER_REFUND,
                kinds.CREDIT_IN,
                kinds.CREDIT_OUT,
                kinds.GOODS_SPREAD,
            ],
        )
        .select_related("purchase_order")
        .order_by("occurred_at", "id")
    )
    for entry in entries:
        if entry.amount:
            entry_row: StockRow = {
                "timestamp": entry.occurred_at,
                "label": f"{entry.purchase_order.purchase_order_number}: {entry.get_kind_display()}",
                "amount": entry.amount,
            }
            rows["Upcoming Inventory"].append(entry_row)
            if entry.kind == kinds.GOODS_SPREAD:
                rows["Inventory"].append(
                    {
                        "timestamp": entry.occurred_at,
                        "label": entry_row["label"],
                        "amount": -entry.amount,
                    }
                )
    if include_receipts:
        # shortcut: spread mutates receipt cost, use dated valuation records when available
        spread_detail_ids = PurchaseOrderUpcomingEntry.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity=entity,
            kind=kinds.GOODS_SPREAD,
            detail__isnull=False,
        ).values("detail_id")
        layers = (
            ProductCogs.objects.filter(
                company=company,
                buying_entity=entity,
                purchase_order_detail__purchase_order__company=company,
                purchase_order_detail__purchase_order__buying_entity=entity,
                cdate__gt=start,
                cdate__lte=end,
            )
            .exclude(purchase_order_detail__in=spread_detail_ids)
            .select_related("purchase_order_detail__purchase_order")
            .order_by("cdate", "id")
        )
        for layer in layers:
            if layer.purchase_order_detail is None:
                continue
            amount = (
                layer.original_cost
                if layer.original_cost is not None
                else layer.cogs_amount * layer.original_qty
            )
            if amount:
                receipt_row: StockRow = {
                    "timestamp": layer.cdate,
                    "label": f"{layer.purchase_order_detail.purchase_order.purchase_order_number}: Receipt",
                    "amount": amount,
                }
                rows["Inventory"].append(receipt_row)
                rows["Upcoming Inventory"].append(
                    {"timestamp": layer.cdate, "label": receipt_row["label"], "amount": -amount}
                )
    for (_, channel), posting in sales_postings(company, [entity], start, end).items():
        amount = -sum(
            (
                posting.get(key, Decimal("0"))
                for key in ("confirmed_cogs", "cancellation_cogs", "returned_cogs")
            ),
            Decimal("0"),
        )
        if amount:
            rows["Inventory"].append(
                {"timestamp": None, "label": f"Sales COGS {channel}", "amount": amount}
            )
    for movement in StockMovement.objects.filter(
        company=company,
        reason=StockMovement.AdjustmentReason.ENDORSE,
        occurred_at__gt=start,
        occurred_at__lte=end,
    ):
        for valuation in movement.valuation_by_entity:
            if valuation["entity_id"] == str(entity.pk) and Decimal(valuation["amount"]):
                rows["Inventory"].append(
                    {
                        "timestamp": movement.occurred_at,
                        "label": "Endorse",
                        "amount": Decimal(valuation["amount"]),
                    }
                )
    for block in rows.values():
        block.sort(key=lambda row: (row["timestamp"] or end, row["label"], row["amount"]))
    return rows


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
    until_period = rows.filter(owner_period__lte=period)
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
    paid = {
        (str(row["purchase_order__buying_entity_id"]), str(row["purchase_order_id"])): row["total"]
        for row in PurchaseOrderUpcomingEntry.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity__in=entities,
            occurred_at__lte=cutoff,
        )
        .exclude(kind=PurchaseOrderUpcomingEntry.Kind.GOODS_SPREAD)
        .values("purchase_order__buying_entity_id", "purchase_order_id")
        .annotate(total=Sum("amount"))
        .order_by()
    }
    received = {
        (str(row["owner_id"]), str(row["purchase_order_detail__purchase_order_id"])): row["total"]
        for row in until_period.filter(purchase_order_detail__isnull=False)
        .values("owner_id", "purchase_order_detail__purchase_order_id")
        .annotate(total=Sum("received_cost"))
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
    for entity_id, stock in result.items():
        total = totals.get(entity_id)
        if total and total["starting_at"]:
            stock["available_from"] = total["starting_at"].astimezone(COMPANY_TZ).date().isoformat()
            if total["starting_period"] > period:
                continue
        stock["inventory"] = (total and total["inventory"]) or Decimal("0")
        stock["upcoming_inventory"] = sum(
            (
                max(Decimal("0"), amount - received.get(key, Decimal("0")))
                for key, amount in paid.items()
                if key[0] == entity_id
            ),
            Decimal("0"),
        )
        # Per order, so an overpaid order never offsets another order's debt.
        stock["supplier_payable"] = sum(
            (
                max(Decimal("0"), received[key] - paid.get(key, Decimal("0")) - plain)
                for key, plain in plain_paid.items()
                if key[0] == entity_id and key in received
            ),
            Decimal("0"),
        )
    return result
