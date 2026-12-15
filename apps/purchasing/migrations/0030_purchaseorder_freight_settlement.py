import django.db.models.deletion
import django_ulid.models
from django.db import migrations, models

import core.utils


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0004_company_accounting_basis_company_cutoff_day_and_more"),
        ("purchasing", "0029_buying_entity"),
    ]

    operations = [
        migrations.AddField(
            model_name="purchaseorder",
            name="allocated_shipping_fee",
            field=models.DecimalField(decimal_places=2, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="purchaseorder",
            name="allocated_delivery_fee",
            field=models.DecimalField(decimal_places=2, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="purchaseorder",
            name="allocated_commission_fee",
            field=models.DecimalField(decimal_places=2, max_digits=18, null=True),
        ),
        migrations.CreateModel(
            name="PurchaseOrderFreightAdjustment",
            fields=[
                ("cdate", models.DateTimeField(auto_now_add=True)),
                ("udate", models.DateTimeField(auto_now=True)),
                (
                    "id",
                    django_ulid.models.ULIDField(
                        db_column="purchase_order_freight_adjustment_id",
                        default=core.utils.generate_ulid,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("occurred_at", models.DateTimeField()),
                (
                    "amount",
                    models.DecimalField(
                        decimal_places=2,
                        max_digits=18,
                        help_text="Actual less capitalized freight. A positive amount reduces retained earnings.",
                    ),
                ),
                (
                    "company",
                    models.ForeignKey(
                        db_column="company_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        to="core.company",
                    ),
                ),
                (
                    "purchase_order",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="freight_adjustment",
                        to="purchasing.purchaseorder",
                    ),
                ),
            ],
        ),
    ]
