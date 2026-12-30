from decimal import Decimal
from typing import Any

from django.test import TestCase

from apps.catalog.models import Product, ProductVariant
from apps.catalog.services.product_service import (
    EntityClearRefusedError,
    PhotoSource,
    ProductService,
    SkuClashError,
    select_product_photo,
    select_variant_cover,
)
from apps.catalog.tests.factories import (
    CategoryFactory,
    ProductFactory,
    ProductPhotoFactory,
    ProductVariantFactory,
)
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.tests.factories import PurchaseOrderDetailFactory
from apps.sales.tests.factories import SalesOrderItemFactory
from core.factories import CompanyFactory, WarehouseFactory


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

    def _move(self, entity_id: object) -> None:
        ProductService().move_to_business_entity(
            product_id=str(self.product.id),
            business_entity_id=None if entity_id is None else str(entity_id),
            company_id=str(self.company.id),
        )

    def test_unassigned_product_can_be_assigned(self) -> None:
        Product.objects.filter(pk=self.product.pk).update(business_entity=None)

        self._move(self.new_entity.id)

        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.new_entity.id)

    def test_resending_the_same_entity_keeps_it(self) -> None:
        self._move(self.old_entity.id)

        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.old_entity.id)

    def test_moving_keeps_stock_layers_and_order_lines_on_the_old_entity(self) -> None:
        variant = ProductVariantFactory(product=self.product)
        warehouse = WarehouseFactory(company=self.company)
        ProductVariantWarehouseFactory(product_variant=variant, warehouse=warehouse, physical_qty=5)
        layer = ProductCogsFactory(
            product_variant=variant,
            warehouse=warehouse,
            company=self.company,
            buying_entity=self.old_entity,
        )
        line = SalesOrderItemFactory(
            product_variant=variant,
            business_entity=self.old_entity,
            sales_order__company=self.company,
        )

        self._move(self.new_entity.id)

        self.product.refresh_from_db()
        layer.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.new_entity.id)
        self.assertEqual(layer.buying_entity_id, self.old_entity.id)
        self.assertEqual(line.business_entity_id, self.old_entity.id)

    def test_updating_the_name_after_a_move_keeps_the_new_entity(self) -> None:
        self._move(self.new_entity.id)

        ProductService().update_product(
            str(self.product.id), str(self.company.id), {"name": "Renamed"}
        )

        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.new_entity.id)
        self.assertEqual(self.product.name, "Renamed")

    def _assert_clear_refused(self) -> None:
        with self.assertRaises(EntityClearRefusedError):
            self._move(None)

        self.product.refresh_from_db()
        self.assertEqual(self.product.business_entity_id, self.old_entity.id)

    def _stock(self, physical_qty: int) -> None:
        ProductVariantWarehouseFactory(
            product_variant=ProductVariantFactory(product=self.product),
            warehouse=WarehouseFactory(company=self.company),
            physical_qty=physical_qty,
        )

    def test_clear_is_refused_while_the_product_has_physical_stock(self) -> None:
        self._stock(physical_qty=1)

        self._assert_clear_refused()

    def test_clear_is_refused_while_a_fifo_layer_has_quantity_left(self) -> None:
        ProductCogsFactory(
            product_variant=ProductVariantFactory(product=self.product), remaining_qty=1
        )

        self._assert_clear_refused()

    def test_clear_is_refused_while_a_sales_order_is_open(self) -> None:
        SalesOrderItemFactory(
            product_variant=ProductVariantFactory(product=self.product),
            sales_order__status="DELIVERED",
        )

        self._assert_clear_refused()

    def test_clear_is_refused_while_a_purchase_order_is_open(self) -> None:
        PurchaseOrderDetailFactory(
            product_variant=ProductVariantFactory(product=self.product),
            purchase_order__status="DRAFT",
        )

        self._assert_clear_refused()

    def test_clear_is_allowed_once_stock_is_gone_and_orders_are_finished(self) -> None:
        self._stock(physical_qty=0)
        variant = ProductVariantFactory(product=self.product)
        ProductCogsFactory(product_variant=variant, remaining_qty=0)
        ProductCogsFactory(product_variant=variant, remaining_qty=3, is_active=False)
        for so_status in ("COMPLETED", "CANCELLED", "RETURNED"):
            SalesOrderItemFactory(product_variant=variant, sales_order__status=so_status)
        for po_status in ("COMPLETED", "CANCELLED"):
            PurchaseOrderDetailFactory(product_variant=variant, purchase_order__status=po_status)

        self._move(None)

        self.product.refresh_from_db()
        self.assertIsNone(self.product.business_entity_id)

    def test_clearing_an_unassigned_product_succeeds_despite_stock(self) -> None:
        Product.objects.filter(pk=self.product.pk).update(business_entity=None)
        self._stock(physical_qty=5)

        self._move(None)

        self.product.refresh_from_db()
        self.assertIsNone(self.product.business_entity_id)


class CreateProductWithLiteralSkusTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.category = CategoryFactory(company=self.company)

    def _create(self, sku: str, *codes: str) -> Product:
        data: dict[str, Any] = {
            "company_id": self.company.pk,
            "category_id": self.category.pk,
            "name": "Shirt",
            "sku_code": sku,
            "variants": [
                {"variant_values": {"size": str(i)}, "sku_variant_code": code}
                for i, code in enumerate(codes)
            ],
        }
        rows = ProductService().create_product_with_variants(data, literal_variant_skus=True)
        return Product.objects.get(pk=rows[0]["id"])

    def _variant_codes(self, product: Product) -> set[str]:
        return set(product.variants.values_list("sku_variant_code", flat=True))

    def test_submitted_codes_are_kept(self) -> None:
        product = self._create("PARENT-001", "PARENT-001-100", "OTHER-110")

        self.assertEqual(product.sku_code, "PARENT-001")
        self.assertEqual(self._variant_codes(product), {"PARENT-001-100", "OTHER-110"})

    def test_missing_codes_are_generated(self) -> None:
        product = self._create("", "")

        self.assertTrue(product.sku_code.startswith(self.category.category_code))
        self.assertEqual(self._variant_codes(product), {f"{product.sku_code}-VAR"})

    def test_a_missing_variant_code_follows_the_submitted_parent(self) -> None:
        product = self._create("PARENT-002", "")

        self.assertEqual(self._variant_codes(product), {"PARENT-002-VAR"})

    def test_a_used_code_is_refused(self) -> None:
        self._create("USED", "USED-1")

        for sku, code in [("USED", "NEW-1"), ("NEW", "USED-1")]:
            with self.subTest(sku=sku, code=code), self.assertRaises(SkuClashError):
                self._create(sku, code)
        self.assertEqual(Product.objects.count(), 1)

    def test_a_code_used_inside_a_business_entity_is_free_outside_it(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        ProductFactory(company=self.company, business_entity=entity, sku_code="SHARED")

        self.assertEqual(self._create("SHARED", "S-1").sku_code, "SHARED")
