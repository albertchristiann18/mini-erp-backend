"""The one place that writes stock value rows (StockValueEntry)."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db.models import QuerySet, Sum
from rest_framework.exceptions import APIException

from apps.finance.services.period_service import (
    entity_closes,
    first_open_period,
    lock_company_entities,
    period_for,
)
from apps.inventory.models import ProductCogs, StockValueEntry
from core.models import Company


@dataclass(frozen=True)
class LayerValue:
    quantity: int = 0
    remaining_cost: Decimal = Decimal("0")
    received_cost: Decimal = Decimal("0")


@dataclass
class StockChange:
    layer_id: str
    owner_id: str | None
    purchase_order_detail_id: str | None
    quantity: int
    remaining_cost: Decimal
    received_cost: Decimal
    occurred_at: datetime
    source_id: str = ""
    # The row may not count before this owner period.
    floor_period: str = ""


class StockLayersExist(APIException):
    status_code = 409

    def __init__(self, label: str) -> None:
        super().__init__({"error": f"Cannot delete {label} — it has stock cost records"})


def assert_no_stock_layers(label: str, **layers: Any) -> None:
    # Deleting would cascade to the FIFO layers and leave their stock value rows behind.
    if ProductCogs.objects.filter(**layers).exists():
        raise StockLayersExist(label)


def _id(value: object) -> str | None:
    return None if value is None else str(value)


def layer_value(layer: ProductCogs) -> LayerValue:
    """Snapshot of a layer; take one before and one after changing it."""
    return LayerValue(layer.remaining_qty, layer.inventory_cost, layer.received_cost)


def stock_change(
    layer: ProductCogs,
    before: LayerValue,
    occurred_at: datetime,
    *,
    source_id: str = "",
    floor_period: str = "",
) -> StockChange:
    """What changed on `layer` since `before`; a new layer's `before` is LayerValue()."""
    after = layer_value(layer)
    return StockChange(
        layer_id=str(layer.pk),
        owner_id=_id(getattr(layer, "buying_entity_id")),
        purchase_order_detail_id=_id(getattr(layer, "purchase_order_detail_id")),
        quantity=after.quantity - before.quantity,
        remaining_cost=after.remaining_cost - before.remaining_cost,
        received_cost=after.received_cost - before.received_cost,
        occurred_at=occurred_at,
        source_id=source_id,
        floor_period=floor_period,
    )


def reversal_changes(entries: QuerySet[StockValueEntry]) -> list[StockChange]:
    """Changes that undo `entries`, each on the date and owner period of what it undoes."""
    rows = entries.values(
        "layer_id", "owner_id", "purchase_order_detail_id", "occurred_at", "owner_period"
    ).annotate(
        quantity_total=Sum("quantity"),
        remaining_total=Sum("remaining_cost"),
        received_total=Sum("received_cost"),
    )
    return [
        StockChange(
            layer_id=row["layer_id"],
            owner_id=_id(row["owner_id"]),
            purchase_order_detail_id=_id(row["purchase_order_detail_id"]),
            quantity=-row["quantity_total"],
            remaining_cost=-row["remaining_total"],
            received_cost=-row["received_total"],
            occurred_at=row["occurred_at"],
            floor_period=row["owner_period"],
        )
        for row in rows
    ]


def write_stock_values(
    company: Company, cause: StockValueEntry.Cause, changes: Iterable[StockChange]
) -> None:
    """Save the rows in the caller's transaction, normally in its owner's first open period."""
    changes = list(changes)
    if not changes:
        return
    owners = {change.owner_id for change in changes if change.owner_id is not None}
    # Held before reading closed months, so a month close cannot slip in between.
    if owners:
        lock_company_entities(company, *owners)
    closes = entity_closes(company, owners)
    rows: dict[tuple[object, ...], StockValueEntry] = {}
    for change in changes:
        period = max(period_for(company, change.occurred_at), change.floor_period)
        # Opening stock is part of the opening month's own balance, so it is never moved on.
        if change.owner_id is not None and cause != StockValueEntry.Cause.OPENING_STOCK:
            period = first_open_period(period, closes[change.owner_id])
        key = (
            change.layer_id,
            change.owner_id,
            change.purchase_order_detail_id,
            change.source_id,
            change.occurred_at,
            period,
        )
        row = rows.get(key)
        if row is None:
            row = rows[key] = StockValueEntry(
                company=company,
                layer_id=change.layer_id,
                owner_id=change.owner_id,
                purchase_order_detail_id=change.purchase_order_detail_id,
                source_id=change.source_id,
                quantity=0,
                remaining_cost=Decimal("0"),
                received_cost=Decimal("0"),
                occurred_at=change.occurred_at,
                owner_period=period,
                cause=cause,
            )
        row.quantity += change.quantity
        row.remaining_cost += change.remaining_cost
        row.received_cost += change.received_cost
    StockValueEntry.objects.bulk_create(
        [row for row in rows.values() if row.quantity or row.remaining_cost or row.received_cost],
        batch_size=500,
    )
