from django.db import migrations, models


class Migration(migrations.Migration):
    """Reversing restores the global unique rules, which fails once two entities share a code."""

    dependencies = [
        ("catalog", "0008_productvariant_business_entity"),
    ]

    operations = [
        migrations.AlterField(
            model_name="product",
            name="sku_code",
            field=models.CharField(editable=False, max_length=100),
        ),
        migrations.AlterField(
            model_name="productvariant",
            name="sku_variant_code",
            field=models.CharField(max_length=100),
        ),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.UniqueConstraint(
                condition=models.Q(("business_entity__isnull", False)),
                fields=("business_entity", "sku_code"),
                name="product_sku_unique_per_entity",
            ),
        ),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.UniqueConstraint(
                condition=models.Q(("business_entity__isnull", True)),
                fields=("company", "sku_code"),
                name="product_sku_unique_without_entity",
            ),
        ),
        migrations.AddConstraint(
            model_name="productvariant",
            constraint=models.UniqueConstraint(
                condition=models.Q(("business_entity__isnull", False)),
                fields=("business_entity", "sku_variant_code"),
                name="variant_sku_unique_per_entity",
            ),
        ),
        migrations.AddConstraint(
            model_name="productvariant",
            constraint=models.UniqueConstraint(
                condition=models.Q(("business_entity__isnull", True)),
                fields=("company", "sku_variant_code"),
                name="variant_sku_unique_without_entity",
            ),
        ),
        # The variant's entity always follows its product. FOR SHARE on a new link so a
        # concurrent move is not missed; unlocked otherwise to avoid lock-order deadlocks.
        migrations.RunSQL(
            sql="""
            CREATE FUNCTION copy_product_entity_to_variant()
            RETURNS TRIGGER AS $$
            DECLARE
                new_link BOOLEAN := TG_OP = 'INSERT';
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    new_link := NEW.product_id IS DISTINCT FROM OLD.product_id;
                END IF;
                IF new_link THEN
                    SELECT business_entity_id INTO NEW.business_entity_id
                    FROM master_product WHERE product_id = NEW.product_id FOR SHARE;
                ELSE
                    SELECT business_entity_id INTO NEW.business_entity_id
                    FROM master_product WHERE product_id = NEW.product_id;
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;

            CREATE TRIGGER trg_variant_business_entity
            BEFORE INSERT OR UPDATE OF product_id, business_entity_id ON master_productvariant
            FOR EACH ROW EXECUTE FUNCTION copy_product_entity_to_variant();

            CREATE FUNCTION move_variants_with_product()
            RETURNS TRIGGER AS $$
            BEGIN
                UPDATE master_productvariant SET business_entity_id = NEW.business_entity_id
                WHERE product_id = NEW.product_id;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;

            CREATE TRIGGER trg_product_business_entity
            AFTER UPDATE OF business_entity_id ON master_product
            FOR EACH ROW
            WHEN (OLD.business_entity_id IS DISTINCT FROM NEW.business_entity_id)
            EXECUTE FUNCTION move_variants_with_product();
            """,
            reverse_sql="""
            DROP TRIGGER trg_product_business_entity ON master_product;
            DROP FUNCTION move_variants_with_product();
            DROP TRIGGER trg_variant_business_entity ON master_productvariant;
            DROP FUNCTION copy_product_entity_to_variant();
            """,
        ),
    ]
