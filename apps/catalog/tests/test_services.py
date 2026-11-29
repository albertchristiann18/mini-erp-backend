from django.test import TestCase

from apps.catalog.models import Product
from apps.catalog.services.product_service import ProductService
from apps.catalog.tests.factories import CategoryFactory, ProductFactory, ProductVariantFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory


class SupplierLinkTest(TestCase):
    """Tests for product_supplier_link field on ProductVariantStockSerializer."""

    def setUp(self):
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)

    def test_variant_stock_serializer_includes_product_supplier_link(self):
        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(
            company=self.company,
            category=self.category,
        )
        variant = ProductVariantFactory(product=product)
        serializer = ProductVariantStockSerializer(variant)
        self.assertIn("product_supplier_link", serializer.data)
        self.assertIsNone(serializer.data["product_supplier_link"])

    def test_variant_stock_serializer_includes_product_photo_url(self):
        """Serialize a ProductVariant, assert product_photo_url key in output."""
        from apps.catalog.serializers import ProductVariantStockSerializer

        product = ProductFactory(
            company=self.company,
            category=self.category,
        )
        variant = ProductVariantFactory(product=product)
        serializer = ProductVariantStockSerializer(variant)
        self.assertIn("product_photo_url", serializer.data)


class MoveProductToBusinessEntityTest(TestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.old_entity = BusinessEntityFactory(company=self.company)
        self.new_entity = BusinessEntityFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=self.old_entity,
        )

    def test_moving_a_product_changes_its_entity_on_the_same_row(self):
        ProductService().move_to_business_entity(
            product_id=str(self.product.id),
            business_entity_id=str(self.new_entity.id),
            company_id=str(self.company.id),
        )

        self.assertEqual(Product.objects.count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.new_entity.id)

    def test_moving_a_product_to_another_companys_entity_is_rejected(self):
        foreign_entity = BusinessEntityFactory()

        with self.assertRaises(ValueError):
            ProductService().move_to_business_entity(
                product_id=str(self.product.id),
                business_entity_id=str(foreign_entity.id),
                company_id=str(self.company.id),
            )

        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.old_entity.id)

    def test_moving_a_product_of_another_company_is_rejected(self):
        other_product = ProductFactory(business_entity=BusinessEntityFactory())

        with self.assertRaises(ValueError):
            ProductService().move_to_business_entity(
                product_id=str(other_product.id),
                business_entity_id=str(self.new_entity.id),
                company_id=str(self.company.id),
            )

    def test_moving_a_missing_product_is_rejected(self):
        with self.assertRaises(ValueError):
            ProductService().move_to_business_entity(
                product_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                business_entity_id=str(self.new_entity.id),
                company_id=str(self.company.id),
            )
