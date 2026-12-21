from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("finance", "0010_shopee_income")]

    operations = [
        migrations.AlterField(
            model_name="periodclose",
            name="status",
            field=models.CharField(
                choices=[("OPEN", "Open"), ("CLOSED", "Closed"), ("STALE", "Stale")],
                default="CLOSED",
                max_length=10,
            ),
        ),
    ]
