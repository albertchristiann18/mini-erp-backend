from django.db import migrations

FUNCTION = """
CREATE OR REPLACE FUNCTION generate_product_sku()
RETURNS TRIGGER AS $$
DECLARE
    cat_code TEXT;
    seq_val INT;
BEGIN
    IF NEW.sku_code IS NULL OR NEW.sku_code = '' THEN
        seq_val := nextval('product_sku_seq');
        SELECT category_code INTO cat_code
        FROM master_category WHERE category_id = NEW.category_id;
        NEW.sku_code := UPPER(cat_code) || '-' || LPAD(seq_val::text, {width}, '0');
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    """LPAD cuts a longer number to its width, so past 999 the codes repeated."""

    dependencies = [
        ("catalog", "0009_sku_unique_per_entity"),
    ]

    operations = [
        migrations.RunSQL(
            sql=FUNCTION.format(width="GREATEST(3, length(seq_val::text))"),
            reverse_sql=FUNCTION.format(width="3"),
        ),
    ]
