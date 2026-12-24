import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("finance", "0013_intercompany_fifo_posting"),
        ("marketplace", "0006_marketplaceconnection_default_warehouse"),
    ]

    operations = [
        migrations.AddField(
            model_name="recaptransaction",
            name="go_live_sales_channel",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="marketplace.marketplaceconnection",
            ),
        ),
    ]
