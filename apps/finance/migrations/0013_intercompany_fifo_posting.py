import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("finance", "0012_shopee_saldo_prefill")]

    operations = [
        migrations.CreateModel(
            name="IntercompanyFifoPosting",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("cdate", models.DateTimeField(auto_now_add=True)),
                ("udate", models.DateTimeField(auto_now=True)),
                ("sales_order_item_id", models.CharField(max_length=26)),
                ("occurred_at", models.DateTimeField()),
                ("owner_period", models.CharField(max_length=7)),
                ("seller_period", models.CharField(max_length=7)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=18)),
                (
                    "company",
                    models.ForeignKey(
                        db_column="company_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        to="core.company",
                    ),
                ),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="fifo_receivables",
                        to="marketplace.businessentity",
                    ),
                ),
                (
                    "seller",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="fifo_payables",
                        to="marketplace.businessentity",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["company", "owner", "owner_period"], name="fifo_owner_period_idx"
                    ),
                    models.Index(
                        fields=["company", "seller", "seller_period"], name="fifo_seller_period_idx"
                    ),
                ]
            },
        ),
    ]
