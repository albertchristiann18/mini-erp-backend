from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inventory", "0037_buying_entity")]

    operations = [
        migrations.AddField(
            model_name="productcogs",
            name="original_cost",
            field=models.DecimalField(decimal_places=2, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="productcogs",
            name="remaining_cost",
            field=models.DecimalField(decimal_places=2, max_digits=18, null=True),
        ),
    ]
