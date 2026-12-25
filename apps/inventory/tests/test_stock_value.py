"""Stock value rows: a layer's rows always add up to the live layer."""

from datetime import UTC, date, datetime
from decimal import Decimal
from importlib import import_module
from io import StringIO

from django.apps import apps
from django.db.models import Sum
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.catalog.tests.factories import ProductVariantFactory
from apps.finance.models import IntercompanyFifoPosting
from apps.finance.services.period_service import day_start, period_for
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import ProductCogs, StockMovement, StockValueEntry
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.services.stock_value_service import layer_value
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.purchasing.models import PurchaseOrder
from apps.purchasing.tests.factories import PurchaseOrderDetailFactory, PurchaseOrderFactory
from apps.sales.services.cogs_consumption import CogsConsumptionService
from apps.sales.services.sales_import_service import SalesImportService
from apps.sales.services.sales_service import SalesOrderService
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, WarehouseFactory
from core.parsers.import_sales_parser import ParsedSalesItem, ParsedSalesOrder
from core.services.migrate_service import step_reset

MARCH = datetime(2026, 3, 10, 12, tzinfo=UTC)
APRIL = datetime(2026, 4, 10, 12, tzinfo=UTC)


def write_starting_balances() -> None:
    migration = import_module("apps.inventory.migrations.0042_stock_value_starting_balance")
    migration.write_starting_balances(apps, None)


def assert_rows_match_layer(case: TestCase, layer: ProductCogs) -> None:
    layer.refresh_from_db()
    totals = StockValueEntry.objects.filter(layer_id=str(layer.pk)).aggregate(
        quantity=Sum("quantity"),
        remaining_cost=Sum("remaining_cost"),
        received_cost=Sum("received_cost"),
    )
    live = layer_value(layer)
    case.assertEqual(totals["quantity"], live.quantity)
    case.assertEqual(totals["remaining_cost"], live.remaining_cost)
    case.assertEqual(totals["received_cost"], live.received_cost)


class StockValueTestCase(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.warehouse = WarehouseFactory(company=self.company)
        self.variant = ProductVariantFactory(
            company=self.company,
            product__company=self.company,
            product__business_entity=self.entity,
            total_available_qty=100,
        )
        ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.variant,
            physical_qty=100,
        )

    def layer(self, **fields: object) -> ProductCogs:
        defaults: dict[str, object] = {
            "company": self.company,
            "warehouse": self.warehouse,
            "product_variant": self.variant,
            "buying_entity": self.entity,
            "original_qty": 10,
            "remaining_qty": 10,
            "cogs_amount": Decimal("100.00"),
        }
        return ProductCogsFactory(**{**defaults, **fields})


class WriterTest(StockValueTestCase):
    def test_adjustments_of_one_layer_on_two_dates_keep_their_own_dates(self) -> None:
        old = self.layer()
        write_starting_balances()
        base = {"variant_id": str(self.variant.pk), "warehouse_id": str(self.warehouse.pk)}

        InventoryService().adjust_stock_batch(
            [
                {
                    **base,
                    "type": "add",
                    "qty": 2,
                    "unit_cost": Decimal("50.00"),
                    "received_date": date(2026, 1, 1),
                    "occurred_at": MARCH,
                },
                {**base, "type": "min", "qty": 3, "reason": "adjustment", "occurred_at": APRIL},
            ],
            company_id=str(self.company.pk),
            costed=True,
        )

        new = ProductCogs.objects.exclude(pk=old.pk).get()
        assert_rows_match_layer(self, old)
        assert_rows_match_layer(self, new)
        rows = StockValueEntry.objects.filter(layer_id=str(new.pk)).order_by("occurred_at")
        self.assertEqual(
            [(row.quantity, row.occurred_at, row.owner_period) for row in rows],
            [
                (2, MARCH, period_for(self.company, MARCH)),
                (-2, APRIL, period_for(self.company, APRIL)),
            ],
        )
        self.assertEqual(
            {row.source_id for row in rows},
            {str(pk) for pk in StockMovement.objects.values_list("pk", flat=True)},
        )

    def test_old_layer_sale_cancel_and_return_add_up_without_a_debt_row(self) -> None:
        layer = self.layer()
        write_starting_balances()
        order = SalesOrderFactory(company=self.company, warehouse=self.warehouse)
        item = SalesOrderItemFactory(
            sales_order=order,
            product_variant=self.variant,
            business_entity=self.entity,
            quantity=4,
        )

        SalesOrderService().confirm_order(order, MARCH)
        assert_rows_match_layer(self, layer)
        item.refresh_from_db()
        CogsConsumptionService().partial_reverse_fifo(item, 1, APRIL)
        assert_rows_match_layer(self, layer)
        CogsConsumptionService().reverse_fifo(item, APRIL)
        assert_rows_match_layer(self, layer)

        self.assertEqual(
            sorted(
                StockValueEntry.objects.filter(source_id=str(item.pk)).values_list(
                    "cause", "quantity"
                )
            ),
            [("cancel", 3), ("return", 1), ("sale", -4)],
        )
        self.assertFalse(IntercompanyFifoPosting.objects.exists())

    def test_receipt_and_its_correction_add_up(self) -> None:
        po = PurchaseOrderFactory(
            company=self.company, warehouse=self.warehouse, buying_entity=self.entity
        )
        detail = PurchaseOrderDetailFactory(
            company=self.company, purchase_order=po, product_variant=self.variant
        )
        line = {
            "product_variant_id": str(self.variant.pk),
            "purchase_order_detail": detail,
            "unit_price_base": Decimal("100.00"),
            "received_date": date(2026, 3, 5),
            "received_qty": 5,
            "updated_qty": 0,
        }
        service = InventoryService()
        no_fees = {"freight_bill": Decimal("0"), "value_fee_bills": (Decimal("0"), Decimal("0"))}

        service.update_cogs_on_po(po, PurchaseOrder.POStatus.DELIVERED, [line], **no_fees)
        layer = ProductCogs.objects.get()
        assert_rows_match_layer(self, layer)
        self.assertEqual(
            StockValueEntry.objects.get().occurred_at,
            day_start(date(2026, 3, 5), timezone.now()),
        )

        service.update_cogs_on_po(
            po,
            PurchaseOrder.POStatus.DELIVERED,
            [{**line, "received_qty": 3, "updated_qty": 5}],
            **no_fees,
        )
        assert_rows_match_layer(self, layer)
        self.assertEqual(StockValueEntry.objects.filter(cause="receipt_correction").count(), 1)

    def test_partly_sold_layer_through_freight_and_goods_settlement(self) -> None:
        po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            buying_entity=self.entity,
            status=PurchaseOrder.POStatus.DELIVERED,
        )
        detail = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=po,
            product_variant=self.variant,
            ordered_qty=10,
            received_qty=10,
        )
        layer = self.layer(purchase_order_detail=detail, remaining_qty=6)
        write_starting_balances()
        service = InventoryService()

        service.update_cogs_on_po(
            po,
            PurchaseOrder.POStatus.COMPLETED,
            [],
            freight_bill=Decimal("100.00"),
            value_fee_bills=(Decimal("0"), Decimal("0")),
            closing_at=MARCH,
        )
        assert_rows_match_layer(self, layer)
        service.settle_po_goods_cost(po, {str(detail.pk): Decimal("2000.00")}, MARCH)
        assert_rows_match_layer(self, layer)

        settled = StockValueEntry.objects.exclude(cause="starting_balance")
        self.assertEqual(
            sorted(settled.values_list("cause", "occurred_at")),
            [("freight_settlement", MARCH), ("goods_settlement", MARCH)],
        )


