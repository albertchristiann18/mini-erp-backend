import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("finance", "0011_periodclose_status"),
        ("marketplace", "0006_marketplaceconnection_default_warehouse"),
    ]

    operations = [
        migrations.CreateModel(
            name="ShopeeSaldoBalance",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("cdate", models.DateTimeField(auto_now_add=True)),
                ("udate", models.DateTimeField(auto_now=True)),
                ("occurred_at", models.DateTimeField()),
                ("balance", models.DecimalField(decimal_places=2, max_digits=18)),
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
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("channel", "occurred_at"), name="uniq_shopee_saldo_time"
                    )
                ]
            },
        ),
    ]
