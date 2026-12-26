from datetime import date
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ValidationError
from openpyxl import Workbook
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import (
    ProductFactory,
    ProductVariantFactory,
    before_entity_lock,
    create_mirror_of,
    move_product,
)
from apps.inventory.models import ProductCogs, ProductVariantWarehouse, StockMovement
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.services.opening_fifo_service import import_opening_fifo
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory


class MirroredStockGuardTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.seller = BusinessEntityFactory(company=self.company)
        self.warehouse = WarehouseFactory(company=self.company)
        product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=BusinessEntityFactory(company=self.company),
        )
        ProductVariantFactory(product=product, sku_variant_code="SHIRT-S")
        self.copy = create_mirror_of(product, self.seller).variants.get()
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

    def _assert_no_stock(self) -> None:
        self.assertFalse(ProductVariantWarehouse.objects.filter(product_variant=self.copy).exists())
        self.assertFalse(StockMovement.objects.filter(product_variant=self.copy).exists())
        self.assertFalse(ProductCogs.objects.filter(product_variant=self.copy).exists())

    def test_costed_and_plain_adjustments_are_refused_and_leave_no_stock_row(self) -> None:
        update = {
            "variant_id": str(self.copy.id),
            "warehouse_id": str(self.warehouse.id),
            "type": "add",
            "qty": 5,
        }
        for url, body in (
            ("/inventory/adjust/", update),
            (
                "/inventory/adjust-costed/",
                [
                    {
                        **update,
                        "unit_cost": "10.00",
                        "reason": StockMovement.AdjustmentReason.values[0],
                    }
                ],
            ),
        ):
            with self.subTest(url=url):
                response = self.client.post(url, body, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("mirrored", response.data["error"])
        self._assert_no_stock()

    def test_mirror_product_detail_shows_the_sources_stock_cost(self) -> None:
        source = self.copy.stock_variant
        ProductVariantWarehouseFactory(
            product_variant=source, warehouse=self.warehouse, physical_qty=4
        )
        ProductCogsFactory(
            company=self.company,
            product_variant=source,
            warehouse=self.warehouse,
            cogs_amount=1234,
            original_qty=4,
            remaining_qty=4,
        )

        response = self.client.get(f"/product/{self.copy.product_id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        variant = response.data["variants"][0]
        self.assertEqual(variant["unit_stock_cost"], "1234.00")
        self.assertEqual(variant["stock_cost_total"], "4936.00")

    def test_reconciliation_on_the_mirrors_channel_changes_nothing_and_says_why(self) -> None:
        result = InventoryService().reconcile_marketplace_stock(
            [{"sku": "SHIRT-S", "qty": 9}],
            str(self.warehouse.id),
            str(self.company.id),
            "Shopee",
            business_entity_id=self.seller.id,
        )

        self.assertEqual(result["reconciled"], [])
        self.assertIn("mirrored", result["not_found"][0]["reason"])
        self._assert_no_stock()

    def test_reconciliation_that_waits_out_a_swap_gives_the_old_source_no_stock(self) -> None:
        source = self.copy.stock_variant
        owner_id = source.product.business_entity_id
        ProductVariantWarehouseFactory(
            product_variant=source, warehouse=self.warehouse, physical_qty=10
        )

        with patch(
            "apps.inventory.services.inventory_service.lock_company_entities",
            side_effect=before_entity_lock(partial(move_product, source.product, self.seller.id)),
        ) as lock:
            result = InventoryService().reconcile_marketplace_stock(
                [{"sku": "SHIRT-S", "qty": 9}],
                str(self.warehouse.id),
                str(self.company.id),
                "Shopee",
                business_entity_id=owner_id,
            )

        lock.assert_called_once()
        self.assertIn("mirrored", result["not_found"][0]["reason"])
        self.assertFalse(source.warehouse_stocks.exists())
        self.assertEqual(
            list(ProductVariantWarehouse.objects.values_list("product_variant", "physical_qty")),
            [(self.copy.pk, 10)],
        )

    def test_costed_adjustment_that_waits_out_a_swap_is_refused(self) -> None:
        source = self.copy.stock_variant
        # Stock elsewhere only, so this adjustment would have to create the stock row.
        ProductVariantWarehouseFactory(
            product_variant=source,
            warehouse=WarehouseFactory(company=self.company),
            physical_qty=10,
        )
        update = {
            "variant_id": str(source.id),
            "warehouse_id": str(self.warehouse.id),
            "type": "add",
            "qty": 5,
            "unit_cost": "10.00",
            "reason": StockMovement.AdjustmentReason.values[0],
        }

        with (
            patch(
                "apps.inventory.services.inventory_service.lock_company_entities",
                side_effect=before_entity_lock(
                    partial(move_product, source.product, self.seller.id)
                ),
            ) as lock,
            self.assertRaisesMessage(ValidationError, "mirrored"),
        ):
            InventoryService().adjust_stock_batch(
                [update], company_id=str(self.company.id), costed=True
            )

        lock.assert_called_once()
        self.assertEqual(
            list(ProductVariantWarehouse.objects.values_list("product_variant", "physical_qty")),
            [(source.pk, 10)],
        )

    def test_opening_stock_load_is_refused(self) -> None:
        book = Workbook()
        stock = book.active
        assert stock is not None
        stock.title = "raw data stock desty"
        stock.append([None] * 5 + ["SKU Master"] + [None] * 6 + ["Fisik", None, "Pesanan"])
        stock.append([None] * 5 + ["SHIRT-S"] + [None] * 6 + [5, None, 0])
        costs = book.create_sheet("Master SKU Variant")
        costs.append([None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"])
        costs.append([None] * 6 + ["SHIRT-S"] + [None] * 6 + [10])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "finops.xlsx"
            book.save(path)

            with self.assertRaisesMessage(ValidationError, "mirrored"):
                import_opening_fifo(
                    self.company, self.seller, self.warehouse, date(2026, 10, 1), str(path)
                )

        self._assert_no_stock()
