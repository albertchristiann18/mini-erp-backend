from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.finance.models import PurchaseOrderUpcomingEntry
from apps.finance.report_selectors import sales_postings
from apps.inventory.models import ProductCogs, StockMovement
from apps.marketplace.models import BusinessEntity
from core.models import Company


class StockRow(TypedDict):
    timestamp: datetime | None
    label: str
    amount: Decimal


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


def financial_position_stock(company: Company, entity: BusinessEntity) -> dict[str, Decimal]:
    money = DecimalField(max_digits=28, decimal_places=2)
    layers = ProductCogs.objects.filter(company=company, buying_entity=entity)
    inventory = layers.filter(is_active=True).aggregate(
        total=Sum(
            Coalesce(
                "remaining_cost",
                ExpressionWrapper(F("cogs_amount") * F("remaining_qty"), output_field=money),
                output_field=money,
            )
        )
    )["total"] or Decimal("0")
    entries = (
        PurchaseOrderUpcomingEntry.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity=entity,
            occurred_at__lte=timezone.now(),
        )
        .exclude(kind=PurchaseOrderUpcomingEntry.Kind.GOODS_SPREAD)
        .values("purchase_order_id")
        .annotate(total=Sum("amount"))
    )
    paid = {row["purchase_order_id"]: row["total"] for row in entries}
    received = (
        layers.filter(purchase_order_detail__purchase_order_id__in=paid)
        .order_by()
        .values("purchase_order_detail__purchase_order_id")
        .annotate(
            total=Sum(
                Coalesce(
                    "original_cost",
                    ExpressionWrapper(F("cogs_amount") * F("original_qty"), output_field=money),
                    output_field=money,
                )
            )
        )
    )
    for row in received:
        paid[row["purchase_order_detail__purchase_order_id"]] -= row["total"]
    return {
        "inventory": inventory,
        "upcoming_inventory": sum(
            (max(Decimal("0"), amount) for amount in paid.values()), Decimal("0")
        ),
    }
