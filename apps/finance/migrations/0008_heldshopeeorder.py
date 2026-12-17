import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0004_company_accounting_basis_company_cutoff_day_and_more"),
        ("finance", "0007_purchase_order_finance"),
        ("marketplace", "0004_sales_channel_fields"),
    ]

    operations = [
        migrations.CreateModel(
            name="HeldShopeeOrder",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("cdate", models.DateTimeField(auto_now_add=True)),
                ("udate", models.DateTimeField(auto_now=True)),
                ("marketplace_order_number", models.CharField(max_length=255)),
                ("payload", models.JSONField()),
                ("resolved_variants", models.JSONField(blank=True, default=dict)),
                ("channel", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="marketplace.marketplaceconnection")),
                ("company", models.ForeignKey(db_column="company_id", on_delete=django.db.models.deletion.CASCADE, to="core.company")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("channel", "marketplace_order_number"), name="unique_held_shopee_order")]},
        ),
    ]
