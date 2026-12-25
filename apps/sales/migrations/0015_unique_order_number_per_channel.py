from django.contrib.postgres.aggregates import ArrayAgg
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def guard_unique_order_numbers(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    duplicates = (
        apps.get_model("sales", "SalesOrder")
        .objects.exclude(marketplace_order_number="")
        .values("sales_channel_id", "sales_channel__display_name", "marketplace_order_number")
        .annotate(
            so_numbers=ArrayAgg("order_number", order_by="order_number"), total=models.Count("pk")
        )
        .filter(total__gt=1)
        .order_by("sales_channel_id", "marketplace_order_number")
    )
    lines = "\n".join(
        f"channel {row['sales_channel_id']} ({row['sales_channel__display_name']}), "
        f"number {row['marketplace_order_number']}: {', '.join(row['so_numbers'])}"
        for row in duplicates
    )
    if lines:
        raise RuntimeError(
            "Cannot make order numbers unique per sales channel. Fix these duplicates, "
            f"then migrate again:\n{lines}"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0014_require_sales_channel"),
    ]

    operations = [
        migrations.RunPython(guard_unique_order_numbers, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="salesorder",
            constraint=models.UniqueConstraint(
                condition=models.Q(("marketplace_order_number", ""), _negated=True),
                fields=("sales_channel", "marketplace_order_number"),
                name="unique_sales_order_number_per_channel",
            ),
        ),
    ]
