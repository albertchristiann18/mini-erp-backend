from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0008_sales_channel_and_line_entity")]

    operations = [
        migrations.AddField(
            model_name="salesorder",
            name="cancelled_date",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="salesorder",
            name="cancellation_cogs",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
