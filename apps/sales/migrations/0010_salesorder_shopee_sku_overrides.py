from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0009_salesorder_cancellation")]

    operations = [
        migrations.AddField(
            model_name="salesorder",
            name="shopee_sku_overrides",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
