from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory, create_mirror_of
from apps.inventory.models import ProductVariantWarehouse
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail
from apps.purchasing.services.po_import_service import (
    PurchaseOrderImportService,
    build_po_variant_map,
)
from apps.purchasing.services.purchasing_service import PurchaseOrderService
from apps.purchasing.services.sourcing_product_service import SourcingProductService
from apps.purchasing.tests.factories import SupplierFactory
from core.factories import (
    CategoryFactory,
    CompanyFactory,
    UserFactory,
    UserProfileFactory,
    WarehouseFactory,
)
from core.parsers.import_purchase_orders_parser import ParsedPoSheet, PoLineRow


class MirroredPurchaseTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.owner = BusinessEntityFactory(company=self.company)
        self.seller = BusinessEntityFactory(company=self.company)
        self.warehouse = WarehouseFactory(company=self.company)
        self.supplier = SupplierFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company, category=self.category, business_entity=self.owner
        )
        self.variant = ProductVariantFactory(product=self.product, sku_variant_code="SHIRT-S")
        self.mirror = create_mirror_of(self.product, self.seller)
        self.copy = self.mirror.variants.get()

    def _order(self, variant_id: object, buyer_id: object) -> PurchaseOrder:
        return PurchaseOrderService().create_purchase_order(
            {
                "company_id": str(self.company.id),
                "warehouse_id": str(self.warehouse.id),
                "buying_entity_id": str(buyer_id),
                "order_details": [{"product_variant_id": str(variant_id), "ordered_qty": 2}],
            }
        )

    def _row(self, **changes: object) -> dict:
        return {
            "product_name": self.product.name,
            "unit_price": "10.000",
            "qty_suggested": 1,
            **changes,
        }

    def test_the_source_entity_can_buy_the_source(self) -> None:
        order = self._order(self.variant.id, self.owner.id)

        self.assertEqual(order.order_details.count(), 1)

    def test_a_mirror_or_another_buyer_is_refused_on_a_new_order(self) -> None:
        for variant, buyer in ((self.copy, self.seller), (self.variant, self.seller)):
            with self.subTest(variant=variant.id, buyer=buyer.id):
                with self.assertRaises(ValidationError):
                    self._order(variant.id, buyer.id)
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_editing_an_order_cannot_add_a_mirror_or_change_the_buyer(self) -> None:
        order = self._order(self.variant.id, self.owner.id)
        line = order.order_details.get()
        kept = {"id": str(line.id), "product_variant_id": str(self.variant.id), "ordered_qty": 2}

        for changes in (
            {"order_details": [kept, {"product_variant_id": str(self.copy.id), "ordered_qty": 1}]},
            {"buying_entity_id": str(self.seller.id)},
        ):
            with self.subTest(changes=list(changes)):
                with self.assertRaises(ValidationError):
                    PurchaseOrderService().update_purchase_order(
                        PurchaseOrder.objects.get(pk=order.pk), dict(changes)
                    )
        order.refresh_from_db()
        self.assertEqual(order.buying_entity_id, self.owner.id)
        self.assertEqual(order.order_details.count(), 1)

    def test_the_api_answers_400_for_a_mirror_on_create_and_on_update(self) -> None:
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)
        order = self._order(self.variant.id, self.owner.id)
        line = {"product_variant_id": str(self.copy.id), "ordered_qty": 1}

        created = self.client.post(
            "/purchase-order/",
            {
                "warehouse_id": str(self.warehouse.id),
                "buying_entity_id": str(self.seller.id),
                "order_details": [line],
            },
            format="json",
        )
        updated = self.client.patch(
            f"/purchase-order/{order.id}/", {"order_details": [line]}, format="json"
        )

        for response in (created, updated):
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
            self.assertIn("mirrored", str(response.data))
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertEqual(order.order_details.get().product_variant_id, self.variant.id)

    def test_sourcing_refuses_a_line_for_a_mirror_or_another_buyer(self) -> None:
        for variant, buyer in ((self.copy, self.owner), (self.variant, self.seller)):
            order = self._order_without_lines(buyer)
            with self.subTest(variant=variant.id):
                with self.assertRaises(ValidationError):
                    SourcingProductService().import_and_add(
                        po=order,
                        supplier_id=str(self.supplier.id),
                        rows=[self._row(variant_id=str(variant.id))],
                    )
        self.assertFalse(PurchaseOrderDetail.objects.exists())

    def _order_without_lines(self, buyer: object) -> PurchaseOrder:
        return PurchaseOrderService().create_purchase_order(
            {
                "company_id": str(self.company.id),
                "warehouse_id": str(self.warehouse.id),
                "buying_entity_id": str(getattr(buyer, "id")),
            }
        )

    def test_sourcing_a_new_size_on_the_source_adds_it_to_the_mirror(self) -> None:
        order = self._order_without_lines(self.owner)

        SourcingProductService().resolve_sourcing_conflicts(
            order,
            [
                {
                    "action": "add_to_existing",
                    "product_id": str(self.product.id),
                    "row": self._row(variant_code="SHIRT-M"),
                }
            ],
        )

        self.assertEqual(
            self.mirror.variants.get(mirror_of__sku_variant_code="SHIRT-M").sku_variant_code,
            "SHIRT-M",
        )

    def test_sourcing_clash_on_the_mirrors_side_adds_nothing(self) -> None:
        other = ProductFactory(
            company=self.company, category=self.category, business_entity=self.seller
        )
        ProductVariantFactory(product=other, sku_variant_code="SHIRT-M")
        order = self._order_without_lines(self.owner)

        with self.assertRaisesMessage(ValidationError, "SHIRT-M"):
            SourcingProductService().resolve_sourcing_conflicts(
                order,
                [
                    {
                        "action": "add_to_existing",
                        "product_id": str(self.product.id),
                        "row": self._row(variant_code="SHIRT-M"),
                    }
                ],
            )

        self.assertEqual(self.product.variants.count(), 1)
        self.assertFalse(PurchaseOrderDetail.objects.exists())

    def _import_new_size(self, buyer: object) -> dict:
        self.product.refresh_from_db()
        return SourcingProductService().import_and_add(
            po=self._order_without_lines(buyer),
            supplier_id=str(self.supplier.id),
            rows=[self._row(category_id=str(self.category.id), dim1_key="size", dim1_value="M")],
        )

    def test_import_and_add_of_a_new_size_reaches_the_mirror(self) -> None:
        self._import_new_size(self.owner)

        added = self.product.variants.exclude(pk=self.variant.pk).get()
        copy = self.mirror.variants.get(mirror_of=added)
        self.assertEqual(copy.sku_variant_code, added.sku_variant_code)
        self.assertFalse(PurchaseOrderDetail.objects.filter(product_variant=copy).exists())

    def test_another_buyer_cannot_import_a_new_size_of_a_mirrored_source(self) -> None:
        with self.assertRaisesMessage(ValidationError, "has mirrored products"):
            self._import_new_size(self.seller)

        self.assertFalse(PurchaseOrderDetail.objects.exists())
        self.assertEqual(self.product.variants.count(), 1)
        self.assertEqual(self.mirror.variants.count(), 1)

    def test_sourcing_skips_a_code_held_only_by_a_mirror(self) -> None:
        type(self.copy).objects.filter(pk=self.copy.pk).update(sku_variant_code="SELL-S")

        result = SourcingProductService().import_and_add(
            po=self._order_without_lines(self.seller),
            supplier_id=str(self.supplier.id),
            rows=[self._row(category_id=str(self.category.id), variant_code="SELL-S")],
        )

        self.assertEqual(result["added"], [])
        self.assertIn("mirrored", result["skipped"][0]["reason"])
        self.assertFalse(PurchaseOrderDetail.objects.exists())
        self.assertEqual(self.mirror.variants.count(), 1)
        self.assertFalse(ProductVariantWarehouse.objects.filter(product_variant=self.copy).exists())

    def test_sourcing_cannot_add_a_size_to_a_mirror(self) -> None:
        order = self._order_without_lines(self.seller)

        result = SourcingProductService().resolve_sourcing_conflicts(
            order,
            [
                {
                    "action": "add_to_existing",
                    "product_id": str(self.mirror.id),
                    "row": self._row(variant_code="SHIRT-XL"),
                }
            ],
        )

        self.assertEqual(result["added"], [])
        self.assertEqual(self.mirror.variants.count(), 1)

    def test_purchase_order_import_refuses_a_mirrored_source_and_a_mirrors_code(self) -> None:
        type(self.copy).objects.filter(pk=self.copy.pk).update(sku_variant_code="SELL-S")

        def sheets(code: str) -> list[ParsedPoSheet]:
            rows = [PoLineRow(code, 2, Decimal("10"), 0)]
            return [ParsedPoSheet("PO 1 April 2025", date(2025, 4, 1), 2200, rows)]

        with self.assertRaisesMessage(ValidationError, "SELL-S"):
            build_po_variant_map(self.company, sheets("SELL-S"))
        with self.assertRaisesMessage(ValidationError, "mirrored products"):
            PurchaseOrderImportService().import_purchase_orders(
                self.company,
                self.warehouse,
                self.supplier,
                sheets("SHIRT-S"),
                build_po_variant_map(self.company, sheets("SHIRT-S")),
            )
        self.assertFalse(PurchaseOrder.objects.exists())
