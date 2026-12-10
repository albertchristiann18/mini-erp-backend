from django.test import TestCase

from apps.catalog.models import Product
from apps.catalog.services.product_service import (
    PhotoSource,
    ProductService,
    select_product_photo,
    select_variant_cover,
)
from apps.catalog.tests.factories import (
    CategoryFactory,
    ProductFactory,
    ProductPhotoFactory,
    ProductVariantFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory


class ProductPhotoSelectionTest(TestCase):
    def test_gallery_selection_uses_only_records_owned_by_product_and_company(self) -> None:
        product = ProductFactory()
        owned = ProductPhotoFactory(product=product, order=1, image="owned.png")
        wrong_company = ProductPhotoFactory(
            product=product, company=CompanyFactory(), order=0, image="different-company.png"
        )
        wrong_product = ProductPhotoFactory(company=product.company, image="different-product.png")

        default = select_product_photo(product, source="", file_id="", dim_key="", dim_value="")
        self.assertEqual(default, owned.image)
        for unowned in (wrong_company, wrong_product):
            with self.subTest(photo=unowned.id):
                self.assertIsNone(
                    select_product_photo(
                        product,
                        source=PhotoSource.GALLERY,
                        file_id=str(unowned.id),
                        dim_key="",
                        dim_value="",
                    )
                )

    def test_default_and_variant_cover_preserve_their_blank_gallery_behavior(self) -> None:
        product = ProductFactory(product_photo="default.png")
        variant = ProductVariantFactory(product=product)
        first = ProductPhotoFactory(product=product, order=0, image="")
        ProductPhotoFactory(product=product, order=1, image="second.png")

        default = select_product_photo(product, source="", file_id="", dim_key="", dim_value="")
        self.assertEqual(default, product.product_photo)
        self.assertEqual(
            select_variant_cover(variant), (first.image, PhotoSource.GALLERY, str(first.id))
        )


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
