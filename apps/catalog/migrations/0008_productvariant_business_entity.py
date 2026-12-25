import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0007_product_business_entity"),
    ]

    operations = [
        migrations.AddField(
            model_name="productvariant",
            name="business_entity",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="marketplace.businessentity",
            ),
        ),
        migrations.RunSQL(
            sql="""
            UPDATE master_productvariant AS v
            SET business_entity_id = p.business_entity_id
            FROM master_product AS p
            WHERE v.product_id = p.product_id AND p.business_entity_id IS NOT NULL;
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
