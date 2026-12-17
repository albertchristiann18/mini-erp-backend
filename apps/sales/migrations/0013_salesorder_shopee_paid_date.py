from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0012_salesorder_shopee_fulfillment")]

    operations = [
        migrations.AddField(
            model_name="salesorder",
            name="shopee_paid_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
