from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0010_salesorder_shopee_sku_overrides")]

    operations = [
        migrations.AddField(
            model_name="salesreturn",
            name="refund_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