class SalesImportRowsTest(StockValueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, platform="SHOPEE"
        )

    def import_order(self) -> None:
        parsed = ParsedSalesOrder(
            order_number="PKG-VALUE-1",
            status="COMPLETED",
            is_stock_affecting=True,
            order_date=MARCH,
            customer_name="Test Customer",
            courier_name="JNE",
            tracking_number="TRK001",
            subtotal=200000,
            net_revenue=200000,
            sheet_name="Sales Test 2026",
            items=[
                ParsedSalesItem(
                    sku_code=self.variant.sku_variant_code,
                    quantity=2,
                    selling_price=100000,
                    line_total=200000,
                )
            ],
        )
        SalesImportService().import_sales(
            company=self.company,
            warehouse=self.warehouse,
            variant_map={self.variant.sku_variant_code: str(self.variant.pk)},
            parsed_orders=[parsed],
            channel_id=str(self.channel.pk),
        )

    def monthly_totals(self) -> dict[str, int]:
        rows = StockValueEntry.objects.values_list("owner_period").annotate(Sum("quantity"))
        return {period: total for period, total in rows if total}

    def test_repeated_import_keeps_rows_equal_to_the_live_layer(self) -> None:
        # Three units were used before the starting balance.
        layer = self.layer(remaining_qty=7)
        write_starting_balances()

        self.import_order()
        assert_rows_match_layer(self, layer)
        first = self.monthly_totals()
        self.import_order()

        assert_rows_match_layer(self, layer)
        self.assertEqual(self.monthly_totals(), first)

    def test_reimport_after_the_sale_month_closed_settles(self) -> None:
        layer = self.layer()
        write_starting_balances()
        self.import_order()
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period=period_for(self.company, MARCH),
            is_opening=False,
        )

        self.import_order()
        assert_rows_match_layer(self, layer)
        settled = self.monthly_totals()
        self.import_order()

        assert_rows_match_layer(self, layer)
        self.assertEqual(self.monthly_totals(), settled)


class StartingBalanceTest(StockValueTestCase):
    def test_each_layer_gets_one_row_and_an_entity_without_layers_none(self) -> None:
        empty = BusinessEntityFactory(company=self.company)
        used = self.layer(remaining_qty=0)
        partly = self.layer(remaining_qty=4)

        write_starting_balances()

        assert_rows_match_layer(self, used)
        assert_rows_match_layer(self, partly)
        self.assertEqual(StockValueEntry.objects.count(), 2)
        self.assertFalse(StockValueEntry.objects.filter(owner=empty).exists())
        self.assertEqual(StockValueEntry.objects.filter(owner=self.entity).count(), 2)
        self.assertEqual(
            set(StockValueEntry.objects.values_list("cause", "owner_period")),
            {("starting_balance", period_for(self.company, timezone.now()))},
        )


class ResetTest(TransactionTestCase):
    def test_clearing_the_data_clears_the_rows(self) -> None:
        ProductCogsFactory()
        write_starting_balances()

        step_reset(StringIO())

        self.assertFalse(StockValueEntry.objects.exists())
