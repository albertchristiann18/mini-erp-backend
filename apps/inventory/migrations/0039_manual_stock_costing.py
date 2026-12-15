from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inventory", "0038_productcogs_remaining_cost")]

    operations = [
        migrations.AddField(
            model_name="productcogs",
            name="is_manually_costed",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="stockmovement",
            name="reason",
            field=models.CharField(
                blank=True,
                choices=[("adjustment", "Adjustment"), ("endorse", "Endorse")],
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="stockmovement",
            name="inventory_value",
            field=models.DecimalField(decimal_places=2, max_digits=28, null=True),
        ),
        migrations.AddField(
            model_name="stockmovement",
            name="valuation_by_entity",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
