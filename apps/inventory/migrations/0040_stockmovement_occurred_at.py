import django.utils.timezone
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.models import F


def backfill_occurred_at(apps: Apps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    apps.get_model("inventory", "StockMovement").objects.update(occurred_at=F("cdate"))


class Migration(migrations.Migration):
    dependencies = [("inventory", "0039_manual_stock_costing")]

    operations = [
        migrations.AddField(
            model_name="stockmovement",
            name="occurred_at",
            field=models.DateTimeField(default=django.utils.timezone.now),
        ),
        migrations.RunPython(backfill_occurred_at, migrations.RunPython.noop),
    ]
