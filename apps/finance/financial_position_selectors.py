from datetime import datetime
from decimal import Decimal
from typing import Any, TypedDict

from apps.finance.models import PeriodClose, PurchaseOrderUpcomingEntry
from apps.inventory.models import StockMovement
from apps.marketplace.models import BusinessEntity
from apps.purchasing.models import PurchaseOrderFreightAdjustment
from core.models import Company


class AdjustmentRow(TypedDict):
    entity_id: str
    block: str
    timestamp: datetime
    label: str
    amount: Decimal
    source_id: str


def frozen_financial_position(
    company: Company, entity: BusinessEntity, period: str
) -> dict[str, Any] | None:
    close = PeriodClose.objects.filter(
        company=company,
        business_entity=entity,
        period=period,
        is_opening=False,
        status=PeriodClose.Status.CLOSED,
    ).first()
    if close is None:
        return None
    payload = close.snapshot.get("financial_position")
    return payload if isinstance(payload, dict) else None


def financial_position_adjustments(
    company: Company, entities: list[BusinessEntity], start: datetime, end: datetime
) -> list[AdjustmentRow]:
    entity_ids = {str(entity.id) for entity in entities}
    rows: list[AdjustmentRow] = []
    for movement in StockMovement.objects.filter(
        company=company,
        movement_type=StockMovement.MovementType.ADJUSTMENT,
        reason=StockMovement.AdjustmentReason.ADJUSTMENT,
        cdate__gt=start,
        cdate__lte=end,
    ):
        for valuation in movement.valuation_by_entity:
            if valuation["entity_id"] in entity_ids and Decimal(valuation["amount"]):
                rows.append(
                    {
                        "entity_id": valuation["entity_id"],
                        "block": "Inventory",
                        "timestamp": movement.cdate,
                        "label": "Adjustment",
                        "amount": Decimal(valuation["amount"]),
                        "source_id": str(movement.pk),
                    }
                )
    for adjustment in (
        PurchaseOrderFreightAdjustment.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity_id__in=entity_ids,
            occurred_at__gt=start,
            occurred_at__lte=end,
        )
        .exclude(amount=0)
        .select_related("purchase_order__buying_entity")
    ):
        owner = adjustment.purchase_order.buying_entity
        if owner is None:
            continue
        rows.append(
            {
                "entity_id": str(owner.pk),
                "block": "Inventory",
                "timestamp": adjustment.occurred_at,
                "label": "Adjustment",
                "amount": -adjustment.amount,
                "source_id": str(adjustment.pk),
            }
        )
    kinds = PurchaseOrderUpcomingEntry.Kind
    for entry in (
        PurchaseOrderUpcomingEntry.objects.filter(
            company=company,
            purchase_order__company=company,
            purchase_order__buying_entity_id__in=entity_ids,
            occurred_at__gt=start,
            occurred_at__lte=end,
            kind__in=[kinds.SHORT_RECEIPT_LOSS, kinds.CREDIT_WRITE_OFF, kinds.CREDIT_CONFIRMED],
        )
        .exclude(amount=0)
        .select_related("purchase_order__buying_entity")
    ):
        owner = entry.purchase_order.buying_entity
        if owner is None:
            continue
        rows.append(
            {
                "entity_id": str(owner.pk),
                "block": "Upcoming Inventory",
                "timestamp": entry.occurred_at,
                "label": "Adjustment",
                "amount": entry.amount,
                "source_id": str(entry.pk),
            }
        )
    return sorted(
        rows, key=lambda row: (row["timestamp"], row["block"], row["source_id"], row["entity_id"])
    )
