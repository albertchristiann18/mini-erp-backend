from decimal import Decimal

from django.test import TestCase

from apps.catalog.models import Product, ProductVariant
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


class SaveVariantsServiceTest(TestCase):
    def test_reconciles_variants_only_within_the_target_product_and_company(self) -> None:
        product = ProductFactory()
        owned = ProductVariantFactory(product=product, is_active=False)
        stale = ProductVariantFactory(product=product)
        sibling = ProductVariantFactory(product=ProductFactory(company=product.company))
        foreign = ProductVariantFactory()

        result = ProductService().save_variants(
            str(product.id),
            str(product.company.id),
            {"Color": ["Red", "Blue", "Green"]},
            [
                {
                    "id": str(owned.id),
                    "variant_values": {"Color": "Red"},
                    "sku_variant_code": "RED-SKU",
                    "base_price": Decimal("10.25"),
                },
                {
                    "id": str(sibling.id),
                    "variant_values": {"Color": "Blue"},
                    "sku_variant_code": "BLUE-SKU",
                    "base_price": Decimal("20.00"),
                },
                {
                    "id": str(foreign.id),
                    "variant_values": {"Color": "Green"},
                    "sku_variant_code": "GREEN-SKU",
                    "base_price": Decimal("30.00"),
                },
            ],
        )

        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["deactivated"], [str(stale.id)])
        owned.refresh_from_db()
        self.assertEqual(owned.name, "Red")
        self.assertEqual(owned.sku_variant_code, "RED-SKU")
        self.assertEqual(owned.base_price, Decimal("10.25"))
        self.assertEqual(
            set(product.variants.filter(is_active=True).values_list("sku_variant_code", "company")),
            {
                ("RED-SKU", product.company.id),
                ("BLUE-SKU", product.company.id),
                ("GREEN-SKU", product.company.id),
            },
        )
        untouched_variants = ProductVariant.objects.in_bulk([sibling.id, foreign.id])
        for unowned in (sibling, foreign):
            with self.subTest(variant_id=unowned.id):
                persisted = untouched_variants[unowned.id]
                self.assertEqual(
                    (persisted.name, persisted.sku_variant_code, persisted.base_price),
                    (unowned.name, unowned.sku_variant_code, unowned.base_price),
                )
                self.assertTrue(persisted.is_active)

    def test_rejects_reconciliation_of_another_companys_product(self) -> None:
        product = ProductFactory(variant_options={"Color": ["Red"]})
        company = CompanyFactory()

        with self.assertRaises(Product.DoesNotExist):
            ProductService().save_variants(
                str(product.id), str(company.id), {"Color": ["Blue"]}, []
            )

        product.refresh_from_db()
        self.assertEqual(product.variant_options, {"Color": ["Red"]})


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
