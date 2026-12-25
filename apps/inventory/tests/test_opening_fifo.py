from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from openpyxl import Workbook

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import (
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
    StockValueEntry,
)
from apps.inventory.tests.factories import ProductVariantWarehouseFactory
from apps.inventory.tests.test_stock_value import assert_rows_match_layer
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import WarehouseFactory


class OpeningFifoTest(TestCase):
    def setUp(self):
        self.entity = BusinessEntityFactory()
        self.warehouse = WarehouseFactory(company=self.entity.company)
        product = ProductFactory(company=self.entity.company, business_entity=self.entity)
        self.variant = ProductVariantFactory(product=product, sku_variant_code="SKU-1")
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "finops.xlsx"

    def workbook(self, stock_rows, cost_rows):
        book = Workbook()
        stock = book.active
        stock.title = "raw data stock desty"
        stock.append([None] * 5 + ["SKU Master"] + [None] * 6 + ["Fisik", None, "Pesanan"])
        for sku, physical, reserved in stock_rows:
            stock.append([None] * 5 + [sku] + [None] * 6 + [physical, None, reserved])
        costs = book.create_sheet("Master SKU Variant")
        costs.append([None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"])
        for sku, cost in cost_rows:
            costs.append([None] * 6 + [sku] + [None] * 6 + [cost])
        book.save(self.path)
        book.close()

    def run_import(self, opening_date: str = "2026-10-01") -> None:
        call_command(
            "import_opening_fifo",
            company=str(self.entity.company_id),
            entity=str(self.entity.pk),
            warehouse=str(self.warehouse.pk),
            opening_date=opening_date,
            workbook=str(self.path),
        )

    def test_import_aggregates_stock_and_retry_preserves_consumption(self):
        self.workbook(
            [("SKU-1", 5, 1), ("SKU-1", 2, 1), ("ignored", 3, 0)],
            [("SKU-1", "10.25"), ("ZERO", 0)],
        )
        self.run_import()
        layer = ProductCogs.objects.get()
        self.assertEqual(layer.original_qty, 5)
        self.assertEqual(layer.original_cost, Decimal("51.25"))
        self.assertEqual(layer.buying_entity, self.entity)
        self.assertEqual(ProductVariantWarehouse.objects.get().physical_qty, 5)
        self.assertFalse(StockMovement.objects.exists())
        entry = StockValueEntry.objects.get()
        self.assertEqual(
            (entry.cause, entry.quantity, entry.remaining_cost, entry.received_cost),
            ("opening_stock", 5, Decimal("51.25"), Decimal("51.25")),
        )
        self.assertEqual(entry.occurred_at, datetime(2026, 10, 1, tzinfo=COMPANY_TZ))
        assert_rows_match_layer(self, layer)
        layer.remaining_qty = 2
        layer.remaining_cost = Decimal("20.50")
        layer.save(update_fields=["remaining_qty", "remaining_cost"])
        self.run_import()
        layer.refresh_from_db()
        self.assertEqual(layer.remaining_qty, 2)
        self.assertEqual(ProductCogs.objects.count(), 1)
        self.workbook([("SKU-1", 6, 0)], [("SKU-1", "10.25")])
        with self.assertRaises(CommandError):
            self.run_import()
        layer.refresh_from_db()
        self.assertEqual(layer.remaining_qty, 2)

    def test_invalid_quantities_cost_and_unmatched_sku_are_atomic(self):
        for stock, costs in [
            ([("SKU-1", 1.5, 0)], [("SKU-1", 10)]),
            ([("SKU-1", 1, 2)], [("SKU-1", 10)]),
            ([("SKU-1", 1, 2), ("SKU-1", 5, 0)], [("SKU-1", 10)]),
            ([("SKU-1", -1, 0)], [("SKU-1", 10)]),
            ([("SKU-1", 1, 0)], [("SKU-1", -1)]),
            ([("UNKNOWN", 1, 0)], [("UNKNOWN", 10)]),
            ([("SKU-1", 0, 0)], [("SKU-1", 10)]),
        ]:
            with self.subTest(stock=stock, costs=costs):
                self.workbook(stock, costs)
                with self.assertRaises(CommandError):
                    self.run_import()
                self.assertFalse(ProductCogs.objects.exists())
                self.assertFalse(ProductVariantWarehouse.objects.exists())

    def test_existing_stock_and_wrong_entity_are_rejected(self):
        self.workbook([("SKU-1", 2, 0)], [("SKU-1", 10)])
        stock = ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=1
        )
        with self.assertRaises(CommandError):
            self.run_import()
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 1)
        stock.delete()
        self.variant.product.business_entity = BusinessEntityFactory(company=self.entity.company)
        self.variant.product.save(update_fields=["business_entity"])
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertFalse(ProductCogs.objects.exists())

    def test_second_warehouse_cannot_import_disjoint_skus(self):
        self.workbook([("SKU-1", 2, 0)], [("SKU-1", 10)])
        self.run_import()
        ProductVariantFactory(product=self.variant.product, sku_variant_code="SKU-2")
        self.warehouse = WarehouseFactory(company=self.entity.company)
        self.workbook([("SKU-2", 3, 0)], [("SKU-2", 20)])
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(ProductCogs.objects.count(), 1)

    def test_zero_cost_is_valid_without_a_stock_movement(self):
        self.workbook([("SKU-1", 2, 0)], [("SKU-1", 0)])
        self.run_import()
        layer = ProductCogs.objects.get()
        self.assertEqual(layer.cogs_amount, Decimal("0"))
        self.assertEqual(layer.original_cost, Decimal("0"))
        self.assertFalse(StockMovement.objects.exists())

    def test_configured_opening_rejects_mismatched_cutoff(self):
        close = PeriodCloseFactory(
            company=self.entity.company, business_entity=self.entity, period="2026-09"
        )
        self.workbook([("SKU-1", 2, 0)], [("SKU-1", 10)])
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertFalse(ProductCogs.objects.exists())
        self.assertFalse(ProductVariantWarehouse.objects.exists())
        cutoff = period_bounds(self.entity.company, close.period)[1]
        self.run_import(cutoff.date().isoformat())
        self.assertEqual(StockValueEntry.objects.get().owner_period, close.period)
