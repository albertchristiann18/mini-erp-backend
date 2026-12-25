from datetime import datetime
from zoneinfo import ZoneInfo

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.utils import timezone


def write_starting_balances(apps: Apps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    """One row per existing layer, also fully used ones: their received cost still counts."""
    ProductCogs = apps.get_model("inventory", "ProductCogs")
    StockValueEntry = apps.get_model("inventory", "StockValueEntry")
    now = timezone.now()
    local = now.astimezone(ZoneInfo("Asia/Jakarta"))
    rows = []
    for layer in ProductCogs.objects.select_related("company").iterator(chunk_size=1000):
        # A period ends at the company's cutoff inside its month.
        cutoff = datetime.combine(
            local.date().replace(day=layer.company.cutoff_day),
            layer.company.cutoff_time.replace(microsecond=0),
            tzinfo=local.tzinfo,
        )
        year, month = local.year, local.month
        if local > cutoff:
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        remaining = layer.remaining_cost
        if remaining is None:
            remaining = layer.cogs_amount * layer.remaining_qty
        received = layer.original_cost
        if received is None:
            received = layer.cogs_amount * layer.original_qty
        rows.append(
            StockValueEntry(
                company_id=layer.company_id,
                layer_id=str(layer.pk),
                owner_id=layer.buying_entity_id,
                purchase_order_detail_id=layer.purchase_order_detail_id,
                quantity=layer.remaining_qty,
                remaining_cost=remaining,
                received_cost=received,
                occurred_at=now,
                owner_period=f"{year:04d}-{month:02d}",
                cause="starting_balance",
            )
        )
    StockValueEntry.objects.bulk_create(rows, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0041_stockvalueentry")]

    operations = [migrations.RunPython(write_starting_balances, migrations.RunPython.noop)]
