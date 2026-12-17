from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0011_salesreturn_refund_date")]

    operations = [
        migrations.AddField(
            model_name="salesorder",
            name="shopee_completed_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="salesorder",
            name="shopee_fulfilled",
            field=models.BooleanField(default=False),
        ),
    ]
