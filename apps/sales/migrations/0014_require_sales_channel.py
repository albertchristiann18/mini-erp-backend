import django.db.models.deletion
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def guard_every_order_has_a_channel(
    apps: StateApps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    missing = (
        apps.get_model("sales", "SalesOrder").objects.filter(sales_channel__isnull=True).count()
    )
    if missing:
        raise RuntimeError(
            f"Cannot require a sales channel: {missing} sales order(s) have none. "
            "Assign a sales channel to each of them, then migrate again."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0008_brand_marketplace_optional"),
        ("sales", "0013_salesorder_shopee_paid_date"),
    ]

    operations = [
        migrations.RunPython(guard_every_order_has_a_channel, migrations.RunPython.noop),
        migrations.RemoveField(model_name="salesorder", name="source_platform"),
        migrations.RemoveField(model_name="salesorder", name="marketplace"),
        migrations.AlterField(
            model_name="salesorder",
            name="sales_channel",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="sales_orders",
                to="marketplace.marketplaceconnection",
            ),
        ),
    ]
