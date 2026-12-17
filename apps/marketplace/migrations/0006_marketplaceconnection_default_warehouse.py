import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0039_manual_stock_costing"),
        ("marketplace", "0005_marketplaceconnection_cash_account"),
    ]

    operations = [
        migrations.AddField(
            model_name="marketplaceconnection",
            name="default_warehouse",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="sales_channels",
                to="inventory.warehouse",
            ),
        ),
    ]
