import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0003_add_business_entity"),
    ]

    operations = [
        migrations.AlterField(
            model_name="marketplaceconnection",
            name="platform",
            field=models.CharField(
                choices=[("SHOPEE", "Shopee"), ("TIKTOK", "TikTok Shop"), ("MANUAL", "Manual")],
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name="marketplaceconnection",
            name="shopee_seller_username",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        # Added nullable, then tightened: the table held no rows when this shipped.
        migrations.AddField(
            model_name="marketplaceconnection",
            name="business_entity",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="sales_channels",
                to="marketplace.businessentity",
            ),
        ),
        migrations.AlterField(
            model_name="marketplaceconnection",
            name="business_entity",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="sales_channels",
                to="marketplace.businessentity",
            ),
        ),
    ]
