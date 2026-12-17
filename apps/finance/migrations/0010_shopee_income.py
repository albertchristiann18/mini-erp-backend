import django.db.models.deletion
import django_ulid.models
from django.db import migrations, models

import core.utils


class Migration(migrations.Migration):
    dependencies = [
        ("finance", "0009_historical_cogs_register"),
        ("marketplace", "0004_sales_channel_fields"),
        ("sales", "0013_salesorder_shopee_paid_date"),
    ]

    operations = [
        migrations.CreateModel(
            name="ShopeeIncomeEntry",
            fields=[
                (
                    "id",
                    django_ulid.models.ULIDField(
                        db_column="shopee_income_entry_id",
                        default=core.utils.generate_ulid,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("cdate", models.DateTimeField(auto_now_add=True)),
                ("udate", models.DateTimeField(auto_now=True)),
                ("source_key", models.CharField(max_length=261)),
                ("order_number", models.CharField(max_length=255)),
                ("occurred_at", models.DateTimeField()),
                ("payload", models.JSONField()),
                ("hold_details", models.JSONField(blank=True, default=list)),
                ("applied", models.BooleanField(default=False)),
                (
                    "historical_cogs",
                    models.DecimalField(blank=True, decimal_places=2, max_digits=18, null=True),
                ),
                ("resolution_reason", models.TextField(blank=True, default="")),
                (
                    "business_entity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="marketplace.businessentity"
                    ),
                ),
                (
                    "channel",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="marketplace.marketplaceconnection",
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
                    "sales_order",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="sales.salesorder",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("channel", "source_key"), name="unique_shopee_income_source"
                    )
                ]
            },
        ),
        migrations.AddField(
            model_name="recaptransaction",
            name="shopee_income_entry",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="recap_rows",
                to="finance.shopeeincomeentry",
            ),
        ),
        migrations.AlterField(
            model_name="recaptransaction",
            name="category",
            field=models.CharField(
                choices=[
                    ("SALES", "Sales"),
                    ("MARKETPLACE_FEE", "Marketplace fee"),
                    ("TAX", "Tax"),
                    ("OTHERS", "Others"),
                    ("EQUITY", "Equity"),
                    ("LOAN", "Loan"),
                    ("ORDER", "Order"),
                    ("SHIPPING", "Shipping"),
                    ("OPERATIONAL", "Operational"),
                    ("MARKETING", "Marketing"),
                    ("SALARY", "Salary"),
                    ("LOAN_INTEREST", "Loan interest"),
                    ("EQUIPMENT", "Equipment"),
                    ("TRANSFER", "Transfer"),
                ],
                max_length=30,
            ),
        ),
        migrations.AlterField(
            model_name="subcategory",
            name="category",
            field=models.CharField(
                choices=[
                    ("SALES", "Sales"),
                    ("MARKETPLACE_FEE", "Marketplace fee"),
                    ("TAX", "Tax"),
                    ("OTHERS", "Others"),
                    ("EQUITY", "Equity"),
                    ("LOAN", "Loan"),
                    ("ORDER", "Order"),
                    ("SHIPPING", "Shipping"),
                    ("OPERATIONAL", "Operational"),
                    ("MARKETING", "Marketing"),
                    ("SALARY", "Salary"),
                    ("LOAN_INTEREST", "Loan interest"),
                    ("EQUIPMENT", "Equipment"),
                    ("TRANSFER", "Transfer"),
                ],
                max_length=30,
            ),
        ),
    ]
