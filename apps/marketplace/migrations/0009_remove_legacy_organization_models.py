import django.db.models.deletion
import django_ulid.models
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models import Exists, OuterRef

import core.utils


def guard_brand_links_are_mapped(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Stop before dropping brand links that no product entity or admin decision replaced."""
    links = (
        apps.get_model("marketplace", "ProductBusinessEntity")
        .objects.filter(product__business_entity__isnull=True)
        .count()
    )
    conflicts = (
        apps.get_model("marketplace", "ProductEntityConflict")
        .objects.filter(resolved_at__isnull=True)
        .count()
    )
    product_links = apps.get_model("marketplace", "ProductBusinessEntity").objects.filter(
        product=OuterRef("pk")
    )
    # business_entity on a link is a Brand; on a product it is the legal entity.
    mismatched = (
        apps.get_model("catalog", "Product")
        .objects.filter(
            Exists(product_links),
            ~Exists(product_links.filter(business_entity=OuterRef("business_entity__brand"))),
            ~Exists(
                apps.get_model("marketplace", "ProductEntityConflict").objects.filter(
                    product=OuterRef("pk")
                )
            ),
            business_entity__isnull=False,
        )
        .count()
    )
    if links or conflicts or mismatched:
        raise RuntimeError(
            f"Cannot remove legacy brand links: {links} link(s) belong to a product with no "
            f"business entity, {conflicts} product entity conflict(s) are unresolved and "
            f"{mismatched} product(s) have brand links that do not match their entity's brand. "
            "Run map_product_entities from the previous release, or assign entities by hand, "
            "then migrate again. For mismatched brand links, run map_product_entities to record "
            "the conflict, then resolve it."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0007_product_business_entity"),
        ("core", "0001_initial"),
        ("marketplace", "0008_brand_marketplace_optional"),
    ]

    operations = [
        migrations.RunPython(guard_brand_links_are_mapped, migrations.RunPython.noop),
        migrations.RemoveField(model_name="brand", name="marketplace"),
        migrations.DeleteModel(name="ProductBusinessEntity"),
        migrations.DeleteModel(name="CompanyMarketplace"),
        migrations.CreateModel(
            name="SkippedSyncOrder",
            fields=[
                ("cdate", models.DateTimeField(auto_now_add=True)),
                ("udate", models.DateTimeField(auto_now=True)),
                (
                    "id",
                    django_ulid.models.ULIDField(
                        db_column="skipped_sync_order_id",
                        default=core.utils.generate_ulid,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "platform",
                    models.CharField(
                        choices=[
                            ("SHOPEE", "Shopee"),
                            ("TIKTOK", "TikTok Shop"),
                            ("MANUAL", "Manual"),
                        ],
                        max_length=32,
                    ),
                ),
                ("shop_id", models.CharField(max_length=64)),
                ("marketplace_order_id", models.CharField(max_length=255)),
                ("reason", models.CharField(max_length=255)),
                (
                    "company",
                    models.ForeignKey(
                        db_column="company_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        to="core.company",
                    ),
                ),
            ],
            options={
                "db_table": "marketplace_skipped_sync_order",
                "unique_together": {("company", "platform", "shop_id", "marketplace_order_id")},
            },
        ),
    ]
