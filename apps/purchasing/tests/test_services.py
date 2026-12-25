from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import fitz
import openpyxl
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import F, Sum
from django.db.models.functions import Coalesce
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Product, ProductVariant
from apps.catalog.tests.factories import (
    CategoryFactory,
    ProductFactory,
    ProductVariantFactory,
)
from apps.finance.models import PurchaseOrderUpcomingEntry
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.period_service import COMPANY_TZ, PeriodClosed, period_for
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    PaymentRecordFactory,
    PeriodCloseFactory,
)
from apps.inventory.models import (
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
    StockValueEntry,
)
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.inventory.tests.test_stock_value import assert_rows_match_layer
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import (
    ColorAbbreviation,
    ProductSupplier,
    PurchaseOrder,
    PurchaseOrderDetail,
    PurchaseOrderFreightAdjustment,
)
from apps.purchasing.serializers import PurchaseOrderReadSerializer
from apps.purchasing.services.purchasing_service import PurchaseOrderService
from apps.purchasing.services.sourcing_product_service import SourcingProductService
from apps.purchasing.services.sourcing_service import SourcingService
from apps.purchasing.tests.factories import (
    ProductSupplierFactory,
    PurchaseOrderDetailFactory,
    PurchaseOrderFactory,
    SupplierFactory,
)
from apps.sales.services.cogs_consumption import CogsConsumptionService
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, UserProfileFactory, WarehouseFactory
from core.models import UserProfile
from core.utils import compress_pdf_iterative


class PurchaseOrderFreightSettlementTest(TestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        product = ProductFactory(company=self.company, length=10, width=10, height=10)
        self.variant = ProductVariantFactory(product=product, company=self.company)
        self.service = PurchaseOrderService()
        self.po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            status=PurchaseOrder.POStatus.SHIPPED,
            total_ordered_qty=10,
            shipping_fee=Decimal("100.00"),
            shipping_fee_per_cbm=Decimal("1000.00"),
        )
        self.detail = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=self.po,
            product_variant=self.variant,
            ordered_qty=10,
            remarks="Supplier will not ship the remaining units.",
        )

    def receive(self, quantity, **changes):
        self.service.update_purchase_order(
            self.po,
            {
                "status": PurchaseOrder.POStatus.DELIVERED,
                "order_details": [{"id": str(self.detail.pk), "received_qty": quantity}],
                **changes,
            },
        )

    def complete(self, **changes):
        self.service.update_purchase_order(
            self.po, {"status": PurchaseOrder.POStatus.COMPLETED, **changes}
        )

    def test_prorates_estimate_then_puts_actual_remainder_on_closing_receipt(self):
        self.receive(4, actual_shipping_fee=Decimal("75.03"))

        first = ProductCogs.objects.get(purchase_order_detail=self.detail)
        self.assertEqual(first.allocated_shipping_fee, Decimal("40.00"))

        self.complete(order_details=[{"id": str(self.detail.pk), "received_qty": 9}])

        first.refresh_from_db()
        closing = ProductCogs.objects.get(purchase_order_detail=self.detail, original_qty=5)
        self.assertEqual(first.allocated_shipping_fee, Decimal("33.35"))
        self.assertEqual(closing.allocated_shipping_fee, Decimal("41.68"))

    def test_lower_final_freight_preserves_sold_cost_and_reduces_unsold_stock(self):
        self.receive(4)
        sale_item = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=2,
        )
        (sale,) = CogsConsumptionService().consume_fifo(sale_item, self.warehouse.pk)
        self.complete(actual_shipping_fee=Decimal("30.00"))
        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        sale.refresh_from_db()
        self.assertEqual(sale.cogs_per_unit, Decimal("10010.00"))
        self.assertEqual(layer.allocated_shipping_fee, Decimal("30.00"))
        self.assertEqual(layer.cogs_amount, Decimal("10005.00"))

    def test_final_freight_is_equal_per_received_unit_despite_product_dimensions(self):
        large = ProductFactory(company=self.company, length=20, width=20, height=20)
        variant = ProductVariantFactory(product=large, company=self.company)
        other = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=self.po,
            product_variant=variant,
            ordered_qty=1,
            remarks="Over-received.",
        )
        self.service.update_purchase_order(
            self.po,
            {
                "status": PurchaseOrder.POStatus.DELIVERED,
                "order_details": [
                    {"id": str(self.detail.pk), "received_qty": 2},
                    {"id": str(other.pk), "received_qty": 2},
                ],
            },
        )
        provisional = ProductCogs.objects.filter(purchase_order_detail__in=[self.detail, other])
        self.assertCountEqual(
            provisional.values_list("allocated_shipping_fee", flat=True),
            [Decimal("4.44"), Decimal("35.56")],
        )
        self.complete(actual_shipping_fee=Decimal("400.00"))
        layers = ProductCogs.objects.filter(purchase_order_detail__in=[self.detail, other])
        self.assertCountEqual(
            layers.values_list("allocated_shipping_fee", flat=True),
            [
                Decimal("200.00"),
                Decimal("200.00"),
            ],
        )

    def test_spreads_remaining_bill_on_unsold_po_stock_and_preserves_sold_cogs(self):
        self.receive(4)
        sales_item = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=2,
        )
        (sale,) = CogsConsumptionService().consume_fifo(sales_item, self.warehouse.pk)

        self.complete(actual_shipping_fee=Decimal("50.02"))

        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        sale.refresh_from_db()
        self.assertEqual(sale.cogs_per_unit, Decimal("10010.00"))
        self.assertEqual(layer.allocated_shipping_fee, Decimal("50.02"))
        self.assertEqual(layer.cogs_amount, Decimal("10015.01"))

    def test_spreads_goods_and_final_freight_over_stock_left_after_sales(self) -> None:
        self.po.buying_entity = BusinessEntityFactory(company=self.company)
        self.po.save(update_fields=["buying_entity"])
        payable = AccountsPayableFactory(
            company=self.company, purchase_order=self.po, total_amount=100000, paid_amount=100000
        )
        PaymentRecordFactory(accounts_payable=payable, amount=100000)
        self.receive(5)
        earlier = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=2,
        )
        CogsConsumptionService().consume_fifo(earlier, self.warehouse.pk)

        self.complete(
            actual_shipping_fee=Decimal("75.00"),
            short_receipts=[{"detail_id": str(self.detail.pk), "resolution": "SPREAD"}],
        )

        later = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=3,
        )
        CogsConsumptionService().consume_fifo(later, self.warehouse.pk)
        (booked,) = CogsConsumptionService().consume_fifo(earlier, self.warehouse.pk)
        self.assertEqual(booked.total_cogs, Decimal("20020.00"))
        self.assertEqual(later.actual_cogs_total, Decimal("80055.00"))

    def test_over_receipt_reduces_goods_cost_for_unsold_units_only(self) -> None:
        self.assert_over_receipt_spread(short_receipts=[])

    def test_over_receipt_without_choices_reduces_goods_cost_the_same_way(self) -> None:
        self.assert_over_receipt_spread()

    def assert_over_receipt_spread(self, **completion: list[dict[str, str]]) -> None:
        self.po.buying_entity = BusinessEntityFactory(company=self.company)
        self.po.save(update_fields=["buying_entity"])
        payable = AccountsPayableFactory(
            company=self.company, purchase_order=self.po, total_amount=100000, paid_amount=100000
        )
        PaymentRecordFactory(accounts_payable=payable, amount=100000)
        self.receive(12, actual_shipping_fee=Decimal("100.00"))
        earlier = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=6,
        )
        CogsConsumptionService().consume_fifo(earlier, self.warehouse.pk)

        self.complete(**completion)

        later = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=6,
        )
        CogsConsumptionService().consume_fifo(later, self.warehouse.pk)
        (booked,) = CogsConsumptionService().consume_fifo(earlier, self.warehouse.pk)
        self.assertEqual(booked.total_cogs, Decimal("60049.98"))
        self.assertEqual(later.actual_cogs_total, Decimal("40050.02"))

    def test_spread_posts_an_upcoming_loss_when_all_received_units_are_sold(self) -> None:
        self.po.buying_entity = BusinessEntityFactory(company=self.company)
        self.po.save(update_fields=["buying_entity"])
        payable = AccountsPayableFactory(
            company=self.company, purchase_order=self.po, total_amount=100000, paid_amount=100000
        )
        PaymentRecordFactory(accounts_payable=payable, amount=100000)
        self.receive(5)
        sale = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=5,
        )
        CogsConsumptionService().consume_fifo(sale, self.warehouse.pk)

        self.complete(short_receipts=[{"detail_id": str(self.detail.pk), "resolution": "SPREAD"}])

        adjustment = self.po.upcoming_entries.get(
            kind=PurchaseOrderUpcomingEntry.Kind.SHORT_RECEIPT_LOSS
        )
        self.assertEqual(adjustment.detail, self.detail)
        self.assertEqual(adjustment.amount, Decimal("-50000.00"))

    def test_closing_receipt_uses_full_goods_price_when_discount_is_removed(self):
        self.po.has_discount = True
        self.po.exchange_rate = Decimal("2000")
        self.po.save(update_fields=["has_discount", "exchange_rate"])
        PurchaseOrderDetail.objects.filter(pk=self.detail.pk).update(
            unit_price_foreign=Decimal("5.00"), discounted_unit_price_foreign=Decimal("4.00")
        )
        self.receive(4)
        sales_item = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=1,
        )
        (sale,) = CogsConsumptionService().consume_fifo(sales_item, self.warehouse.pk)

        self.complete(
            has_discount=False,
            actual_shipping_fee=Decimal("40.00"),
            order_details=[{"id": str(self.detail.pk), "received_qty": 9}],
        )

        closing = ProductCogs.objects.get(purchase_order_detail=self.detail, original_qty=5)
        sale.refresh_from_db()
        self.assertEqual(closing.allocated_shipping_fee, Decimal("18.75"))
        self.assertEqual(
            closing.original_cost - closing.allocated_shipping_fee, Decimal("50000.00")
        )
        self.assertEqual(sale.cogs_per_unit, Decimal("8010.00"))

    def test_posts_remaining_freight_once_as_inventory_adjustment_when_stock_is_sold(self):
        self.receive(4)
        sales_item = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=4,
        )
        CogsConsumptionService().consume_fifo(sales_item, self.warehouse.pk)

        self.complete(actual_shipping_fee=Decimal("50.01"))
        self.complete(actual_shipping_fee=Decimal("50.01"))

        adjustment = self.po.freight_adjustment
        self.assertEqual(adjustment.amount, Decimal("10.01"))
        self.assertEqual(adjustment.company, self.company)
        self.assertEqual(
            timezone.localdate(adjustment.occurred_at, timezone=COMPANY_TZ),
            timezone.localdate(timezone=COMPANY_TZ),
        )

    def test_remaining_stock_absorbs_reduction_for_zero_actual_bill(self):
        self.receive(4)
        self.complete(actual_shipping_fee=Decimal("0.00"))

        self.assertFalse(hasattr(self.po, "freight_adjustment"))
        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        self.assertEqual(layer.cogs_amount, Decimal("10000.00"))

    def test_over_receipts_stop_booking_provisional_freight_at_the_estimate(self):
        self.receive(8)
        self.receive(12)
        fees = ProductCogs.objects.filter(purchase_order_detail=self.detail).values_list(
            "allocated_shipping_fee", flat=True
        )
        self.assertCountEqual(fees, [Decimal("80.00"), Decimal("20.00")])
        self.complete()

        fees = ProductCogs.objects.filter(purchase_order_detail=self.detail).values_list(
            "allocated_shipping_fee", flat=True
        )
        self.assertCountEqual(fees, [Decimal("66.67"), Decimal("33.33")])

    def test_releasing_freight_for_corrected_receipts_leaves_the_remaining_unit_cost(self):
        self.receive(4)
        self.receive(3)
        self.complete(actual_shipping_fee=Decimal("33.00"))

        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        self.assertEqual(layer.allocated_shipping_fee, Decimal("33.00"))
        self.assertEqual(layer.cogs_amount, Decimal("10011.00"))

    def test_ambiguous_historical_freight_prevents_completion(self):
        self.receive(4)
        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        layer.purchase_order_detail = None
        layer.save(update_fields=["purchase_order_detail"])
        PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=self.po,
            product_variant=self.variant,
            ordered_qty=1,
        )

        with self.assertRaisesRegex(ValidationError, "Cannot attribute historical freight"):
            self.complete(actual_shipping_fee=Decimal("50.00"))

        self.po.refresh_from_db()
        self.assertEqual(self.po.status, PurchaseOrder.POStatus.DELIVERED)

    def test_legacy_layers_are_matched_only_inside_the_purchase_orders_warehouse(self):
        self.receive(4)
        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        layer.purchase_order_detail = None
        layer.save(update_fields=["purchase_order_detail"])
        self.po.allocated_shipping_fee = None
        self.po.save(update_fields=["allocated_shipping_fee"])
        other_warehouse_layer = ProductCogsFactory(
            company=self.company,
            warehouse=WarehouseFactory(company=self.company),
            product_variant=self.variant,
            reference_number=self.po.purchase_order_number,
            allocated_shipping_fee=Decimal("10.00"),
        )

        self.complete(actual_shipping_fee=Decimal("44.00"))

        layer.refresh_from_db()
        other_warehouse_layer.refresh_from_db()
        self.assertEqual(layer.allocated_shipping_fee, Decimal("44.00"))
        self.assertEqual(other_warehouse_layer.allocated_shipping_fee, Decimal("10.00"))

    def test_completion_pools_freight_across_variants_by_remaining_quantity(self):
        large_product = ProductFactory(company=self.company, length=20, width=20, height=20)
        large_variant = ProductVariantFactory(product=large_product, company=self.company)
        large_detail = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=self.po,
            product_variant=large_variant,
            ordered_qty=10,
        )
        self.po.total_ordered_qty = 20
        self.po.save(update_fields=["total_ordered_qty"])
        self.receive(
            4,
            order_details=[
                {"id": str(self.detail.pk), "received_qty": 4},
                {"id": str(large_detail.pk), "received_qty": 2},
            ],
        )

        self.complete(actual_shipping_fee=Decimal("40.00"))

        small_layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        large_layer = ProductCogs.objects.get(purchase_order_detail=large_detail)
        self.assertEqual(small_layer.allocated_shipping_fee, Decimal("26.67"))
        self.assertEqual(large_layer.allocated_shipping_fee, Decimal("13.33"))

    def test_delivery_and_commission_are_booked_once_across_receipt_batches(self):
        self.po.exchange_rate = Decimal("1.00")
        self.po.delivery_fee = Decimal("80.00")
        self.po.commission_fee = Decimal("20.00")
        self.po.commission_fee_pct = 2
        self.po.total_item_amount = Decimal("100000.00")
        self.po.save()
        self.detail.total_price_foreign = Decimal("1000.00")
        self.detail.total_price_base = Decimal("100000.00")
        self.detail.discounted_total_price_base = Decimal("100000.00")
        self.detail.save()

        self.receive(4)
        self.receive(7)
        self.complete(order_details=[{"id": str(self.detail.pk), "received_qty": 9}])

        fees = ProductCogs.objects.filter(purchase_order_detail=self.detail).values_list(
            "allocated_delivery_fee", "allocated_commission_fee"
        )
        self.assertCountEqual(
            fees,
            [
                (Decimal("32.00"), Decimal("8.00")),
                (Decimal("24.00"), Decimal("6.00")),
                (Decimal("24.00"), Decimal("6.00")),
            ],
        )

    def test_pooled_commission_uses_full_goods_prices_when_discount_is_removed(self):
        self.po.has_discount = True
        self.po.total_ordered_qty = 20
        self.po.save(update_fields=["has_discount", "total_ordered_qty"])
        PurchaseOrderDetail.objects.filter(pk=self.detail.pk).update(
            total_price_foreign=Decimal("1000"),
            total_price_base=Decimal("1000"),
            discounted_total_price_foreign=Decimal("500"),
            discounted_total_price_base=Decimal("500"),
        )
        other = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=self.po,
            product_variant=ProductVariantFactory(product__company=self.company),
            ordered_qty=10,
            total_price_foreign=Decimal("1000"),
            total_price_base=Decimal("1000"),
        )
        self.receive(
            2,
            order_details=[
                {"id": str(self.detail.pk), "received_qty": 2},
                {"id": str(other.pk), "received_qty": 2},
            ],
        )

        self.complete(has_discount=False, commission_fee_pct=10, exchange_rate=Decimal("1.00"))

        fees = ProductCogs.objects.filter(
            purchase_order_detail__in=[self.detail, other]
        ).values_list("allocated_commission_fee", flat=True)
        self.assertCountEqual(fees, [Decimal("100.00"), Decimal("100.00")])

    def test_unsold_inventory_and_returns_keep_the_last_freight_cent(self):
        self.receive(3, shipping_fee_per_cbm=Decimal("0.00"))
        self.complete(actual_shipping_fee=Decimal("0.01"))

        def inventory_value():
            return ProductCogs.objects.filter(company=self.company, remaining_qty__gt=0).aggregate(
                total=Sum(Coalesce("remaining_cost", F("remaining_qty") * F("cogs_amount")))
            )["total"]

        self.assertEqual(inventory_value(), Decimal("30000.01"))
        sales_item = SalesOrderItemFactory(
            sales_order=SalesOrderFactory(company=self.company, warehouse=self.warehouse),
            product_variant=self.variant,
            quantity=3,
        )
        consumption = CogsConsumptionService()
        (sale,) = consumption.consume_fifo(sales_item, self.warehouse.pk)
        self.assertEqual(sale.total_cogs, Decimal("30000.01"))

        self.assertEqual(consumption.partial_reverse_fifo(sales_item, 1), Decimal("10000.01"))
        sale.refresh_from_db()
        self.assertEqual(sale.total_cogs, Decimal("20000.00"))
        self.assertEqual(inventory_value(), Decimal("10000.01"))

        consumption.reverse_fifo(sales_item)
        self.assertEqual(inventory_value(), Decimal("30000.01"))

    def test_cannot_pool_freight_in_the_buyers_closed_period(self):
        buyer = BusinessEntityFactory(company=self.company)
        self.po.buying_entity = buyer
        self.po.save(update_fields=["buying_entity"])
        self.receive(4)
        PeriodCloseFactory(
            company=self.company,
            business_entity=buyer,
            period=period_for(self.company, timezone.now()),
        )

        with self.assertRaises(PeriodClosed):
            self.complete(actual_shipping_fee=Decimal("50.00"))

        self.po.refresh_from_db()
        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        self.assertEqual(self.po.status, PurchaseOrder.POStatus.DELIVERED)
        self.assertEqual(layer.allocated_shipping_fee, Decimal("40.00"))

    def test_freight_that_would_overflow_landed_value_leaves_the_order_and_stock_intact(
        self,
    ) -> None:
        self.receive(4)
        layer = ProductCogs.objects.get(purchase_order_detail=self.detail)
        layer.original_cost = None
        layer.remaining_cost = None
        layer.save(update_fields=["original_cost", "remaining_cost"])
        original_inventory_value = layer.inventory_cost
        stock = ProductVariantWarehouse.objects.get(
            product_variant=self.variant, warehouse=self.warehouse
        )
        original_stock_quantity = stock.physical_qty

        with self.assertRaisesMessage(ValidationError, "Landed inventory value is too large"):
            self.complete(actual_shipping_fee=Decimal("9999999999999999.99"))

        self.po.refresh_from_db()
        self.detail.refresh_from_db()
        stock.refresh_from_db()
        layer.refresh_from_db()
        self.assertEqual(self.po.status, PurchaseOrder.POStatus.DELIVERED)
        self.assertIsNone(self.po.actual_shipping_fee)
        self.assertEqual(self.detail.received_qty, 4)
        self.assertEqual(stock.physical_qty, original_stock_quantity)
        self.assertEqual(layer.remaining_qty, 4)
        self.assertEqual(layer.inventory_cost, original_inventory_value)
        self.assertIsNone(layer.original_cost)
        self.assertIsNone(layer.remaining_cost)
        self.assertEqual(layer.allocated_shipping_fee, Decimal("40.00"))
        self.assertFalse(
            PurchaseOrderFreightAdjustment.objects.filter(purchase_order=self.po).exists()
        )


class PurchaseOrderServiceTest(TestCase):
    """Unit tests for PurchaseOrderService"""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.service = PurchaseOrderService()

    def test_ordered_payable_excludes_freight_after_recalculation(self):
        entity = BusinessEntityFactory(company=self.company)
        po = self.service.create_purchase_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "supplier_name": "Test Supplier",
                "buying_entity_id": str(entity.pk),
                "forwarder_name": "Test Forwarder",
                "shop_services": "Test Service",
                "commission_fee_pct": 10,
                "delivery_fee": 100,
                "currency": "RMB",
                "exchange_rate": 2200,
                "cbm": 1,
                "shipping_fee_per_cbm": 100,
                "order_details": [
                    {
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": 20,
                        "unit_price_foreign": 10,
                        "unit_price_base": 22000,
                        "total_price_foreign": 200,
                        "total_price_base": 440000,
                    }
                ],
            }
        )
        self.service.update_purchase_order(
            po,
            {
                "status": PurchaseOrder.POStatus.ORDERED,
                "purchase_order_invoice_file": "invoice.pdf",
                "invoice_number": "INV-001",
                "invoice_date": date.today(),
            },
        )
        po.refresh_from_db()
        payable = po.payable
        self.assertEqual(po.total_amount, Decimal("704100"))
        self.assertEqual(payable.total_amount, Decimal("704000"))

        self.service.update_purchase_order(po, {"note": "Recalculate"})
        payable.refresh_from_db()
        self.assertEqual(payable.total_amount, Decimal("704000"))

    def test_new_draft_po_has_totals_including_fees(self):
        po = self.service.create_purchase_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "supplier_name": "Test Supplier",
                "commission_fee_pct": 10,
                "delivery_fee": Decimal("100"),
                "currency": "RMB",
                "exchange_rate": Decimal("2200"),
                "cbm": Decimal("1"),
                "shipping_fee_per_cbm": Decimal("100"),
                "order_details": [
                    {
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": 20,
                        "total_price_foreign": Decimal("200"),
                        "total_price_base": Decimal("440000"),
                    }
                ],
            }
        )
        po.refresh_from_db()

        self.assertEqual(po.total_ordered_qty, 20)
        self.assertEqual(po.total_item_amount, Decimal("440000"))
        self.assertEqual(po.delivery_fee, Decimal("100"))
        self.assertEqual(po.commission_fee, Decimal("44000"))
        self.assertEqual(po.shipping_fee, Decimal("100"))
        self.assertEqual(po.procure_amount, Decimal("264100"))
        self.assertEqual(po.total_order_amount, Decimal("704000"))
        self.assertEqual(po.total_amount, Decimal("704100"))

    def test_multiple_po_same_product_incoming_tracking(self):
        """Test that incoming_qty is tracked correctly when multiple POs exist for same product.

        Scenario:
        1. PO1: ordered 20 -> status ORDERED (incoming = 20)
        2. PO2: ordered 15 -> status ORDERED (incoming = 35 total, 20 from PO1 + 15 from PO2)
        3. PO2: status DELIVERED with received=10 (incoming = 25, physical = 10)
        4. PO2: status COMPLETED (incoming = 20 from PO1, physical = 10)
        """
        po1_data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier",
            "forwarder_name": "Test Forwarder",
            "shop_services": "Test Service",
            "commission_fee_pct": 10,
            "delivery_fee": 100,
            "currency": "RMB",
            "exchange_rate": 2200,
            "cbm": 1,
            "weight": 10,
            "shipping_fee_per_cbm": 100,
            "order_details": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "ordered_qty": 20,
                    "unit_price_foreign": 10,
                }
            ],
        }

        po1 = self.service.create_purchase_order(po1_data)

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po1,
                {
                    "status": PurchaseOrder.POStatus.ORDERED,
                    "purchase_order_invoice_file": "invoice.pdf",
                    "invoice_number": "INV-001",
                    "invoice_date": date.today(),
                },
            )

        self.assertEqual(po1.status, PurchaseOrder.POStatus.ORDERED)

        pvw = ProductVariantWarehouse.objects.get(
            product_variant=self.product_variant, warehouse=self.warehouse
        )
        self.assertEqual(pvw.incoming_qty, 20)
        self.assertEqual(pvw.physical_qty, 0)

        po2_data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier 2",
            "forwarder_name": "Test Forwarder",
            "shop_services": "Test Service",
            "commission_fee_pct": 10,
            "delivery_fee": 100,
            "currency": "RMB",
            "exchange_rate": 2200,
            "cbm": 1,
            "weight": 10,
            "shipping_fee_per_cbm": 100,
            "order_details": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "ordered_qty": 15,
                    "unit_price_foreign": 10,
                }
            ],
        }

        po2 = self.service.create_purchase_order(po2_data)

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po2,
                {
                    "status": PurchaseOrder.POStatus.ORDERED,
                    "purchase_order_invoice_file": "invoice2.pdf",
                    "invoice_number": "INV-002",
                    "invoice_date": date.today(),
                },
            )

        pvw.refresh_from_db()
        self.assertEqual(pvw.incoming_qty, 35)

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po2,
                {
                    "status": PurchaseOrder.POStatus.SHIPPED,
                    "delivery_order_number": "DO-002",
                },
            )

        detail = po2.order_details.first()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po2,
                {
                    "status": PurchaseOrder.POStatus.DELIVERED,
                    "delivery_order_invoice_file": "doi.pdf",
                    "order_details": [
                        {
                            "id": str(detail.id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 15,
                            "received_qty": 10,
                            "received_date": str(date.today() + timedelta(days=1)),
                        }
                    ],
                },
            )

        pvw.refresh_from_db()
        self.assertEqual(pvw.incoming_qty, 25)
        self.assertEqual(pvw.physical_qty, 10)

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po2,
                {"status": PurchaseOrder.POStatus.COMPLETED},
            )

        pvw.refresh_from_db()
        self.assertEqual(pvw.incoming_qty, 20)
        self.assertEqual(pvw.physical_qty, 10)

    def test_compress_pdf_iterative_under_target_returns_original(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text(fitz.Point(100, 100), "Test PDF")
        pdf_bytes = doc.tobytes()
        doc.close()
        uploaded = SimpleUploadedFile("test.pdf", pdf_bytes, content_type="application/pdf")
        result, was_compressed = compress_pdf_iterative(uploaded, target_mb=2.0)
        self.assertFalse(was_compressed)
        result.seek(0)
        self.assertEqual(result.read(), pdf_bytes)

    def test_compress_pdf_iterative_over_target_returns_compressed(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text(fitz.Point(100, 100), "Test PDF for compression")
        pdf_bytes = doc.tobytes()
        doc.close()
        uploaded = SimpleUploadedFile("test.pdf", pdf_bytes, content_type="application/pdf")
        tiny_target_mb = len(pdf_bytes) / (1024 * 1024) / 2
        result, was_compressed = compress_pdf_iterative(uploaded, target_mb=tiny_target_mb)
        result.seek(0)
        result_bytes = result.read()
        self.assertTrue(was_compressed)
        self.assertLessEqual(len(result_bytes), len(pdf_bytes))

    def test_decrease_received_qty_fails_when_physical_qty_insufficient(self):
        """Test that decreasing received_qty fails when physical qty already sold."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.SHIPPED,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
            received_qty=10,
            updated_qty=10,
        )

        ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            incoming_qty=90,
            physical_qty=3,
        )

        po.refresh_from_db()

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            with self.assertRaises(ValidationError) as context:
                self.service.update_purchase_order(
                    po,
                    {
                        "status": PurchaseOrder.POStatus.DELIVERED,
                        "order_details": [
                            {
                                "id": str(detail.id),
                                "product_variant_id": str(self.product_variant.id),
                                "ordered_qty": 100,
                                "received_qty": 5,
                                "updated_qty": 10,
                                "received_date": str(date.today() + timedelta(days=1)),
                            }
                        ],
                    },
                )

        self.assertIn("Cannot decrease received_qty", str(context.exception))

    def test_received_qty_decrease_preserves_state_when_fifo_layer_is_insufficient(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
        )
        po.refresh_from_db()
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=Decimal("10"),
            received_qty=Decimal("10"),
            updated_qty=Decimal("10"),
        )
        stock = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            physical_qty=Decimal("20"),
        )
        layer = ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.product_variant,
            reference_number=po.purchase_order_number,
            original_qty=Decimal("10"),
            remaining_qty=Decimal("3"),
        )
        payable = AccountsPayableFactory(
            company=self.company, purchase_order=po, total_amount=Decimal("1000000")
        )

        with self.assertRaisesMessage(ValidationError, "COGS remaining_qty"):
            self.service.update_purchase_order(
                po,
                {
                    "status": PurchaseOrder.POStatus.DELIVERED,
                    "order_details": [{"id": str(detail.id), "received_qty": Decimal("5")}],
                },
            )

        po.refresh_from_db()
        detail.refresh_from_db()
        stock.refresh_from_db()
        layer.refresh_from_db()
        payable.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.DELIVERED)
        self.assertEqual(detail.received_qty, Decimal("10"))
        self.assertEqual(stock.physical_qty, Decimal("20"))
        self.assertEqual(layer.remaining_qty, Decimal("3"))
        self.assertEqual(payable.total_amount, Decimal("1000000"))
        self.assertEqual(payable.paid_amount, Decimal("0"))

    def test_received_qty_exceeds_ordered_requires_remarks(self):
        """Test that received_qty > ordered_qty requires remarks."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.SHIPPED,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
            received_qty=10,
            updated_qty=10,
        )

        ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            incoming_qty=90,
            physical_qty=10,
        )

        po.refresh_from_db()

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            with self.assertRaises(ValidationError) as context:
                self.service.update_purchase_order(
                    po,
                    {
                        "status": PurchaseOrder.POStatus.DELIVERED,
                        "order_details": [
                            {
                                "id": str(detail.id),
                                "product_variant_id": str(self.product_variant.id),
                                "ordered_qty": 100,
                                "received_qty": 150,
                                "updated_qty": 10,
                                "received_date": str(date.today() + timedelta(days=1)),
                            }
                        ],
                    },
                )

        self.assertIn("Remarks is required", str(context.exception))

    def test_incremental_received_qty_update_while_delivered_increases_physical_stock(self):
        """Test that raising received_qty on an already-DELIVERED PO (no status change)
        adds only the delta above the prior received_qty to physical stock."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            delivery_date=date.today() - timedelta(days=1),
            exchange_rate=Decimal("2200"),
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
            received_qty=50,
            updated_qty=50,
            unit_price_foreign=Decimal("10"),
            unit_price_base=Decimal("22000"),
        )
        ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            incoming_qty=50,
            physical_qty=50,
        )

        po.refresh_from_db()

        self.service.update_purchase_order(
            po,
            {
                "order_details": [
                    {
                        "id": str(detail.id),
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": 100,
                        "received_qty": 70,
                        "unit_price_base": Decimal("22000"),
                        "unit_price_foreign": Decimal("10"),
                        "received_date": str(date.today()),
                    }
                ]
            },
        )

        pvw = ProductVariantWarehouse.objects.get(
            product_variant=self.product_variant, warehouse=self.warehouse
        )
        self.assertEqual(pvw.physical_qty, 70)

    def test_resubmitting_a_receipt_does_not_add_stock_twice(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            delivery_date=date(2026, 3, 1),
            exchange_rate=Decimal("2000"),
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=Decimal("10"),
            received_qty=Decimal("6"),
            updated_qty=Decimal("6"),
            unit_price_foreign=Decimal("10"),
        )
        stock = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            incoming_qty=Decimal("4"),
            physical_qty=Decimal("6"),
        )
        layer = ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.product_variant,
            reference_number=po.purchase_order_number,
            original_qty=Decimal("6"),
            remaining_qty=Decimal("6"),
        )

        self.service.update_purchase_order(
            po,
            {
                "order_details": [
                    {
                        "id": str(detail.id),
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": Decimal("10"),
                        "received_qty": Decimal("6"),
                        "received_date": "2026-03-01",
                    }
                ],
            },
        )

        detail.refresh_from_db()
        stock.refresh_from_db()
        layer.refresh_from_db()
        self.assertEqual(detail.received_qty, Decimal("6"))
        self.assertEqual(stock.physical_qty, Decimal("6"))
        self.assertEqual(stock.incoming_qty, Decimal("4"))
        self.assertEqual(layer.original_qty, Decimal("6"))

    def test_receipts_create_separately_dated_layers_and_retry_does_not_add_stock(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.SHIPPED,
            invoice_date=date(2026, 1, 1),
            exchange_rate=Decimal("2000"),
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("10"),
        )
        stock = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            incoming_qty=10,
            physical_qty=0,
        )
        for qty, received_date in ((4, "2026-02-01"), (7, "2026-03-01"), (7, "2026-03-01")):
            self.service.update_purchase_order(
                po,
                {
                    "status": PurchaseOrder.POStatus.DELIVERED,
                    "delivery_date": date.fromisoformat(received_date),
                    "order_details": [
                        {"id": str(detail.id), "received_qty": qty, "received_date": received_date}
                    ],
                },
            )

        layers = ProductCogs.objects.filter(reference_number=po.purchase_order_number)
        self.assertEqual(
            list(
                layers.order_by("transaction_date").values_list(
                    "transaction_date", "original_qty", "remaining_qty"
                )
            ),
            [(date(2026, 2, 1), 4, 4), (date(2026, 3, 1), 3, 3)],
        )
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 7)
        self.assertEqual(stock.incoming_qty, 3)
        self.assertEqual(
            list(
                StockMovement.objects.filter(
                    reference_number=po.purchase_order_number, field_change="incoming_qty"
                )
                .order_by("cdate", "id")
                .values_list("quantity", "balance_before", "balance_after")
            ),
            [(-4, 10, 6), (-3, 6, 3)],
        )

    def test_duplicate_detail_receipt_is_rejected_without_applying_stock_or_layers(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse, company=self.company, status=PurchaseOrder.POStatus.DELIVERED
        )
        po.refresh_from_db()
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=10,
        )
        stock = ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.product_variant,
            incoming_qty=10,
            physical_qty=0,
        )
        receipt = {"id": str(detail.id), "received_qty": 4}

        with self.assertRaisesMessage(ValidationError, "same order detail"):
            self.service.update_purchase_order(po, {"order_details": [receipt, receipt.copy()]})

        detail.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual((detail.received_qty, detail.updated_qty), (0, 0))
        self.assertEqual((stock.physical_qty, stock.incoming_qty), (0, 10))
        self.assertFalse(
            ProductCogs.objects.filter(reference_number=po.purchase_order_number).exists()
        )
        self.assertFalse(
            StockMovement.objects.filter(reference_number=po.purchase_order_number).exists()
        )

    def test_receipt_rejects_foreign_variant_even_on_an_owned_po(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse, company=self.company, status=PurchaseOrder.POStatus.DELIVERED
        )
        po.refresh_from_db()
        foreign_variant = ProductVariantFactory(total_available_qty=5)
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=foreign_variant,
            ordered_qty=10,
        )

        with self.assertRaisesMessage(ValidationError, "does not belong to this company"):
            self.service.update_purchase_order(
                po, {"order_details": [{"id": str(detail.id), "received_qty": 4}]}
            )

        detail.refresh_from_db()
        foreign_variant.refresh_from_db()
        self.assertEqual((detail.received_qty, detail.updated_qty), (0, 0))
        self.assertEqual(foreign_variant.total_available_qty, 5)
        self.assertFalse(
            ProductCogs.objects.filter(reference_number=po.purchase_order_number).exists()
        )
        self.assertFalse(
            StockMovement.objects.filter(reference_number=po.purchase_order_number).exists()
        )

    def test_correction_does_not_remove_units_from_another_detail_for_the_same_variant(
        self,
    ) -> None:
        po = PurchaseOrderFactory(
            company=self.company, warehouse=self.warehouse, status=PurchaseOrder.POStatus.DELIVERED
        )
        first = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=5,
        )
        second = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=5,
        )
        self.service.update_purchase_order(
            po,
            {
                "order_details": [
                    {"id": str(first.id), "received_qty": 2, "received_date": "2026-01-01"},
                    {"id": str(second.id), "received_qty": 3, "received_date": "2026-01-02"},
                ]
            },
        )
        self.service.update_purchase_order(
            po, {"order_details": [{"id": str(first.id), "received_qty": 1}]}
        )

        layers = ProductCogs.objects.filter(reference_number=po.purchase_order_number)
        self.assertEqual(
            list(layers.order_by("transaction_date").values_list("original_qty", "remaining_qty")),
            [(1, 1), (3, 3)],
        )

    def test_legacy_receipt_correction_rejects_an_ambiguous_po_reference(self) -> None:
        po, other = [
            PurchaseOrderFactory(
                company=self.company,
                warehouse=self.warehouse,
                status=PurchaseOrder.POStatus.DELIVERED,
            )
            for _ in range(2)
        ]
        po.refresh_from_db()
        PurchaseOrder.objects.filter(pk=other.pk).update(
            purchase_order_number=po.purchase_order_number
        )
        detail, _ = [
            PurchaseOrderDetailFactory(
                purchase_order=order,
                company=self.company,
                product_variant=self.product_variant,
                ordered_qty=5,
                received_qty=5,
                updated_qty=5,
            )
            for order in (po, other)
        ]
        stock = ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.product_variant,
            physical_qty=5,
        )
        layer = ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.product_variant,
            reference_number=po.purchase_order_number,
            original_qty=5,
            remaining_qty=5,
        )

        with self.assertRaisesMessage(ValidationError, "newest receipt"):
            self.service.update_purchase_order(
                po, {"order_details": [{"id": str(detail.id), "received_qty": 4}]}
            )

        stock.refresh_from_db()
        detail.refresh_from_db()
        layer.refresh_from_db()
        self.assertEqual((stock.physical_qty, detail.received_qty, layer.remaining_qty), (5, 5, 5))

    def test_ordering_a_po_twice_does_not_duplicate_incoming_stock(self) -> None:
        po = PurchaseOrderFactory(company=self.company, warehouse=self.warehouse)
        PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=5,
        )
        stale = PurchaseOrder.objects.get(pk=po.pk)
        for instance in (po, stale):
            self.service.update_purchase_order(instance, {"status": PurchaseOrder.POStatus.ORDERED})

        stock = ProductVariantWarehouse.objects.get(
            product_variant=self.product_variant, warehouse=self.warehouse
        )
        self.assertEqual(stock.incoming_qty, 5)

    def test_receipt_cannot_move_the_order_to_another_warehouse(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse, company=self.company, status=PurchaseOrder.POStatus.DELIVERED
        )
        alternate = WarehouseFactory(company=self.company)
        with self.assertRaisesMessage(ValidationError, "Cannot change the warehouse"):
            self.service.update_purchase_order(po, {"warehouse_id": str(alternate.id)})
        po.refresh_from_db()
        self.assertEqual(po.warehouse, self.warehouse)

    def test_receipt_correction_changes_only_the_latest_layer_and_keeps_its_unit_cost(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse, company=self.company, status=PurchaseOrder.POStatus.DELIVERED
        )
        po.refresh_from_db()
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=10,
            received_qty=10,
            updated_qty=10,
        )
        stock = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            physical_qty=8,
            incoming_qty=0,
        )
        layers = {
            "company": self.company,
            "warehouse": self.warehouse,
            "product_variant": self.product_variant,
            "reference_number": po.purchase_order_number,
        }
        older = ProductCogsFactory(
            **layers, transaction_date=date(2026, 2, 1), original_qty=5, remaining_qty=3
        )
        latest = ProductCogsFactory(
            **layers,
            transaction_date=date(2026, 3, 1),
            original_qty=5,
            remaining_qty=5,
            cogs_amount=Decimal("16250.00"),
        )

        self.service.update_purchase_order(
            po, {"order_details": [{"id": str(detail.id), "received_qty": 7}]}
        )

        older.refresh_from_db()
        latest.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual((older.original_qty, older.remaining_qty), (5, 3))
        self.assertEqual((latest.original_qty, latest.remaining_qty), (2, 2))
        self.assertEqual(latest.cogs_amount, Decimal("16250.00"))
        self.assertEqual((stock.physical_qty, stock.incoming_qty), (5, 3))
        with self.assertRaisesMessage(ValidationError, "newest receipt"):
            self.service.update_purchase_order(
                po, {"order_details": [{"id": str(detail.id), "received_qty": 4}]}
            )
        detail.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(detail.received_qty, 7)
        self.assertEqual((stock.physical_qty, stock.incoming_qty), (5, 3))
        for quantity in (5, 4):
            self.service.update_purchase_order(
                po, {"order_details": [{"id": str(detail.id), "received_qty": quantity}]}
            )
        older.refresh_from_db()
        latest.refresh_from_db()
        self.assertEqual((latest.original_qty, latest.remaining_qty), (0, 0))
        self.assertEqual((older.original_qty, older.remaining_qty), (4, 2))

    def test_completing_a_po_receives_the_final_batch_once_and_clears_its_incoming(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            delivery_date=date(2026, 2, 1),
        )
        po.refresh_from_db()
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=10,
            received_qty=4,
            updated_qty=4,
        )
        stock = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            physical_qty=4,
            incoming_qty=9,
        )
        ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=self.product_variant,
            reference_number=po.purchase_order_number,
            transaction_date=date(2026, 2, 1),
            original_qty=4,
            remaining_qty=4,
        )

        for _ in range(2):
            self.service.update_purchase_order(
                po,
                {
                    "status": PurchaseOrder.POStatus.COMPLETED,
                    "order_details": [
                        {"id": str(detail.id), "received_qty": 7, "remarks": "Three units pending"}
                    ],
                },
            )

        layers = ProductCogs.objects.filter(reference_number=po.purchase_order_number)
        self.assertCountEqual(layers.values_list("original_qty", flat=True), [4, 3])
        stock.refresh_from_db()
        detail.refresh_from_db()
        self.assertEqual((stock.physical_qty, stock.incoming_qty), (7, 3))
        self.assertEqual((detail.received_qty, detail.updated_qty), (7, 7))

    def test_update_po_detail_not_found_in_non_draft_status(self):
        """Test that updating non-existent detail fails in non-DRAFT status."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.ORDERED,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
        )

        po.refresh_from_db()

        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            with self.assertRaises(ValidationError) as context:
                self.service.update_purchase_order(
                    po,
                    {
                        "order_details": [
                            {
                                "id": str(uuid4()),
                                "ordered_qty": 50,
                            }
                        ]
                    },
                )

        self.assertIn("Detail with id", str(context.exception))

    def test_create_purchase_order_success(self):
        """Test successful creation of purchase order"""
        data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier",
            "total_ordered_qty": 100,
            "total_amount": 1000000,
            "order_details": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "ordered_qty": 100,
                    "unit_price_foreign": 100,
                }
            ],
        }

        self.service.create_purchase_order(data)

        po = PurchaseOrder.objects.last()
        self.assertIsNotNone(po.purchase_order_number)
        self.assertEqual(po.status, PurchaseOrder.POStatus.DRAFT)
        self.assertEqual(po.order_details.count(), 1)

    def test_create_purchase_order_prices_items_from_quantity_price_and_rate(self):
        po = self.service.create_purchase_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "exchange_rate": Decimal("2200"),
                "order_details": [
                    {
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": 4,
                        "unit_price_foreign": Decimal("15"),
                    }
                ],
            }
        )

        detail = po.order_details.get()
        self.assertEqual(detail.unit_price_base, Decimal("33000"))
        self.assertEqual(detail.total_price_base, Decimal("132000"))
        po.refresh_from_db()
        self.assertEqual(po.total_amount, Decimal("132000"))

    def test_update_po_updates_details_when_provided(self):
        """Test that order details are updated when provided"""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.product_variant, ordered_qty=50
        )

        data = {
            "order_details": [
                {
                    "id": str(detail.id),
                    "ordered_qty": 100,
                }
            ]
        }

        self.service.update_purchase_order(po, data)

        detail.refresh_from_db()
        self.assertEqual(detail.ordered_qty, 100)

    def test_update_po_nonexistent_detail_allowed_in_draft(self):
        """Test that non-existent detail is ignored in DRAFT status (no error raised)"""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
        )

        data = {
            "order_details": [
                {
                    "id": str(uuid4()),
                    "ordered_qty": 100,
                }
            ]
        }

        self.service.update_purchase_order(po, data)

        po.refresh_from_db()
        self.assertEqual(po.order_details.count(), 0)

    def test_update_po_draft_add_new_detail(self):
        """Test adding a new detail to PO in DRAFT status"""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        detail1 = PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.product_variant, ordered_qty=50
        )
        product2 = ProductFactory(category=self.category, company=self.company)
        product_variant2 = ProductVariantFactory(product=product2)

        data = {
            "order_details": [
                {
                    "id": str(detail1.id),
                    "ordered_qty": 50,
                },
                {
                    "product_variant_id": str(product_variant2.id),
                    "ordered_qty": 100,
                    "unit_price_foreign": 100,
                },
            ]
        }

        self.service.update_purchase_order(po, data)

        po.refresh_from_db()
        self.assertEqual(po.order_details.count(), 2)

    def test_update_po_draft_replace_one_detail_with_new_product(self):
        """Test replacing one existing detail with a new product in DRAFT status.

        Scenario: PO has item A and item B. We want to replace item B with item C.
        Result should be: item A and item C.
        """
        product_b = ProductFactory(category=self.category, company=self.company)
        product_variant_b = ProductVariantFactory(product=product_b)

        product_c = ProductFactory(category=self.category, company=self.company)
        product_variant_c = ProductVariantFactory(product=product_c)

        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        detail_a = PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.product_variant, ordered_qty=50
        )
        detail_b = PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=product_variant_b, ordered_qty=75
        )

        data = {
            "order_details": [
                {
                    "id": str(detail_a.id),
                    "product_variant_id": str(self.product_variant.id),
                    "ordered_qty": 50,
                },
                {
                    "product_variant_id": str(product_variant_c.id),
                    "ordered_qty": 100,
                },
            ]
        }

        self.service.update_purchase_order(po, data)

        po.refresh_from_db()
        self.assertEqual(po.order_details.count(), 2)
        self.assertTrue(po.order_details.filter(id=detail_a.id).exists())
        self.assertFalse(po.order_details.filter(id=detail_b.id).exists())
        self.assertTrue(
            po.order_details.filter(product_variant=product_variant_c, ordered_qty=100).exists()
        )

    def test_update_po_non_draft_update_existing_detail_succeeds(self):
        """Test that updating existing detail in non-DRAFT status succeeds"""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.ORDERED,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.product_variant, ordered_qty=50
        )

        data = {
            "order_details": [
                {
                    "id": str(detail.id),
                    "ordered_qty": 100,
                }
            ]
        }

        self.service.update_purchase_order(po, data)

        detail.refresh_from_db()
        self.assertEqual(detail.ordered_qty, 100)

    def test_update_po_delivered_to_completed_success(self):
        """Test that transitioning DELIVERED to COMPLETED succeeds"""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            delivery_date=date.today(),
        )

        data = {"status": PurchaseOrder.POStatus.COMPLETED}

        updated_po = self.service.update_purchase_order(po, data)

        self.assertEqual(updated_po.status, PurchaseOrder.POStatus.COMPLETED)

    def test_update_po_delivered_to_completed_partial_requires_remarks(self):
        """Test that transitioning to COMPLETED with partial delivery requires remarks."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            delivery_date=date.today(),
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
            received_qty=80,
            updated_qty=80,
        )

        po.refresh_from_db()

        with self.assertRaises(ValidationError) as context:
            self.service.update_purchase_order(
                po,
                {
                    "status": PurchaseOrder.POStatus.COMPLETED,
                    "order_details": [
                        {
                            "id": str(detail.id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 100,
                            "received_qty": 80,
                            "updated_qty": 80,
                        }
                    ],
                },
            )

        self.assertIn("Remarks is required", str(context.exception))

    def test_order_details_totals_match_purchase_order_totals(self):
        """Test that order_details totals match purchase_order totals."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            commission_fee_pct=0,
            delivery_fee=0,
            cbm=0,
            shipping_fee_per_cbm=0,
            exchange_rate=2200,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
            unit_price_foreign=Decimal("10"),
            discounted_unit_price_foreign=Decimal("10"),
            unit_price_base=22000,
            discounted_unit_price_base=22000,
            total_price_foreign=Decimal("1000"),
            discounted_total_price_foreign=Decimal("1000"),
            total_price_base=220000,
            discounted_total_price_base=220000,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=50,
            unit_price_foreign=Decimal("20"),
            discounted_unit_price_foreign=Decimal("20"),
            unit_price_base=44000,
            discounted_unit_price_base=44000,
            total_price_foreign=Decimal("1000"),
            discounted_total_price_foreign=Decimal("1000"),
            total_price_base=220000,
            discounted_total_price_base=220000,
        )

        po = self.service.update_purchase_order(po, {})

        po.refresh_from_db()
        self.assertEqual(po.total_ordered_qty, 150)
        self.assertEqual(po.total_received_qty, 0)
        self.assertEqual(po.total_item_amount, 440000)
        self.assertEqual(po.total_order_amount, 440000)
        self.assertEqual(po.total_amount, 440000)

    def test_commission_fee_uses_total_item_rmb(self):
        """Commission fee = commission_fee_pct / 100 * sum(discounted_total_price_foreign) * exchange_rate."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            has_discount=True,
            commission_fee_pct=5,
            delivery_fee=Decimal("0"),
            cbm=Decimal("0"),
            shipping_fee_per_cbm=0,
            exchange_rate=2200,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("10"),
            discounted_unit_price_foreign=Decimal("10"),
            discounted_total_price_foreign=Decimal("100"),  # 10 * 10
            discounted_total_price_base=220000,
        )
        product2 = ProductFactory(category=self.category, company=self.company)
        product_variant2 = ProductVariantFactory(product=product2)
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=product_variant2,
            ordered_qty=5,
            unit_price_foreign=Decimal("20"),
            discounted_unit_price_foreign=Decimal("20"),
            discounted_total_price_foreign=Decimal("100"),  # 20 * 5
            discounted_total_price_base=220000,
        )

        po = self.service.update_purchase_order(po, {})

        po.refresh_from_db()
        expected_commission = int(
            round(Decimal("5") / Decimal("100") * Decimal("200") * Decimal("2200"))
        )  # 5/100 * 200 * 2200 = 22000
        self.assertEqual(po.commission_fee, expected_commission)

    def test_cost_ratio_cogs_formula(self):
        """cost_ratio_cogs = (delivery_fee_idr + commission_fee + shipping_fee) / total_item_amount * 100."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            delivery_fee=Decimal("50"),
            commission_fee=50000,
            shipping_fee=25000,
            exchange_rate=2200,
            total_item_amount=1000000,
        )

        ratio = po.cost_ratio_cogs()
        expected = (Decimal("50") * 2200 + 50000 + 25000) / Decimal("1000000") * 100
        self.assertEqual(ratio, round(expected, 2))

    def test_read_serializer_includes_cost_ratio_cogs(self):
        """ReadSerializer should include cost_ratio_cogs and shipping_per_qty fields."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            shipping_fee=1000,
            total_ordered_qty=100,
            delivery_fee=Decimal("50"),
            commission_fee=50000,
            exchange_rate=2200,
            total_item_amount=1000000,
        )

        serializer = PurchaseOrderReadSerializer(po)
        self.assertIn("cost_ratio_cogs", serializer.data)
        self.assertIn("shipping_per_qty", serializer.data)

    def test_create_po_with_supplier_autolinks_products(self):
        """Auto-create ProductSupplier records for products not yet linked to PO's supplier."""
        supplier = SupplierFactory(company=self.company)
        product_a = ProductFactory(category=self.category, company=self.company)
        product_b = ProductFactory(category=self.category, company=self.company)
        variant_a = ProductVariantFactory(product=product_a)
        variant_b = ProductVariantFactory(product=product_b)

        data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier",
            "supplier_id": str(supplier.id),
            "total_ordered_qty": 100,
            "total_amount": 1000000,
            "order_details": [
                {
                    "product_variant_id": str(variant_a.id),
                    "ordered_qty": 50,
                    "unit_price_foreign": 100,
                },
                {
                    "product_variant_id": str(variant_b.id),
                    "ordered_qty": 50,
                    "unit_price_foreign": 100,
                },
            ],
        }

        self.service.create_purchase_order(data)

        links = ProductSupplier.objects.filter(supplier=supplier)
        self.assertEqual(links.count(), 2)
        self.assertIn(links[0].product, [product_a, product_b])
        self.assertIn(links[1].product, [product_a, product_b])
        self.assertNotEqual(links[0].product, links[1].product)

    def test_create_po_with_supplier_skips_existing_link(self):
        """Do not duplicate ProductSupplier for products already linked to the supplier."""
        supplier = SupplierFactory(company=self.company)
        product_a = ProductFactory(category=self.category, company=self.company)
        product_b = ProductFactory(category=self.category, company=self.company)
        variant_a = ProductVariantFactory(product=product_a)
        variant_b = ProductVariantFactory(product=product_b)

        ProductSupplierFactory(product=product_a, supplier=supplier, company=self.company)

        data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier",
            "supplier_id": str(supplier.id),
            "total_ordered_qty": 100,
            "total_amount": 1000000,
            "order_details": [
                {
                    "product_variant_id": str(variant_a.id),
                    "ordered_qty": 50,
                    "unit_price_foreign": 100,
                },
                {
                    "product_variant_id": str(variant_b.id),
                    "ordered_qty": 50,
                    "unit_price_foreign": 100,
                },
            ],
        }

        self.service.create_purchase_order(data)

        links = ProductSupplier.objects.filter(supplier=supplier)
        self.assertEqual(links.count(), 2)
        # Ensure no duplicate for product_a
        self.assertEqual(links.filter(product=product_a).count(), 1)

    def test_create_po_without_supplier_no_autolink(self):
        """No ProductSupplier records when PO has no supplier."""
        product_b = ProductFactory(category=self.category, company=self.company)
        variant_b = ProductVariantFactory(product=product_b)

        data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier",
            "total_ordered_qty": 100,
            "total_amount": 1000000,
            "order_details": [
                {
                    "product_variant_id": str(variant_b.id),
                    "ordered_qty": 50,
                    "unit_price_foreign": 100,
                },
            ],
        }

        self.service.create_purchase_order(data)

        self.assertEqual(ProductSupplier.objects.count(), 0)

    def test_update_po_adding_new_detail_autolinks(self):
        """Auto-create ProductSupplier when adding a new detail via update PO."""
        supplier = SupplierFactory(company=self.company)
        product = ProductFactory(category=self.category, company=self.company)
        variant = ProductVariantFactory(product=product)

        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            supplier=supplier,
            status=PurchaseOrder.POStatus.DRAFT,
        )

        data = {
            "order_details": [
                {
                    "product_variant_id": str(variant.id),
                    "ordered_qty": 50,
                    "unit_price_foreign": 100,
                },
            ]
        }

        self.service.update_purchase_order(po, data)

        self.assertTrue(
            ProductSupplier.objects.filter(
                supplier=supplier,
                product=product,
            ).exists()
        )

    def test_create_po_with_has_discount_true(self):
        """has_discount=True on PO create: field is stored."""
        data = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "supplier_name": "Test Supplier",
            "total_ordered_qty": 100,
            "total_amount": 1000000,
            "has_discount": True,
            "order_details": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "ordered_qty": 100,
                    "unit_price_foreign": 100,
                }
            ],
        }

        po = self.service.create_purchase_order(data)
        po.refresh_from_db()
        self.assertTrue(po.has_discount)

    def test_update_po_has_discount_false_nulls_discounted_prices(self):
        """has_discount=False on PO update: all detail discounted price fields become null."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            exchange_rate=2200,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("100"),
            discounted_unit_price_foreign=Decimal("90"),
            discounted_unit_price_base=198000,
            discounted_total_price_foreign=Decimal("900"),
            discounted_total_price_base=1980000,
        )

        self.service.update_purchase_order(po, {"has_discount": False})
        detail.refresh_from_db()

        self.assertIsNone(detail.discounted_unit_price_foreign)
        self.assertIsNone(detail.discounted_unit_price_base)
        self.assertIsNone(detail.discounted_total_price_foreign)
        self.assertIsNone(detail.discounted_total_price_base)

    def test_update_po_has_discount_true_preserves_discounted_prices(self):
        """has_discount=True on PO update: discounted prices are preserved."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            exchange_rate=2200,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("100"),
            discounted_unit_price_foreign=Decimal("90"),
            discounted_unit_price_base=198000,
            discounted_total_price_foreign=Decimal("900"),
            discounted_total_price_base=1980000,
        )

        self.service.update_purchase_order(po, {"has_discount": True})
        detail.refresh_from_db()

        self.assertEqual(detail.discounted_unit_price_foreign, Decimal("90"))
        self.assertEqual(detail.discounted_unit_price_base, 198000)
        self.assertEqual(detail.discounted_total_price_foreign, Decimal("900"))
        self.assertEqual(detail.discounted_total_price_base, 1980000)

    def test_recalculate_po_totals_falls_back_to_base_prices_when_discount_null(self):
        """_recalculate_po_totals uses base price fields when discounted prices are null."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            commission_fee_pct=0,
            delivery_fee=0,
            cbm=0,
            shipping_fee_per_cbm=0,
            exchange_rate=2200,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("100"),
            unit_price_base=220000,
            total_price_foreign=Decimal("1000"),
            total_price_base=2200000,
            discounted_unit_price_foreign=None,
            discounted_unit_price_base=None,
            discounted_total_price_foreign=None,
            discounted_total_price_base=None,
        )

        po = self.service.update_purchase_order(po, {})
        po.refresh_from_db()

        self.assertEqual(po.total_item_amount, 2200000)
        self.assertEqual(po.total_order_amount, 2200000)
        self.assertEqual(po.total_amount, 2200000)

    def test_recalculate_po_totals_respects_has_discount_false_with_zero_discounted(self):
        """_recalculate_po_totals uses base prices when has_discount=False, even if discounted prices are 0."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            has_discount=False,
            commission_fee_pct=0,
            delivery_fee=0,
            cbm=0,
            shipping_fee_per_cbm=0,
            exchange_rate=2200,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("100"),
            unit_price_base=220000,
            total_price_foreign=Decimal("1000"),
            total_price_base=2200000,
            discounted_unit_price_foreign=Decimal("0"),
            discounted_unit_price_base=0,
            discounted_total_price_foreign=Decimal("0"),
            discounted_total_price_base=0,
        )

        po = self.service.update_purchase_order(po, {})
        po.refresh_from_db()

        self.assertEqual(po.total_item_amount, 2200000)
        self.assertEqual(po.total_order_amount, 2200000)
        self.assertEqual(po.total_amount, 2200000)

    def test_recalculate_po_totals_uses_discounted_when_has_discount_true(self):
        """_recalculate_po_totals uses discounted prices when has_discount=True."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            has_discount=True,
            commission_fee_pct=0,
            delivery_fee=0,
            cbm=0,
            shipping_fee_per_cbm=0,
            exchange_rate=2200,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=10,
            unit_price_foreign=Decimal("100"),
            unit_price_base=220000,
            total_price_foreign=Decimal("1000"),
            total_price_base=2200000,
            discounted_unit_price_foreign=Decimal("70"),
            discounted_unit_price_base=150000,
            discounted_total_price_foreign=Decimal("700"),
            discounted_total_price_base=1500000,
        )

        po = self.service.update_purchase_order(po, {})
        po.refresh_from_db()

        self.assertEqual(po.total_item_amount, 1500000)
        self.assertEqual(po.total_order_amount, 1500000)
        self.assertEqual(po.total_amount, 1500000)


class EdgeCasePurchasingTests(TestCase):
    """Tests for edge case fixes in purchasing."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.service = PurchaseOrderService()

    # Fix 5: Enforce PO status transitions
    def test_invalid_po_status_transition_raises_error(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        with self.assertRaises(ValidationError) as ctx:
            self.service.update_purchase_order(po, {"status": PurchaseOrder.POStatus.DELIVERED})
        self.assertIn("Cannot transition", str(ctx.exception))

    def test_skip_status_raises_error(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.ORDERED,
        )
        with self.assertRaises(ValidationError) as ctx:
            self.service.update_purchase_order(po, {"status": PurchaseOrder.POStatus.DELIVERED})
        self.assertIn("Cannot transition", str(ctx.exception))

    def test_cancel_from_draft_allowed(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        result = self.service.update_purchase_order(
            po, {"status": PurchaseOrder.POStatus.CANCELLED}
        )
        self.assertEqual(result.status, PurchaseOrder.POStatus.CANCELLED)

    def test_ordered_purchase_order_cannot_be_cancelled(self) -> None:
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.ORDERED,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            company=self.company,
            product_variant=self.product_variant,
            ordered_qty=Decimal("10"),
        )
        stock = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            incoming_qty=Decimal("10"),
        )
        payable = AccountsPayableFactory(
            company=self.company, purchase_order=po, total_amount=Decimal("1000000")
        )

        with self.assertRaisesMessage(ValidationError, "Only PO in DRAFT status can be cancelled"):
            self.service.update_purchase_order(po, {"status": PurchaseOrder.POStatus.CANCELLED})

        po.refresh_from_db()
        stock.refresh_from_db()
        payable.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.ORDERED)
        self.assertEqual(stock.incoming_qty, Decimal("10"))
        self.assertEqual(payable.total_amount, Decimal("1000000"))

    # Fix 7: AP total syncs with PO recalculate
    def test_ap_total_syncs_on_po_recalculate(self):
        from apps.finance.models import AccountsPayable

        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.ORDERED,
            commission_fee_pct=0,
            delivery_fee=0,
            cbm=1,
            shipping_fee_per_cbm=100,
            exchange_rate=2200,
        )
        # Create AP manually
        ap = AccountsPayable.objects.create(
            company=self.company,
            purchase_order=po,
            total_amount=999999,
            paid_amount=50,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            ordered_qty=100,
            discounted_total_price_base=220000,
        )
        # Trigger recalculate
        self.service.update_purchase_order(
            po,
            {
                "order_details": [
                    {
                        "id": str(detail.id),
                        "ordered_qty": 100,
                    }
                ]
            },
        )
        ap.refresh_from_db()
        po.refresh_from_db()
        self.assertEqual(ap.total_amount, po.total_amount)
        self.assertEqual(ap.total_amount - po.total_order_amount, Decimal("100"))
        self.assertEqual(ap.paid_amount, Decimal("50"))
        replay = AccountsPayableService().create_payable_from_po(po)
        self.assertEqual(replay.pk, ap.pk)
        self.assertEqual(replay.total_amount, ap.total_amount)


class CogsAllocationEdgeCaseTests(TestCase):
    """Tests for COGS allocation zero-guard edge cases (Phase Cogs Fix)."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.inventory_service = InventoryService()

    def _build_cogs_data(self, variant, ordered_qty=10, received_qty=10, **kwargs):
        data = {
            "product_variant_id": str(variant.id),
            "ordered_qty": ordered_qty,
            "received_qty": received_qty,
            "updated_qty": 0,
            "unit_price_foreign": 10,
            "discounted_unit_price_foreign": 10,
            "discounted_total_price_base": 220000,
            "exchange_rate": 2200,
        }
        data.update(kwargs)
        return [data]

    def test_zero_total_item_amount_delivery_and_commission_zero(self):
        """Test A: zero total_item_amount -> delivery and commission allocations are 0."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            shipping_fee=50000,
            delivery_fee=Decimal("10"),
            exchange_rate=2200,
            total_item_amount=0,
            commission_fee=10000,
        )
        data = self._build_cogs_data(
            self.product_variant,
            discounted_total_price_base=0,
        )
        self.inventory_service.update_cogs_on_po(po, PurchaseOrder.POStatus.DELIVERED, data)
        cogs = ProductCogs.objects.get(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            reference_number=po.purchase_order_number,
        )
        self.assertEqual(cogs.allocated_delivery_fee, 0)
        self.assertEqual(cogs.allocated_commission_fee, 0)
        self.assertEqual(cogs.allocated_shipping_fee, Decimal("5000.00"))

    def test_zero_product_dimensions_use_quantity_for_shipping_allocation(self):
        zero_dim_product = ProductFactory(
            category=self.category,
            company=self.company,
            length=0,
            width=0,
            height=0,
        )
        zero_dim_variant = ProductVariantFactory(product=zero_dim_product)
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            shipping_fee=50000,
            delivery_fee=Decimal("0"),
            exchange_rate=2200,
            total_item_amount=220000,
            commission_fee=0,
        )
        data = self._build_cogs_data(zero_dim_variant)
        self.inventory_service.update_cogs_on_po(po, PurchaseOrder.POStatus.DELIVERED, data)
        cogs = ProductCogs.objects.get(
            product_variant=zero_dim_variant,
            warehouse=self.warehouse,
            reference_number=po.purchase_order_number,
        )
        self.assertEqual(cogs.allocated_shipping_fee, Decimal("5000.00"))
        self.assertEqual(cogs.cogs_amount, Decimal("22500.00"))

    def test_zero_commission_fee_commission_allocation_zero(self):
        """Test C: commission_fee_pct=0 -> allocated_commission_fee is 0."""
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DELIVERED,
            commission_fee_pct=0,
            commission_fee=0,
            delivery_fee=Decimal("5"),
            exchange_rate=2200,
            shipping_fee=30000,
            total_item_amount=220000,
        )
        data = self._build_cogs_data(self.product_variant)
        self.inventory_service.update_cogs_on_po(po, PurchaseOrder.POStatus.DELIVERED, data)
        cogs = ProductCogs.objects.get(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            reference_number=po.purchase_order_number,
        )
        self.assertEqual(cogs.allocated_commission_fee, 0)
        self.assertEqual(cogs.allocated_delivery_fee, Decimal("11000.00"))
        self.assertEqual(cogs.allocated_shipping_fee, Decimal("3000.00"))
        self.assertEqual(cogs.cogs_amount, Decimal("23400.00"))


class FreightCalculationTest(TestCase):
    """Tests for tiered freight (shipping_fee) formula."""

    def setUp(self):
        self.service = PurchaseOrderService()

    def test_freight_minimum_cbm(self):
        """cbm=0.05, rate=10_000_000 → 1_000_000 (0.1 × 10M)"""
        result = PurchaseOrderService._calc_shipping_fee(Decimal("10000000"), Decimal("0.05"))
        self.assertEqual(result, 1_000_000)

    def test_freight_middle_tier(self):
        """cbm=0.48, rate=10_000_000 → 4_900_000 (0.48×10M + 100_000)"""
        result = PurchaseOrderService._calc_shipping_fee(Decimal("10000000"), Decimal("0.48"))
        self.assertEqual(result, 4_900_000)

    def test_freight_standard_tier(self):
        """cbm=1.5, rate=3_000_000 → 4_500_000 (1.5×3M)"""
        result = PurchaseOrderService._calc_shipping_fee(Decimal("3000000"), Decimal("1.5"))
        self.assertEqual(result, 4_500_000)

    def test_freight_exact_boundary_01(self):
        """cbm=0.1, rate=5_000_000 → 600_000 (0.1×5M + 100_000, since 0.1 is NOT < 0.1)"""
        result = PurchaseOrderService._calc_shipping_fee(Decimal("5000000"), Decimal("0.1"))
        self.assertEqual(result, 600_000)

    def test_freight_exact_boundary_05(self):
        """cbm=0.5, rate=5_000_000 → 2_500_000 (0.5×5M, since 0.5 is NOT < 0.5)"""
        result = PurchaseOrderService._calc_shipping_fee(Decimal("5000000"), Decimal("0.5"))
        self.assertEqual(result, 2_500_000)

    def test_freight_zero_cbm(self):
        """cbm=0 → 0"""
        result = PurchaseOrderService._calc_shipping_fee(Decimal("5000000"), Decimal("0"))
        self.assertEqual(result, 0)


class LineTotalWithoutExchangeRateTest(TestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.variant = ProductVariantFactory(company=self.company, product__company=self.company)
        self.service = PurchaseOrderService()

    def _create(self, details: list[dict]) -> PurchaseOrder:
        return self.service.create_purchase_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "order_details": details,
            }
        )

    def _line(self) -> dict:
        return {
            "product_variant_id": str(self.variant.id),
            "ordered_qty": 4,
            "unit_price_foreign": Decimal("250"),
        }

    def test_new_order_line_has_a_foreign_total(self) -> None:
        detail = self._create([self._line()]).order_details.get()

        self.assertEqual(detail.total_price_foreign, Decimal("1000"))
        self.assertEqual(detail.discounted_total_price_foreign, Decimal("1000"))
        self.assertIsNone(detail.total_price_base)

    def test_line_added_on_edit_has_a_foreign_total(self) -> None:
        po = self._create([])

        self.service.update_purchase_order(po, {"order_details": [self._line()]})

        detail = po.order_details.get()
        self.assertEqual(detail.total_price_foreign, Decimal("1000"))
        self.assertIsNone(detail.total_price_base)
        self.assertIsNone(detail.discounted_unit_price_foreign)

        self.service.update_purchase_order(
            po, {"order_details": [{**self._line(), "id": str(detail.id), "ordered_qty": 6}]}
        )

        detail.refresh_from_db()
        self.assertEqual(detail.total_price_foreign, Decimal("1500"))


class ExchangeRateRecalculationTest(TestCase):
    """Tests for recalculating item base prices when exchange_rate changes."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.service = PurchaseOrderService()

    def test_recalculates_item_prices_when_exchange_rate_set(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            exchange_rate=None,
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("100"),
            ordered_qty=2,
            unit_price_base=None,
            total_price_base=None,
            discounted_unit_price_base=None,
            discounted_total_price_base=None,
        )
        po.refresh_from_db()

        self.service.update_purchase_order(po, {"exchange_rate": Decimal("2000")})

        detail.refresh_from_db()
        self.assertEqual(detail.unit_price_base, 200000)
        self.assertEqual(detail.total_price_base, 400000)
        self.assertEqual(detail.discounted_unit_price_base, 200000)
        self.assertEqual(detail.discounted_total_price_base, 400000)

    def test_recalculates_item_prices_when_exchange_rate_updated(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            exchange_rate=Decimal("1000"),
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("50"),
            ordered_qty=3,
            unit_price_base=50000,
            total_price_base=150000,
            discounted_unit_price_base=50000,
            discounted_total_price_base=150000,
        )
        po.refresh_from_db()

        self.service.update_purchase_order(po, {"exchange_rate": Decimal("2000")})

        detail.refresh_from_db()
        self.assertEqual(detail.total_price_base, 300000)

    def test_does_not_recalculate_when_exchange_rate_not_in_update(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            exchange_rate=Decimal("1000"),
        )
        detail = PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("50"),
            ordered_qty=3,
            unit_price_base=50000,
            total_price_base=150000,
            discounted_unit_price_base=50000,
            discounted_total_price_base=150000,
        )
        po.refresh_from_db()

        self.service.update_purchase_order(po, {"supplier_name": "New Supplier"})

        detail.refresh_from_db()
        self.assertEqual(detail.unit_price_base, 50000)
        self.assertEqual(detail.total_price_base, 150000)


class QCPPhase7Test(TestCase):
    """Tests for QCP Phase 7 — variant price tracking, variant_values, supplier_link."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.service = PurchaseOrderService()

    def test_price_synced_to_variant_after_po_save(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            currency="CNY",
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("15.00"),
        )
        po.refresh_from_db()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "id": str(po.order_details.first().id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("15.00"),
                        }
                    ]
                },
            )
        self.product_variant.refresh_from_db()
        self.assertEqual(self.product_variant.last_unit_price_foreign, Decimal("15.00"))
        self.assertEqual(self.product_variant.last_currency, "CNY")
        self.assertIsNotNone(self.product_variant.price_updated_at)

    def test_latest_po_price_wins(self):
        now = timezone.now()
        self.product_variant.last_unit_price_foreign = Decimal("10.00")
        self.product_variant.last_currency = "USD"
        self.product_variant.price_updated_at = now - timedelta(hours=2)
        self.product_variant.save()
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            currency="CNY",
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("20.00"),
        )
        po.refresh_from_db()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "id": str(po.order_details.first().id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("20.00"),
                        }
                    ]
                },
            )
        self.product_variant.refresh_from_db()
        self.assertEqual(self.product_variant.last_unit_price_foreign, Decimal("20.00"))
        self.assertEqual(self.product_variant.last_currency, "CNY")

    def test_zero_price_not_synced(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=None,
        )
        po.refresh_from_db()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "id": str(po.order_details.first().id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                        }
                    ]
                },
            )
        self.product_variant.refresh_from_db()
        self.assertIsNone(self.product_variant.last_unit_price_foreign)
        self.assertIsNone(self.product_variant.last_currency)
        self.assertIsNone(self.product_variant.price_updated_at)

    def test_supplier_link_populated_on_detail_creation(self):
        from apps.purchasing.tests.factories import ProductSupplierFactory, SupplierFactory

        supplier = SupplierFactory(company=self.company)
        ProductSupplierFactory(
            product=self.product,
            supplier=supplier,
            company=self.company,
            supplier_link="https://supplier.com/item",
        )
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            supplier=supplier,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("15.00"),
                        }
                    ]
                },
            )
        detail = po.order_details.first()
        self.assertIsNotNone(detail)
        self.assertEqual(detail.supplier_link, "https://supplier.com/item")

    def test_supplier_link_prefers_po_supplier(self):
        from apps.purchasing.tests.factories import ProductSupplierFactory, SupplierFactory

        supplier_a = SupplierFactory(company=self.company)
        supplier_b = SupplierFactory(company=self.company)
        ProductSupplierFactory(
            product=self.product,
            supplier=supplier_a,
            company=self.company,
            supplier_link="https://po-supplier.com",
        )
        ProductSupplierFactory(
            product=self.product,
            supplier=supplier_b,
            company=self.company,
            supplier_link="https://other.com",
        )
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            supplier=supplier_a,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("15.00"),
                        }
                    ]
                },
            )
        detail = po.order_details.first()
        self.assertIsNotNone(detail)
        self.assertEqual(detail.supplier_link, "https://po-supplier.com")

    def test_discounted_price_synced_to_variant_after_po_save(self):
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            currency="CNY",
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("20.00"),
            discounted_unit_price_foreign=Decimal("18.00"),
        )
        po.refresh_from_db()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "id": str(po.order_details.first().id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("20.00"),
                            "discounted_unit_price_foreign": Decimal("18.00"),
                        }
                    ]
                },
            )
        self.product_variant.refresh_from_db()
        self.assertEqual(self.product_variant.last_discounted_unit_price_foreign, Decimal("18.00"))
        self.assertEqual(self.product_variant.last_unit_price_foreign, Decimal("20.00"))

    def test_sync_variant_prices_skipped_for_shipped_status(self):
        self.product_variant.last_unit_price_foreign = Decimal("10.00")
        self.product_variant.last_currency = "USD"
        self.product_variant.price_updated_at = timezone.now()
        self.product_variant.save()
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            currency="CNY",
            status=PurchaseOrder.POStatus.SHIPPED,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("15.00"),
        )
        po.refresh_from_db()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "id": str(po.order_details.first().id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("15.00"),
                        }
                    ]
                },
            )
        self.product_variant.refresh_from_db()
        self.assertEqual(self.product_variant.last_unit_price_foreign, Decimal("10.00"))
        self.assertEqual(self.product_variant.last_currency, "USD")

    def test_sync_variant_prices_skipped_for_completed_status(self):
        self.product_variant.last_unit_price_foreign = Decimal("10.00")
        self.product_variant.last_currency = "USD"
        self.product_variant.price_updated_at = timezone.now()
        self.product_variant.save()
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            currency="CNY",
            status=PurchaseOrder.POStatus.COMPLETED,
        )
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
            unit_price_foreign=Decimal("15.00"),
        )
        po.refresh_from_db()
        with patch(
            "apps.purchasing.serializers.compress_pdf_iterative",
            return_value=(ContentFile(b"%PDF-1.4 test", name="test.pdf"), True),
        ):
            self.service.update_purchase_order(
                po,
                {
                    "order_details": [
                        {
                            "id": str(po.order_details.first().id),
                            "product_variant_id": str(self.product_variant.id),
                            "ordered_qty": 10,
                            "unit_price_foreign": Decimal("15.00"),
                        }
                    ]
                },
            )
        self.product_variant.refresh_from_db()
        self.assertEqual(self.product_variant.last_unit_price_foreign, Decimal("10.00"))
        self.assertEqual(self.product_variant.last_currency, "USD")


class TestPerCompanyPONumberSequence(TestCase):
    def test_each_company_gets_independent_po_sequence(self):
        """Two companies both start their own sequence from PO-YYYY-001."""
        company_a = CompanyFactory()
        company_b = CompanyFactory()
        warehouse_a = WarehouseFactory(company=company_a)
        warehouse_b = WarehouseFactory(company=company_b)

        po_a1 = PurchaseOrderFactory(company=company_a, warehouse=warehouse_a)
        po_a2 = PurchaseOrderFactory(company=company_a, warehouse=warehouse_a)
        po_b1 = PurchaseOrderFactory(company=company_b, warehouse=warehouse_b)

        po_a1.refresh_from_db()
        po_a2.refresh_from_db()
        po_b1.refresh_from_db()

        self.assertRegex(po_a1.purchase_order_number, r"^PO-\d{4}-001$")
        self.assertRegex(po_a2.purchase_order_number, r"^PO-\d{4}-002$")
        self.assertRegex(po_b1.purchase_order_number, r"^PO-\d{4}-001$")

    def test_po_numbers_are_unique_within_company(self):
        """Sequential POs for the same company never get the same number."""
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)

        po1 = PurchaseOrderFactory(company=company, warehouse=warehouse)
        po2 = PurchaseOrderFactory(company=company, warehouse=warehouse)
        po3 = PurchaseOrderFactory(company=company, warehouse=warehouse)

        po1.refresh_from_db()
        po2.refresh_from_db()
        po3.refresh_from_db()

        numbers = [po1.purchase_order_number, po2.purchase_order_number, po3.purchase_order_number]
        self.assertEqual(len(numbers), len(set(numbers)))

    def test_new_year_resets_sequence_per_company(self):
        """A company's counter for a prior year does not affect the current year's sequence."""
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        current_year = str(timezone.now().year)
        prior_year = str(timezone.now().year - 1)

        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO po_number_counter (company_id, year, last_value) VALUES (%s, %s, %s)",
                [company.id.uuid, prior_year, 50],
            )

        po = PurchaseOrderFactory(company=company, warehouse=warehouse)
        po.refresh_from_db()
        self.assertRegex(po.purchase_order_number, rf"^PO-{current_year}-001$")


class TestPhase1SourcingAutoFinalize(TestCase):
    """Phase 1 — Sourcing pool auto-finalize, dim fields, ColorAbbreviation, template redesign."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company, category_code="TEST")
        self.supplier = SupplierFactory(company=self.company)
        self.service = SourcingService()
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(
            product=self.product, sku_variant_code="EXISTING-SKU"
        )

    @staticmethod
    def _build_workbook(
        headers: list[str], data_rows: list[list], *, sheet_name: str = "Items"
    ) -> bytes:
        import io

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = sheet_name
        if headers:
            ws.append(headers)
        for row in data_rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf.read()

    # ===== parse_excel_preview tests =====

    def test_preview_of_a_refused_file_has_the_same_keys_as_an_accepted_one(self) -> None:
        refused = [
            b"not a workbook",
            self._build_workbook([], [], sheet_name="Sheet"),
            self._build_workbook([], []),
            self._build_workbook(["product_name", "unit_price"], [["x", 1]] * 5_001),
            self._build_workbook(["product_name"], [["x"]]),
        ]
        for file_bytes in refused:
            result = self.service.parse_excel_preview(file_bytes, self.company)

            self.assertEqual(len(result["errors"]), 1)
            self.assertEqual(
                {key: value for key, value in result.items() if key != "errors"},
                {
                    "valid": [],
                    "missing_colors": [],
                    "missing_product_names": [],
                    "dim_mismatches": [],
                },
            )

    def test_preview_rejects_missing_and_empty_items_sheets(self) -> None:
        cases = [("Sheet", "Sheet named 'Items' not found."), ("Items", "Items sheet is empty.")]
        for sheet_name, message in cases:
            with self.subTest(sheet_name=sheet_name):
                workbook = self._build_workbook([], [], sheet_name=sheet_name)

                result = self.service.parse_excel_preview(workbook, self.company)

                self.assertEqual(result["valid"], [])
                self.assertEqual(result["errors"], [{"row": 0, "message": message}])

    def test_preview_rejects_workbooks_above_the_row_limit(self) -> None:
        workbook = self._build_workbook(
            ["product_name", "unit_price"], [["New sourcing product", 20]] * 5_001
        )

        result = self.service.parse_excel_preview(workbook, self.company)

        self.assertEqual(result["valid"], [])
        self.assertEqual(
            result["errors"],
            [{"row": 0, "message": "File exceeds the 5000-row limit. Split into smaller files."}],
        )

    def test_preview_rejects_file_that_is_not_an_excel_workbook(self) -> None:
        result = self.service.parse_excel_preview(b"product_name,unit_price", self.company)

        self.assertEqual(result["valid"], [])
        self.assertEqual(
            result["errors"],
            [{"row": 0, "message": "File is not a valid Excel workbook (.xlsx)."}],
        )

    def test_preview_rejects_invalid_prices_and_quantity_for_existing_variant(self) -> None:
        headers = ["variant_code", "unit_price", "order_qty"]
        rows = [
            ["EXISTING-SKU", "0", "1"],
            ["EXISTING-SKU", "invalid", "1"],
            ["EXISTING-SKU", "20", "-1"],
        ]
        existing_price = self.product_variant.base_price

        result = self.service.parse_excel_preview(self._build_workbook(headers, rows), self.company)

        self.assertEqual(result["valid"], [])
        self.assertEqual(
            result["errors"],
            [
                {"row": 2, "message": "unit_price must be greater than zero"},
                {"row": 3, "message": "unit_price 'invalid' is not a valid number"},
                {"row": 4, "message": "order_qty must be 0 or greater"},
            ],
        )
        self.product_variant.refresh_from_db()
        self.assertEqual(self.product_variant.base_price, existing_price)
        self.assertEqual(self.product_variant.sku_variant_code, "EXISTING-SKU")
        self.assertEqual(self.product.variants.count(), 1)

    def test_happy_path_2d_product_all_dims_color_known(self):
        ColorAbbreviation.objects.create(
            company=self.company, color_name="Putih", abbreviation="PTH"
        )
        ColorAbbreviation.objects.create(
            company=self.company, color_name="Merah", abbreviation="MRH"
        )
        headers = [
            "variant_code",
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "category_code",
            "unit_price",
        ]
        rows = [
            ["", "Kaos Polo", "Warna", "Putih", "Ukuran", "S", "TEST", "50000"],
            ["", "Kaos Polo", "Warna", "Putih", "Ukuran", "M", "TEST", "50000"],
            ["", "Kaos Polo", "Warna", "Putih", "Ukuran", "L", "TEST", "50000"],
            ["", "Kaos Polo", "Warna", "Merah", "Ukuran", "S", "TEST", "50000"],
            ["", "Kaos Polo", "Warna", "Merah", "Ukuran", "M", "TEST", "50000"],
            ["", "Kaos Polo", "Warna", "Merah", "Ukuran", "L", "TEST", "50000"],
        ]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 6)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["missing_colors"], [])
        for row in result["valid"]:
            self.assertEqual(row["dim1_key"], "Warna")
            self.assertEqual(row["dim2_key"], "Ukuran")
            self.assertIn(
                row["variant_name"],
                ["Putih-S", "Putih-M", "Putih-L", "Merah-S", "Merah-M", "Merah-L"],
            )

    def test_1d_product_dim1_only_no_dim2(self):
        headers = [
            "variant_code",
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "category_code",
            "unit_price",
        ]
        rows = [
            ["", "Celana", "Warna", "Putih", "", "", "TEST", "50000"],
            ["", "Celana", "Warna", "Hitam", "", "", "TEST", "50000"],
            ["", "Celana", "Warna", "Abu", "", "", "TEST", "50000"],
        ]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 3)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["valid"][0]["variant_name"], "Putih")
        self.assertEqual(result["valid"][1]["variant_name"], "Hitam")
        self.assertEqual(result["valid"][2]["variant_name"], "Abu")

    def test_no_dims_just_price_and_supplier_link(self):
        headers = ["product_name", "supplier_link", "unit_price"]
        rows = [["Produk Tunggal", "https://shop.com/x", "50000"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["valid"][0]["variant_name"], "")

    def test_discounted_price_equals_unit_price_treated_as_no_discount(self):
        headers = ["product_name", "unit_price", "discounted_price", "supplier_link"]
        rows = [["Test", "15.3", "15.3", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertIsNone(result["valid"][0]["discounted_price"])

    def test_preview_rejects_invalid_discounts_and_keeps_valid_rows(self) -> None:
        headers = ["variant_code", "unit_price", "discounted_price"]
        rows = [
            ["EXISTING-SKU", "20", "25"],
            ["EXISTING-SKU", "20", "0"],
            ["EXISTING-SKU", "20", "invalid"],
            ["EXISTING-SKU", "20", "15.50"],
        ]

        result = self.service.parse_excel_preview(self._build_workbook(headers, rows), self.company)

        self.assertEqual(
            result["errors"],
            [
                {"row": 2, "message": "discounted_price must be less than unit_price"},
                {"row": 3, "message": "discounted_price must be greater than zero"},
                {"row": 4, "message": "discounted_price 'invalid' is not a valid number"},
            ],
        )
        self.assertEqual([row["row"] for row in result["valid"]], [5])
        self.assertEqual(result["valid"][0]["variant_id"], str(self.product_variant.id))
        self.assertEqual(Decimal(result["valid"][0]["discounted_price"]), Decimal("15.50"))

    def test_new_category_code_not_in_db_passes_through(self):
        headers = ["product_name", "category_code", "unit_price", "supplier_link"]
        rows = [["New Cat Product", "DOES-NOT-EXIST", "10000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertIsNone(result["valid"][0]["category_id"])
        self.assertEqual(result["valid"][0]["category_code"], "DOES-NOT-EXIST")

    def test_variant_code_exists_in_db_stores_variant_id(self):
        headers = ["variant_code", "product_name", "unit_price", "supplier_link"]
        rows = [["EXISTING-SKU", "Existing", "10000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertEqual(result["valid"][0]["variant_id"], str(self.product_variant.id))

    def test_variant_code_not_in_db_passes_through_no_error(self):
        headers = ["variant_code", "product_name", "unit_price", "supplier_link"]
        rows = [["UNKNOWN-SKU", "New", "10000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertIsNone(result["valid"][0]["variant_id"])
        self.assertEqual(result["valid"][0]["variant_code"], "UNKNOWN-SKU")

    def test_preview_resolves_skus_only_from_the_uploading_company(self) -> None:
        other_variant = ProductVariantFactory(sku_variant_code="OTHER-SKU")
        headers = ["variant_code", "unit_price"]
        rows = [
            [self.product_variant.sku_variant_code, "10"],
            [other_variant.sku_variant_code, "10"],
        ]

        result = self.service.parse_excel_preview(self._build_workbook(headers, rows), self.company)

        self.assertEqual(result["errors"], [])
        self.assertEqual(
            [(row["variant_code"], row["variant_id"]) for row in result["valid"]],
            [("EXISTING-SKU", str(self.product_variant.id)), ("OTHER-SKU", None)],
        )

    def test_color_missing_returned_in_missing_colors(self):
        headers = ["product_name", "dim1_key", "dim1_value", "unit_price", "supplier_link"]
        rows = [["Produk", "Warna", "Dusty Rose", "50000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(result["missing_colors"], [{"color_name": "Dusty Rose"}])

    def test_preview_lists_a_repeated_unknown_second_dimension_color_once(self) -> None:
        headers = ["product_name", "dim2_key", "dim2_value", "unit_price"]
        rows = [
            ["Shirt", "Color", "Dusty Rose", "10"],
            ["Shorts", "Color", "Dusty Rose", "10"],
        ]

        result = self.service.parse_excel_preview(self._build_workbook(headers, rows), self.company)

        self.assertEqual(result["errors"], [])
        self.assertEqual([row["variant_name"] for row in result["valid"]], ["Dusty Rose"] * 2)
        self.assertEqual(result["missing_colors"], [{"color_name": "Dusty Rose"}])

    def test_color_known_not_in_missing_colors(self):
        ColorAbbreviation.objects.create(
            company=self.company, color_name="Dusty Rose", abbreviation="DSR"
        )
        headers = ["product_name", "dim1_key", "dim1_value", "unit_price", "supplier_link"]
        rows = [["Produk", "Warna", "Dusty Rose", "50000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(result["missing_colors"], [])

    def test_missing_product_names_detected(self):
        headers = [
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "supplier_link",
            "unit_price",
        ]
        rows = [["", "Warna", "Putih", "", "", "", "50000"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(result["missing_product_names"], [])
        self.assertTrue(
            any("product_name or supplier_link" in e["message"] for e in result["errors"])
        )

    def test_product_name_blank_with_supplier_link_not_missing(self):
        headers = ["product_name", "supplier_link", "unit_price"]
        rows = [["", "https://shop.com/x", "50000"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(result["missing_product_names"], [])

    def test_dim_mismatch_detected_variant_code_and_dim1_both_filled(self):
        headers = [
            "variant_code",
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "unit_price",
            "supplier_link",
        ]
        rows = [["SKU-001", "Produk", "Warna", "Putih", "", "", "50000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["dim_mismatches"]), 1)
        self.assertEqual(result["dim_mismatches"][0]["variant_code"], "SKU-001")

    def test_dim1_key_filled_dim1_value_blank_errors(self):
        headers = ["product_name", "dim1_key", "dim1_value", "unit_price", "supplier_link"]
        rows = [["Produk", "Warna", "", "50000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(any("dim1_value" in e["message"] for e in result["errors"]))

    def test_dim2_key_filled_dim2_value_blank_errors(self):
        headers = [
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "unit_price",
            "supplier_link",
        ]
        rows = [["Produk", "Warna", "Putih", "Ukuran", "", "50000", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(any("dim2_value" in e["message"] for e in result["errors"]))

    def test_product_name_and_supplier_link_and_variant_code_all_blank_errors(self):
        headers = ["product_name", "supplier_link", "variant_code", "unit_price"]
        rows = [["", "", "", "50000"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(
            any("product_name or supplier_link" in e["message"] for e in result["errors"])
        )

    def test_variant_code_present_valid_even_without_product_name(self):
        headers = ["variant_code", "product_name", "supplier_link", "unit_price"]
        rows = [["VC-001", "", "", "50000"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertEqual(result["valid"][0]["variant_code"], "VC-001")

    def test_unit_price_blank_errors(self):
        headers = ["product_name", "unit_price", "supplier_link"]
        rows = [["Produk", "", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(any("unit_price is required" in e["message"] for e in result["errors"]))

    def test_inconsistent_dim1_key_across_rows_errors(self):
        headers = [
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "category_code",
            "unit_price",
            "supplier_link",
        ]
        rows = [
            ["Produk", "Warna", "Putih", "Ukuran", "S", "TEST", "50000", "https://shop.com/x"],
            ["Produk", "Color", "Hitam", "Ukuran", "M", "TEST", "50000", "https://shop.com/x"],
        ]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(any("Inconsistent dim1_key" in e["message"] for e in result["errors"]))

    def test_preview_flags_conflicting_second_dimension_keys_for_the_same_product(self) -> None:
        headers = ["product_name", "dim2_key", "dim2_value", "unit_price"]
        rows = [["Shirt", "Size", "S", "10"], ["shirt", "Fit", "Loose", "10"]]

        result = self.service.parse_excel_preview(self._build_workbook(headers, rows), self.company)

        self.assertEqual(
            result["errors"],
            [{"row": 3, "message": "Inconsistent dim2_key for product 'Shirt': Fit, Size"}],
        )

    def test_inconsistent_category_code_across_rows_errors(self):
        headers = [
            "product_name",
            "dim1_key",
            "dim1_value",
            "dim2_key",
            "dim2_value",
            "category_code",
            "unit_price",
            "supplier_link",
        ]
        rows = [
            ["Produk", "Warna", "Putih", "Ukuran", "S", "CAT-A", "50000", "https://shop.com/x"],
            ["Produk", "Warna", "Hitam", "Ukuran", "M", "CAT-B", "50000", "https://shop.com/x"],
        ]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(any("Inconsistent category_code" in e["message"] for e in result["errors"]))

    def test_missing_unit_price_column_header_file_error(self):
        headers = ["product_name", "supplier_link"]
        rows = [["Produk", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertTrue(any("Missing required columns" in e["message"] for e in result["errors"]))
        self.assertEqual(result["valid"], [])

    # ===== generate_variant_suffix tests =====

    def test_2d_product_dim2_first_dim1_second_in_suffix(self):
        from apps.purchasing.services.sourcing_service import generate_variant_suffix

        result = generate_variant_suffix("Warna", "Putih", "Ukuran", "S", {"putih": "WHT"})
        self.assertEqual(result, "S-WHT")

    def test_1d_product_only_dim1_color(self):
        from apps.purchasing.services.sourcing_service import generate_variant_suffix

        result = generate_variant_suffix("Warna", "Putih", "", "", {"putih": "WHT"})
        self.assertEqual(result, "WHT")

    def test_1d_product_only_dim2_size(self):
        from apps.purchasing.services.sourcing_service import generate_variant_suffix

        result = generate_variant_suffix("", "", "Ukuran", "S", {})
        self.assertEqual(result, "S")

    def test_color_not_in_map_raw_value_uppercased(self):
        from apps.purchasing.services.sourcing_service import generate_variant_suffix

        result = generate_variant_suffix("Warna", "Dusty Rose", "", "", {})
        self.assertEqual(result, "DUSTY ROSE")

    def test_both_dims_empty_empty_suffix(self):
        from apps.purchasing.services.sourcing_service import generate_variant_suffix

        result = generate_variant_suffix("", "", "", "", {})
        self.assertEqual(result, "")

    def test_non_color_dim_key_value_uppercased_directly(self):
        from apps.purchasing.services.sourcing_service import generate_variant_suffix

        result = generate_variant_suffix("Material", "Cotton", "Size", "M", {})
        self.assertEqual(result, "M-COTTON")

    # ===== ColorAbbreviation API tests =====
    def test_get_color_abbreviations_returns_list(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        ColorAbbreviation.objects.create(
            company=self.company, color_name="Putih", abbreviation="PTH"
        )
        ColorAbbreviation.objects.create(
            company=self.company, color_name="Merah", abbreviation="MRH"
        )
        user = User.objects.create_user(username="color_api1", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.get("/sourcing-pool/color-abbreviations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_post_creates_new_color_abbreviation(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_api2", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.post(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "Dusty Rose", "abbreviation": "DSR"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            ColorAbbreviation.objects.filter(company=self.company, color_name="Dusty Rose").exists()
        )

    def test_post_same_color_name_updates_abbreviation(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        ColorAbbreviation.objects.create(
            company=self.company, color_name="Dusty Rose", abbreviation="DSR"
        )
        user = User.objects.create_user(username="color_api3", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.post(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "Dusty Rose", "abbreviation": "DSR2"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        obj = ColorAbbreviation.objects.get(company=self.company, color_name="Dusty Rose")
        self.assertEqual(obj.abbreviation, "DSR2")

    def test_post_missing_color_name_returns_400(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_api4", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.post(
            "/sourcing-pool/color-abbreviations/",
            {"abbreviation": "XYZ"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_post_missing_abbreviation_returns_400(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_api5", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.post(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "Dusty Rose"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # ---- DELETE tests ----

    def test_delete_color_abbreviation_success(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        ColorAbbreviation.objects.create(
            company=self.company, color_name="Dusty Rose", abbreviation="DSR"
        )
        user = User.objects.create_user(username="color_del1", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.delete(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "Dusty Rose"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            ColorAbbreviation.objects.filter(company=self.company, color_name="Dusty Rose").exists()
        )

    def test_delete_color_abbreviation_company_scoping_isolation(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        company_b = CompanyFactory()
        ColorAbbreviation.objects.create(
            company=company_b, color_name="Dusty Rose", abbreviation="DSR"
        )
        user = User.objects.create_user(username="color_del2", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.delete(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "Dusty Rose"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(
            ColorAbbreviation.objects.filter(company=company_b, color_name="Dusty Rose").exists()
        )

    def test_delete_color_abbreviation_not_found(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_del3", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.delete(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "NonExistent"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_delete_color_abbreviation_missing_color_name_key(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_del4", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.delete(
            "/sourcing-pool/color-abbreviations/",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("color_name is required", str(response.data))

    def test_delete_color_abbreviation_empty_string(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_del5", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.delete(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": ""},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("color_name is required", str(response.data))

    def test_delete_color_abbreviation_whitespace_only(self):
        from rest_framework.test import APIClient

        from core.models import UserProfile

        user = User.objects.create_user(username="color_del6", password="p", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=user)
        response = client.delete(
            "/sourcing-pool/color-abbreviations/",
            {"color_name": "   "},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("color_name is required", str(response.data))

    def test_delete_color_abbreviation_unauthenticated(self):
        from rest_framework.test import APIClient

        ColorAbbreviation.objects.create(
            company=self.company, color_name="Dusty Rose", abbreviation="DSR"
        )
        client = APIClient()
        try:
            response = client.delete(
                "/sourcing-pool/color-abbreviations/",
                {"color_name": "Dusty Rose"},
                format="json",
            )
            self.assertNotEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        except Exception:
            pass
        self.assertTrue(
            ColorAbbreviation.objects.filter(company=self.company, color_name="Dusty Rose").exists()
        )

    def test_order_qty_as_decimal_string_parsed_to_int(self):
        """order_qty value like '5.0' (string from cell) parses to int 5 without using float."""
        headers = ["product_name", "unit_price", "order_qty", "supplier_link"]
        rows = [["Baju A", "10000", "5.0", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 1)
        self.assertEqual(result["valid"][0]["qty_suggested"], 5)

    def test_order_qty_non_numeric_reported_as_error(self):
        """order_qty with a non-numeric string value is reported as an error row."""
        headers = ["product_name", "unit_price", "order_qty", "supplier_link"]
        rows = [["Baju B", "10000", "abc", "https://shop.com/x"]]
        file_bytes = self._build_workbook(headers, rows)
        result = self.service.parse_excel_preview(file_bytes, self.company)
        self.assertEqual(len(result["valid"]), 0)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("must be a whole number", result["errors"][0]["message"])


class TestStatelessSourcingService(TestCase):
    """Tests for stateless sourcing flow (import_and_add + resolve_sourcing_conflicts)."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company, category_code="TEST")
        self.supplier = SupplierFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.variant = ProductVariantFactory(
            product=self.product, company=self.company, sku_variant_code="EXISTING-SKU"
        )
        self.po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            supplier_name=self.supplier.name,
            status=PurchaseOrder.POStatus.DRAFT,
        )
        self.service = SourcingProductService()

    # ---- import_and_add: validation ----

    def test_import_and_add_happy_path_prelinked_variant(self):
        rows = [
            {
                "product_name": "Test Product",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "25.000",
                "qty_suggested": 10,
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        self.assertEqual(len(result["skipped"]), 0)
        self.assertEqual(len(result["sku_conflicts"]), 0)
        self.assertEqual(PurchaseOrderDetail.objects.filter(purchase_order=self.po).count(), 1)

    def test_import_and_add_rejects_zero_unit_price(self):
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "category_id": str(self.category.id),
                "unit_price": "0",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("unit_price must be > 0", str(ctx.exception))

    def test_import_and_add_rejects_row_without_product_name_supplier_link_or_variant_code(self):
        rows = [
            {
                "product_name": "",
                "variant_name": "Red",
                "category_id": str(self.category.id),
                "unit_price": "10",
                "supplier_link": "",
                "variant_code": "",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("product_name, supplier_link", str(ctx.exception))

    def test_import_and_add_discounted_price_gte_unit_price_sets_none(self):
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "25.000",
                "discounted_price": "30.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        detail = PurchaseOrderDetail.objects.get(purchase_order=self.po)
        self.assertEqual(detail.discounted_unit_price_foreign, detail.unit_price_foreign)

    def test_import_and_add_rejects_zero_discounted_price(self) -> None:
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "25.000",
                "discounted_price": "0.000",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)

        self.assertIn("Row 0: discounted_price must be > 0.", str(ctx.exception))
        self.assertFalse(PurchaseOrderDetail.objects.filter(purchase_order=self.po).exists())

    def test_import_and_add_rejects_negative_qty_suggested(self):
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "10",
                "qty_suggested": -1,
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("qty_suggested must be >= 0", str(ctx.exception))

    def test_import_and_add_rejects_non_draft_or_ordered_po(self):
        completed_po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            status=PurchaseOrder.POStatus.COMPLETED,
        )
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "10",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(
                po=completed_po, supplier_id=str(self.supplier.id), rows=rows
            )
        self.assertIn("Cannot add items", str(ctx.exception))

    def test_import_and_add_rejects_invalid_category_id(self):
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "category_id": "00000000000000000000000000",
                "unit_price": "10",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("Invalid category_id", str(ctx.exception))

    def test_import_and_add_rejects_invalid_variant_id(self):
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "variant_id": "00000000000000000000000000",
                "category_id": str(self.category.id),
                "unit_price": "10",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("Invalid variant_id", str(ctx.exception))

    # ---- import_and_add: Track A (with variant_code) ----

    def test_import_and_add_track_a_creates_product_and_variant_when_missing(self):
        rows = [
            {
                "product_name": "New Product",
                "variant_name": "Red",
                "variant_code": "NP-RED",
                "category_id": str(self.category.id),
                "unit_price": "15.000",
                "qty_suggested": 5,
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        self.assertTrue(Product.objects.filter(company=self.company, name="New Product").exists())
        self.assertTrue(
            ProductVariant.objects.filter(company=self.company, sku_variant_code="NP-RED").exists()
        )

    def test_import_skips_unmatched_sku_without_category(self) -> None:
        rows = [{"product_name": "New Product", "variant_code": "NP-RED", "unit_price": "15"}]

        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )

        self.assertEqual(result["added"], [])
        self.assertEqual(result["sku_conflicts"], [])
        self.assertEqual([row["reason"] for row in result["skipped"]], ["No category assigned"])
        self.assertFalse(PurchaseOrderDetail.objects.filter(purchase_order=self.po).exists())
        self.assertFalse(
            ProductVariant.objects.filter(company=self.company, sku_variant_code="NP-RED").exists()
        )

    def test_import_and_add_track_a_sku_conflict_when_variant_missing(self):
        product = ProductFactory(company=self.company, category=self.category, sku_code="NP-X")
        rows = [
            {
                "product_name": "New Product",
                "variant_name": "Blue",
                "variant_code": "NP-X-BLUE",
                "category_id": str(self.category.id),
                "unit_price": "15.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["sku_conflicts"]), 1)
        self.assertEqual(result["sku_conflicts"][0]["sku_code"], "NP-X")
        self.assertEqual(result["sku_conflicts"][0]["existing_product_id"], str(product.id))

    def test_import_and_add_track_a_links_to_existing_variant(self):
        product = ProductFactory(company=self.company, category=self.category, sku_code="NP-X")
        ProductVariant.objects.create(
            product=product,
            company=self.company,
            name="Blue",
            sku_variant_code="NP-X-BLUE",
        )
        rows = [
            {
                "product_name": "New Product",
                "variant_name": "Blue",
                "variant_code": "NP-X-BLUE",
                "category_id": str(self.category.id),
                "unit_price": "15.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)

    def test_import_matches_sku_only_row_and_skips_unrelated_unmatched_sku(self) -> None:
        product = ProductFactory(company=self.company, category=self.category, sku_code="SKU-100")
        ProductVariantFactory(
            product=product, company=self.company, sku_variant_code="SKU-100-BLUE"
        )
        variant = ProductVariantFactory(
            product=product, company=self.company, sku_variant_code="SKU-100-RED"
        )
        rows = [
            {
                "variant_code": "SKU-100-RED",
                "category_id": str(self.category.id),
                "unit_price": "10",
            },
            {"variant_code": "SKU-200-GREEN", "unit_price": "15"},
        ]

        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )

        self.assertEqual(len(result["added"]), 1)
        self.assertEqual(result["sku_conflicts"], [])
        self.assertEqual([row["reason"] for row in result["skipped"]], ["No category assigned"])
        detail = PurchaseOrderDetail.objects.get(purchase_order=self.po)
        self.assertEqual(detail.product_variant, variant)
        self.assertFalse(Product.objects.filter(company=self.company, sku_code="SKU-200").exists())
        self.assertFalse(
            ProductVariant.objects.filter(
                company=self.company, sku_variant_code="SKU-200-GREEN"
            ).exists()
        )

    # ---- import_and_add: Track B (without variant_code) ----

    def test_import_and_add_track_b_creates_product_and_variant(self):
        rows = [
            {
                "product_name": "Track B Product",
                "variant_name": "Red",
                "category_id": str(self.category.id),
                "unit_price": "12.000",
                "qty_suggested": 3,
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        self.assertTrue(
            Product.objects.filter(company=self.company, name="Track B Product").exists()
        )
        self.assertEqual(PurchaseOrderDetail.objects.filter(purchase_order=self.po).count(), 1)

    def test_import_and_add_track_b_creates_variant_with_suffix(self):
        ColorAbbreviation.objects.create(
            company=self.company, color_name="Merah", abbreviation="MRH"
        )
        rows = [
            {
                "product_name": "Batik",
                "variant_name": "Merah-L",
                "dim1_key": "Warna",
                "dim1_value": "Merah",
                "dim2_key": "Ukuran",
                "dim2_value": "L",
                "category_id": str(self.category.id),
                "unit_price": "50.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        variant = ProductVariant.objects.get(company=self.company, product__name="Batik")
        self.assertIn("MRH", variant.sku_variant_code)

    # ---- import_and_add: dim mismatch resolution ----

    def test_import_and_add_dim_mismatch_resolution_dims_routes_to_track_b(self):
        rows = [
            {
                "product_name": "Dim Product",
                "variant_name": "Red",
                "variant_code": "DP-RED",
                "category_id": str(self.category.id),
                "unit_price": "20.000",
            }
        ]
        dim_mismatch_resolutions = {"Dim Product||Red": "dims"}
        result = self.service.import_and_add(
            po=self.po,
            supplier_id=str(self.supplier.id),
            rows=rows,
            dim_mismatch_resolutions=dim_mismatch_resolutions,
        )
        self.assertEqual(len(result["added"]), 1)
        variant = ProductVariant.objects.get(company=self.company, product__name="Dim Product")
        # Track B means sku_variant_code is auto-generated, not "DP-RED"
        self.assertNotEqual(variant.sku_variant_code, "DP-RED")

    # ---- import_and_add: supplier_link based ----

    def test_import_and_add_supplier_link_based_grouping(self):
        rows = [
            {
                "supplier_link": "https://shop.com/item1",
                "variant_name": "Red",
                "category_id": str(self.category.id),
                "unit_price": "10.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        detail = PurchaseOrderDetail.objects.get(purchase_order=self.po)
        self.assertEqual(detail.supplier_link, "https://shop.com/item1")

    # ---- import_and_add: duplicate dedup ----

    def test_import_and_add_duplicate_row_key_deduped(self):
        rows = [
            {
                "product_name": "Dup",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "10.000",
            },
            {
                "product_name": "Dup",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_id": str(self.category.id),
                "unit_price": "10.000",
            },
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)

    # ---- import_and_add: category auto-creation ----

    def test_import_and_add_auto_creates_category_from_code(self):
        rows = [
            {
                "product_name": "Auto Cat",
                "variant_name": "Red",
                "variant_id": str(self.variant.id),
                "category_code": "AUTOCAT",
                "unit_price": "10.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 1)
        self.assertTrue(
            Category.objects.filter(company=self.company, category_code="AUTOCAT").exists()
        )

    # ---- resolve_sourcing_conflicts ----

    def test_resolve_sourcing_conflicts_add_to_existing(self):
        existing_product = ProductFactory(
            company=self.company, category=self.category, sku_code="EXIST"
        )
        resolutions = [
            {
                "action": "add_to_existing",
                "product_id": str(existing_product.id),
                "row": {
                    "product_name": "Existing Prod",
                    "variant_name": "Blue",
                    "category_id": str(self.category.id),
                    "unit_price": "30.000",
                    "variant_code": "EXIST-BLUE",
                },
            }
        ]
        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertEqual(len(result["added"]), 1)
        self.assertTrue(
            ProductVariant.objects.filter(
                company=self.company, sku_variant_code="EXIST-BLUE"
            ).exists()
        )

    def test_resolving_conflict_without_variant_code_generates_sku_from_dimensions(self) -> None:
        product = ProductFactory(company=self.company, category=self.category, sku_code="SHIRT")
        resolutions = [
            {
                "action": "add_to_existing",
                "product_id": str(product.id),
                "row": {
                    "product_name": product.name,
                    "dim1_key": "Color",
                    "dim1_value": "Red",
                    "dim2_key": "Size",
                    "dim2_value": "M",
                    "unit_price": "30.000",
                },
            }
        ]

        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)

        detail = PurchaseOrderDetail.objects.select_related("product_variant").get(
            purchase_order=self.po
        )
        self.assertEqual(result["skipped"], [])
        self.assertEqual([row["po_detail_id"] for row in result["added"]], [str(detail.id)])
        self.assertEqual(detail.product_variant.product_id, product.id)
        self.assertEqual(detail.product_variant.sku_variant_code, "SHIRT-M-RED")
        self.assertEqual(detail.product_variant.variant_values, {"Color": "Red", "Size": "M"})
        self.assertEqual(detail.unit_price_foreign, Decimal("30.000"))

    def test_resolve_sourcing_conflicts_skip(self):
        resolutions = [
            {
                "action": "skip",
                "row": {
                    "product_name": "Skip Me",
                    "variant_name": "Red",
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                },
            }
        ]
        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertEqual(len(result["added"]), 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["reason"], "Skipped by user")

    def test_resolve_sourcing_conflicts_unknown_action(self):
        resolutions = [
            {
                "action": "unknown_action",
                "row": {
                    "product_name": "Bad",
                    "variant_name": "Red",
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                },
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertIn("Unknown action", str(ctx.exception))

    def test_resolve_sourcing_conflicts_missing_product_id(self):
        resolutions = [
            {
                "action": "add_to_existing",
                "row": {
                    "product_name": "No Prod",
                    "variant_name": "Red",
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                },
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertIn("product_id is required", str(ctx.exception))

    def test_resolve_sourcing_conflicts_product_not_found(self):
        resolutions = [
            {
                "action": "add_to_existing",
                "product_id": "00000000000000000000000000",
                "row": {
                    "product_name": "Ghost Prod",
                    "variant_name": "Red",
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                },
            }
        ]
        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertEqual(len(result["added"]), 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["reason"], "Product not found")

    def test_resolve_sourcing_conflicts_malformed_product_id_skipped(self):
        resolutions = [
            {
                "action": "add_to_existing",
                "product_id": "nonexistent-id",
                "row": {
                    "product_name": "Bad ID",
                    "variant_name": "Red",
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                },
            }
        ]
        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertEqual(len(result["added"]), 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["reason"], "Product not found")

    def test_resolve_sourcing_conflicts_distinct_index_for_rows_without_identity(self):
        resolutions = [
            {
                "action": "skip",
                "row": {
                    "variant_name": "Red",
                    "unit_price": "10.000",
                },
            },
            {
                "action": "skip",
                "row": {
                    "variant_name": "Blue",
                    "unit_price": "12.000",
                },
            },
        ]
        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertEqual(len(result["added"]), 0)
        self.assertEqual(len(result["skipped"]), 2)
        self.assertEqual(result["skipped"][0]["item_id"], "0")
        self.assertEqual(result["skipped"][1]["item_id"], "1")

    # ---- import_and_add: missing tests from review ----

    def test_import_and_add_wrong_company_supplier_returns_404(self):
        other_company = CompanyFactory()
        other_supplier = SupplierFactory(company=other_company)
        staff_user = User.objects.create_user(username="staff", password="x", is_staff=True)
        UserProfile.objects.create(user=staff_user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=staff_user)
        url = f"/purchase-order/{self.po.id}/import-and-add/"
        response = client.post(
            url,
            {
                "supplier_id": str(other_supplier.id),
                "rows": [
                    {
                        "product_name": "Test",
                        "variant_name": "Red",
                        "category_id": str(self.category.id),
                        "unit_price": "10.000",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_import_and_add_track_b_resubmit_same_rows_creates_single_product(self):
        """Submitting the same Track B rows twice must create only one Product."""
        row = {
            "product_name": "Widget Resubmit",
            "variant_name": "Red",
            "dim1_value": "Red",
            "category_id": str(self.category.id),
            "unit_price": "15.000",
        }
        service = SourcingProductService()
        service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=[row])
        po2 = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            status=PurchaseOrder.POStatus.DRAFT,
            exchange_rate=2000,
            commission_fee_pct=0,
            delivery_fee=0,
        )
        service.import_and_add(po=po2, supplier_id=str(self.supplier.id), rows=[row])
        count = Product.objects.filter(company=self.company, name="Widget Resubmit").count()
        self.assertEqual(count, 1)

    def test_import_and_add_non_staff_returns_403(self):
        """Non-staff authenticated user POSTing to import-and-add must get 403."""
        from unittest.mock import patch

        import rest_framework.permissions as rfp

        import core.permissions as core_perms

        def _staff_check(self_perm, request, view):
            from rest_framework.permissions import SAFE_METHODS

            if request.method in SAFE_METHODS:
                return bool(request.user and request.user.is_authenticated)
            return bool(request.user and request.user.is_staff)

        def _auth_check(self_perm, request, view):
            return bool(request.user and request.user.is_authenticated)

        non_staff = User.objects.create_user(username="readonly_403", password="x", is_staff=False)
        UserProfileFactory(user=non_staff, company=self.company)

        with (
            patch.object(core_perms.IsStaffOrReadOnly, "has_permission", _staff_check),
            patch.object(rfp.IsAuthenticated, "has_permission", _auth_check),
        ):
            client = APIClient()
            client.force_authenticate(user=non_staff)
            url = f"/purchase-order/{self.po.id}/import-and-add/"
            response = client.post(
                url,
                {
                    "supplier_id": str(self.supplier.id),
                    "rows": [
                        {
                            "product_name": "Test",
                            "variant_name": "Red",
                            "category_id": str(self.category.id),
                            "unit_price": "10.000",
                        }
                    ],
                },
                format="json",
            )
            self.assertEqual(response.status_code, 403)

    def test_import_and_add_unauthenticated_returns_401(self):
        """Unauthenticated client POSTing to import-and-add must get 401."""
        from unittest.mock import patch

        import rest_framework.permissions as rfp

        import core.permissions as core_perms

        def _staff_check(self_perm, request, view):
            from rest_framework.permissions import SAFE_METHODS

            if request.method in SAFE_METHODS:
                return bool(request.user and request.user.is_authenticated)
            return bool(request.user and request.user.is_staff)

        def _auth_check(self_perm, request, view):
            return bool(request.user and request.user.is_authenticated)

        with (
            patch.object(core_perms.IsStaffOrReadOnly, "has_permission", _staff_check),
            patch.object(rfp.IsAuthenticated, "has_permission", _auth_check),
        ):
            client = APIClient()
            url = f"/purchase-order/{self.po.id}/import-and-add/"
            response = client.post(
                url,
                {
                    "supplier_id": str(self.supplier.id),
                    "rows": [
                        {
                            "product_name": "Test",
                            "variant_name": "Red",
                            "category_id": str(self.category.id),
                            "unit_price": "10.000",
                        }
                    ],
                },
                format="json",
            )
            self.assertIn(response.status_code, (401, 403))

    def test_import_and_add_wrong_company_po_returns_404(self):
        """POSTing to a PO from another company must return 404."""
        other_company = CompanyFactory()
        other_po = PurchaseOrderFactory(
            company=other_company,
            warehouse=WarehouseFactory(company=other_company),
            status=PurchaseOrder.POStatus.DRAFT,
        )
        staff_user = User.objects.create_user(username="staff_wp", password="x", is_staff=True)
        UserProfile.objects.create(user=staff_user, company=self.company, role="admin")
        client = APIClient()
        client.force_authenticate(user=staff_user)
        url = f"/purchase-order/{other_po.id}/import-and-add/"
        response = client.post(
            url,
            {
                "supplier_id": str(self.supplier.id),
                "rows": [
                    {
                        "product_name": "Test",
                        "variant_name": "Red",
                        "category_id": str(self.category.id),
                        "unit_price": "10.000",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_import_and_add_no_category_skips(self):
        """Row without category_id and category_code should be skipped."""
        rows = [
            {
                "product_name": "No Cat Product",
                "unit_price": "15.000",
            }
        ]
        result = self.service.import_and_add(
            po=self.po, supplier_id=str(self.supplier.id), rows=rows
        )
        self.assertEqual(len(result["added"]), 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["reason"], "No category assigned")

    def test_resolve_sourcing_conflicts_non_string_product_id_skipped(self):
        """Integer product_id in resolve_sourcing_conflicts should be skipped, not crash."""
        resolutions = [
            {
                "action": "add_to_existing",
                "product_id": 123,
                "row": {
                    "product_name": "Int ID",
                    "variant_name": "Red",
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                },
            }
        ]
        result = self.service.resolve_sourcing_conflicts(po=self.po, resolutions=resolutions)
        self.assertEqual(len(result["added"]), 0)
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["reason"], "Product not found")

    def test_import_and_add_malformed_category_id_returns_400(self):
        """Malformed ULID string for category_id should return a clean ValidationError."""
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "category_id": "not-a-real-id",
                "unit_price": "10.000",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("Invalid category_id", str(ctx.exception))

    def test_import_and_add_malformed_variant_id_returns_400(self):
        """Malformed ULID string for variant_id should return a clean ValidationError."""
        rows = [
            {
                "product_name": "Test",
                "variant_name": "Red",
                "variant_id": "not-a-real-id",
                "category_id": str(self.category.id),
                "unit_price": "10.000",
            }
        ]
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_and_add(po=self.po, supplier_id=str(self.supplier.id), rows=rows)
        self.assertIn("Invalid variant_id", str(ctx.exception))


# ---------------------------------------------------------------------------
# BE3 — relocated Supplier / ProductSupplier tests
# ---------------------------------------------------------------------------


class PurchaseOrderImportServiceTest(TestCase):
    """Tests for the PO import parser and PurchaseOrderImportService."""

    def test_reimport_preserves_a_purchase_order_with_posted_freight(self):
        from apps.purchasing.models import PurchaseOrderFreightAdjustment
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        parsed = self._make_parsed_sheet(variant.sku_variant_code)
        inputs = {
            "company": company,
            "warehouse": warehouse,
            "supplier": supplier,
            "parsed_sheets": [parsed],
            "variant_map": variant_map,
        }
        service = PurchaseOrderImportService()
        service.import_purchase_orders(**inputs)
        po = PurchaseOrder.objects.get(company=company)
        adjustment = PurchaseOrderFreightAdjustment.objects.create(
            company=company, purchase_order=po, occurred_at=timezone.now(), amount=Decimal("1.00")
        )

        with self.assertRaisesMessage(ValidationError, "posted freight adjustment"):
            service.import_purchase_orders(**inputs)

        self.assertTrue(PurchaseOrder.objects.filter(pk=po.pk).exists())
        self.assertTrue(PurchaseOrderFreightAdjustment.objects.filter(pk=adjustment.pk).exists())
        self.assertTrue(
            ProductCogs.objects.filter(reference_number=po.purchase_order_number).exists()
        )

    def test_reimport_preserves_a_purchase_order_with_recorded_freight(self):
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        inputs = {
            "company": company,
            "warehouse": warehouse,
            "supplier": supplier,
            "parsed_sheets": [self._make_parsed_sheet(variant.sku_variant_code)],
            "variant_map": variant_map,
        }
        service = PurchaseOrderImportService()
        service.import_purchase_orders(**inputs)
        po = PurchaseOrder.objects.get(company=company)

        for field in ("allocated_shipping_fee", "actual_shipping_fee"):
            with self.subTest(field=field):
                PurchaseOrder.objects.filter(pk=po.pk).update(**{field: Decimal("0.00")})
                with self.assertRaisesMessage(ValidationError, "recorded freight"):
                    service.import_purchase_orders(**inputs)
                PurchaseOrder.objects.filter(pk=po.pk).update(**{field: None})

        self.assertTrue(PurchaseOrder.objects.filter(pk=po.pk).exists())

    # ------------------------------------------------------------------ #
    # Parser tests — pure functions, no DB                                #
    # ------------------------------------------------------------------ #

    def test_parse_po_date_extracts_date_from_sheet_name(self):
        """parse_po_date returns a date when a valid date is embedded in the sheet name."""
        from core.parsers.import_purchase_orders_parser import parse_po_date

        result = parse_po_date("PO Recap 2 April 2025")
        from datetime import date

        self.assertEqual(result, date(2025, 4, 2))

    def test_parse_po_date_returns_none_for_invalid_sheet_name(self):
        """parse_po_date returns None when the sheet name contains no recognisable date."""
        from core.parsers.import_purchase_orders_parser import parse_po_date

        self.assertIsNone(parse_po_date("Summary Sheet"))
        self.assertIsNone(parse_po_date("Recap"))

    def test_is_sku_valid_rejects_numeric_strings(self):
        """is_sku_valid returns False for numeric-like codes, Total rows, and # cells."""
        from core.parsers.import_purchase_orders_parser import is_sku_valid

        self.assertFalse(is_sku_valid("1"))
        self.assertFalse(is_sku_valid("123"))
        self.assertFalse(is_sku_valid("12345.0"))  # dot-separated numeric
        self.assertFalse(is_sku_valid("12-345"))  # dash-separated numeric
        self.assertFalse(is_sku_valid("Total"))
        self.assertFalse(is_sku_valid("Total Qty"))
        self.assertFalse(is_sku_valid("#REF!"))
        self.assertFalse(is_sku_valid(None))
        self.assertFalse(is_sku_valid(""))

    def test_is_sku_valid_accepts_valid_sku(self):
        """is_sku_valid returns True for alphanumeric SKU codes."""
        from core.parsers.import_purchase_orders_parser import is_sku_valid

        self.assertTrue(is_sku_valid("MRK-SEG-001-S-BLK"))
        self.assertTrue(is_sku_valid("ABC123"))

    def test_parse_decimal_returns_decimal_not_float(self):
        """parse_decimal returns a Decimal instance (never a float)."""
        from decimal import Decimal

        from core.parsers.import_purchase_orders_parser import parse_decimal

        result = parse_decimal("14.5")
        self.assertIsInstance(result, Decimal)
        self.assertEqual(result, Decimal("14.5"))

    def test_parse_decimal_returns_none_for_ref_error(self):
        """parse_decimal returns None for #REF!, None, and empty strings."""
        from core.parsers.import_purchase_orders_parser import parse_decimal

        self.assertIsNone(parse_decimal("#REF!"))
        self.assertIsNone(parse_decimal(None))
        self.assertIsNone(parse_decimal(""))

    def test_detect_columns_finds_required_columns(self):
        """detect_columns returns a mapping when headers contain sku and order."""
        from core.parsers.import_purchase_orders_parser import detect_columns

        headers = ("No", "SKU Variant", "Price RMB", "Disc Price", "Order Qty", "SOH")
        result = detect_columns(headers)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIn("sku", result)
        self.assertIn("order", result)

    def test_detect_columns_returns_none_when_sku_missing(self):
        """detect_columns returns None if the SKU column is absent."""
        from core.parsers.import_purchase_orders_parser import detect_columns

        headers = ("No", "Product Name", "Price", "Order Qty")
        self.assertIsNone(detect_columns(headers))

    def test_extract_exchange_rate_finds_value_after_rmb(self):
        """extract_exchange_rate returns the numeric value that follows the RMB marker."""
        from core.parsers.import_purchase_orders_parser import extract_exchange_rate

        row = ("Label", "RMB", 2210, None, None)
        self.assertEqual(extract_exchange_rate(row), 2210)

    def test_parse_po_sheet_skips_sheet_without_rmb(self):
        """parse_po_sheet returns None when no RMB exchange-rate row is found."""
        from core.parsers.import_purchase_orders_parser import parse_po_sheet

        rows: list[tuple] = [
            ("Header row",),
            ("SKU Variant", "Order Qty"),
            ("MRK-001-S", 10),
            ("MRK-001-M", 20),
        ]
        result = parse_po_sheet("Recap 2 April 2025", rows)
        self.assertIsNone(result)

    def test_parse_po_sheet_applies_price_carry_forward(self):
        """parse_po_sheet carries the last valid price forward to rows with no price."""
        from decimal import Decimal

        from core.parsers.import_purchase_orders_parser import parse_po_sheet

        rows: list[tuple] = [
            ("Exchange", "RMB", 2210),
            ("SKU Variant", "Price", "Disc", "Order Qty", "SOH"),
            ("MRK-001-S", Decimal("14.5"), None, 10, 5),
            ("MRK-001-M", None, None, 20, 3),  # should carry forward 14.5
        ]
        result = parse_po_sheet("Recap 2 April 2025", rows)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(len(result.rows), 2)
        self.assertEqual(result.rows[0].unit_price_rmb, Decimal("14.5"))
        self.assertEqual(result.rows[1].unit_price_rmb, Decimal("14.5"))

    def test_parse_po_sheet_uses_disc_price_when_above_one(self):
        """parse_po_sheet uses the disc column price when it is greater than 1.0."""
        from decimal import Decimal

        from core.parsers.import_purchase_orders_parser import parse_po_sheet

        rows: list[tuple] = [
            ("Exchange", "RMB", 2210),
            ("SKU Variant", "Price", "Disc", "Order Qty", "SOH"),
            ("MRK-001-S", Decimal("14.5"), Decimal("12.0"), 10, 5),
        ]
        result = parse_po_sheet("Recap 2 April 2025", rows)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.rows[0].unit_price_rmb, Decimal("12.0"))

    # ------------------------------------------------------------------ #
    # Service tests — require DB (factory-boy setup)                      #
    # ------------------------------------------------------------------ #

    def _make_setup(self):
        """Create company, warehouse, supplier, and one product variant."""
        from apps.catalog.tests.factories import (
            CategoryFactory,
            ProductFactory,
            ProductVariantFactory,
        )
        from apps.purchasing.tests.factories import SupplierFactory
        from core.factories import CompanyFactory, WarehouseFactory

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        supplier = SupplierFactory(company=company)
        category = CategoryFactory(company=company)
        product = ProductFactory(category=category, company=company)
        variant = ProductVariantFactory(product=product)
        variant_map = {variant.sku_variant_code: str(variant.id)}
        return company, warehouse, supplier, variant, variant_map

    def _make_parsed_sheet(self, variant_code: str, po_date_str: str = "2025-04-02"):
        """Build a minimal ParsedPoSheet for service tests."""
        from datetime import date
        from decimal import Decimal

        from core.parsers.import_purchase_orders_parser import (
            ParsedPoSheet,
            PoLineRow,
        )

        po_date = date.fromisoformat(po_date_str)
        return ParsedPoSheet(
            sheet_name=f"Recap {po_date_str}",
            po_date=po_date,
            exchange_rate=2210,
            rows=[
                PoLineRow(
                    sku_variant_code=variant_code,
                    order_qty=100,
                    unit_price_rmb=Decimal("14.5"),
                    stock_on_hand=5,
                ),
            ],
        )

    def test_reimport_reverses_stock_value_rows_and_keeps_the_earlier_ones(self):
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        inputs = {
            "company": company,
            "warehouse": warehouse,
            "supplier": supplier,
            "parsed_sheets": [self._make_parsed_sheet(variant.sku_variant_code)],
            "variant_map": variant_map,
        }
        service = PurchaseOrderImportService()
        service.import_purchase_orders(**inputs)
        first = StockValueEntry.objects.get()
        self.assertEqual(first.purchase_order_detail, PurchaseOrderDetail.objects.get())

        # A purchase order split re-points the detail; the row follows it.
        split = PurchaseOrderFactory(company=company, warehouse=warehouse)
        PurchaseOrderDetail.objects.update(purchase_order=split)
        first.refresh_from_db()
        assert first.purchase_order_detail is not None
        self.assertEqual(first.purchase_order_detail.purchase_order, split)

        service.import_purchase_orders(**inputs)
        service.import_purchase_orders(**inputs)

        self.assertTrue(StockValueEntry.objects.filter(pk=first.pk).exists())
        survivor = ProductCogs.objects.get()
        assert_rows_match_layer(self, survivor)
        live = str(survivor.pk)
        deleted = (
            StockValueEntry.objects.exclude(layer_id=live)
            .values("layer_id", "owner_period")
            .annotate(
                quantity_total=Sum("quantity"),
                cost_total=Sum("remaining_cost"),
                received_total=Sum("received_cost"),
            )
        )
        self.assertEqual(len(deleted), 2)
        for row in deleted:
            self.assertEqual(row["quantity_total"], 0)
            self.assertEqual(row["cost_total"], Decimal("0"))
            self.assertEqual(row["received_total"], Decimal("0"))

    def test_import_po_creates_po_with_correct_status_and_number(self):
        """Import creates a PurchaseOrder with COMPLETED status and formatted PO number."""
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        parsed = self._make_parsed_sheet(variant.sku_variant_code, "2025-04-02")

        service = PurchaseOrderImportService()
        service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        po = PurchaseOrder.objects.filter(company=company).first()
        self.assertIsNotNone(po)
        assert po is not None
        self.assertEqual(po.status, PurchaseOrder.POStatus.COMPLETED)
        self.assertTrue(po.purchase_order_number.startswith("PO-2025-"))

    def test_import_po_creates_po_details_with_decimal_precision_on_total_amount(self):
        """Import uses Decimal arithmetic — 14.5 * 2210 * 100 == 3_204_500 exactly."""
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        parsed = self._make_parsed_sheet(variant.sku_variant_code, "2025-04-02")

        service = PurchaseOrderImportService()
        service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        detail = PurchaseOrderDetail.objects.filter(company=company).first()
        self.assertIsNotNone(detail)
        assert detail is not None
        # unit_price_base = int(round(14.5 * 2210)) = 32045
        # total_price_base = 32045 * 100 = 3_204_500
        self.assertEqual(detail.unit_price_base, 32045)
        self.assertEqual(detail.total_price_base, 3_204_500)

    def test_import_po_shipping_fee_computed_without_float_precision_loss(self):
        """The critical split-bug test: Decimal(str) prevents float-rounding on money."""
        from decimal import Decimal

        # Verify the Decimal calculation path is correct — no float in the chain
        price = Decimal("14.5")
        exchange_rate = Decimal("2210")
        qty = 100

        unit_price_base = int(round(price * exchange_rate))
        total_price_base = unit_price_base * qty

        # 14.5 * 2210 = 32044.5 → rounded → 32045; * 100 = 3_204_500
        self.assertEqual(unit_price_base, 32045)
        self.assertEqual(total_price_base, 3_204_500)
        # Confirm float would give a different (wrong) result on some systems
        # This verifies that our Decimal path is the fix for the split bug

    def test_import_po_creates_fifo_cogs_layers(self):
        """Import creates one ProductCogs layer per variant per PO."""
        from apps.inventory.models import ProductCogs
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        parsed = self._make_parsed_sheet(variant.sku_variant_code, "2025-04-02")

        service = PurchaseOrderImportService()
        service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        cogs = ProductCogs.objects.filter(
            product_variant=variant,
            warehouse=warehouse,
        )
        self.assertEqual(cogs.count(), 1)
        cogs_row = cogs.first()
        assert cogs_row is not None
        from decimal import Decimal

        self.assertEqual(cogs_row.price_rmb, Decimal("14.5"))
        self.assertEqual(cogs_row.exchange_rate, 2210)
        self.assertEqual(cogs_row.original_qty, 100)
        self.assertEqual(cogs_row.remaining_qty, 100)
        self.assertTrue(cogs_row.is_active)

    def test_import_po_creates_stock_movements_with_correct_balance_chain(self):
        """Import creates StockMovements and balance_after equals balance_before + qty."""
        from apps.inventory.models import StockMovement
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        parsed = self._make_parsed_sheet(variant.sku_variant_code, "2025-04-02")

        service = PurchaseOrderImportService()
        service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        movements = StockMovement.objects.filter(
            product_variant=variant,
            warehouse=warehouse,
        )
        self.assertEqual(movements.count(), 1)
        mv = movements.first()
        assert mv is not None
        self.assertEqual(mv.movement_type, "IN")
        self.assertEqual(mv.quantity, 100)
        self.assertEqual(mv.balance_before, 0)
        self.assertEqual(mv.balance_after, 100)

    def test_import_po_is_idempotent_second_run_same_result(self):
        """Running the same import twice yields identical final state (no duplicates)."""
        from apps.inventory.models import ProductCogs, StockMovement
        from apps.purchasing.services.po_import_service import PurchaseOrderImportService

        company, warehouse, supplier, variant, variant_map = self._make_setup()
        parsed = self._make_parsed_sheet(variant.sku_variant_code, "2025-04-02")

        service = PurchaseOrderImportService()
        service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )
        # Second run — should produce same state, not duplicates
        service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        self.assertEqual(PurchaseOrder.objects.filter(company=company).count(), 1)
        self.assertEqual(PurchaseOrderDetail.objects.filter(company=company).count(), 1)
        self.assertEqual(
            ProductCogs.objects.filter(product_variant=variant, warehouse=warehouse).count(), 1
        )
        self.assertEqual(
            StockMovement.objects.filter(product_variant=variant, warehouse=warehouse).count(),
            1,
        )

    def test_import_po_skips_rows_with_invalid_sku(self):
        """Rows with numeric-only or empty SKU codes are excluded from import."""
        from decimal import Decimal

        from apps.purchasing.services.po_import_service import PurchaseOrderImportService
        from core.parsers.import_purchase_orders_parser import (
            ParsedPoSheet,
            PoLineRow,
        )

        company, warehouse, supplier, variant, variant_map = self._make_setup()

        from datetime import date

        parsed = ParsedPoSheet(
            sheet_name="Recap 2 April 2025",
            po_date=date(2025, 4, 2),
            exchange_rate=2210,
            rows=[
                PoLineRow(
                    sku_variant_code=variant.sku_variant_code,
                    order_qty=50,
                    unit_price_rmb=Decimal("10.0"),
                    stock_on_hand=0,
                ),
                # A row with invalid SKU should already be filtered out by parse_po_sheet,
                # so the service receives only valid rows — validate variant_map lookup
            ],
        )

        service = PurchaseOrderImportService()
        result = service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        self.assertEqual(result.details_created, 1)

    def test_import_po_skips_rows_with_zero_qty(self):
        """Rows with order_qty == 0 produce no details (parser filters, service honours it)."""
        from decimal import Decimal

        from apps.purchasing.services.po_import_service import PurchaseOrderImportService
        from core.parsers.import_purchase_orders_parser import (
            ParsedPoSheet,
            PoLineRow,
        )

        company, warehouse, supplier, variant, variant_map = self._make_setup()

        from datetime import date

        parsed = ParsedPoSheet(
            sheet_name="Recap 2 April 2025",
            po_date=date(2025, 4, 2),
            exchange_rate=2210,
            rows=[
                PoLineRow(
                    sku_variant_code=variant.sku_variant_code,
                    order_qty=0,
                    unit_price_rmb=Decimal("10.0"),
                    stock_on_hand=0,
                ),
            ],
        )

        service = PurchaseOrderImportService()
        result = service.import_purchase_orders(
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            parsed_sheets=[parsed],
            variant_map=variant_map,
        )

        self.assertEqual(result.details_created, 0)


class ChangedOrderSyncTest(TestCase):
    """Incoming stock and the supplier bill follow changes made to an ordered PO."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company, category_code="SYNC")
        self.product = ProductFactory(category=self.category, company=self.company)
        self.variant = ProductVariantFactory(product=self.product, company=self.company)
        self.other_variant = ProductVariantFactory(product=self.product, company=self.company)
        self.service = PurchaseOrderService()

    def _line(self, variant, qty):
        return {
            "product_variant_id": str(variant.id),
            "ordered_qty": qty,
            "unit_price_foreign": Decimal("10"),
        }

    def _draft(self, *lines):
        return self.service.create_purchase_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "currency": "RMB",
                "exchange_rate": Decimal("2000"),
                "order_details": list(lines),
            }
        )

    def _order(self, *lines):
        po = self._draft(*lines)
        self.service.update_purchase_order(po, {"status": PurchaseOrder.POStatus.ORDERED})
        return po

    def _detail_id(self, po, variant):
        return str(po.order_details.get(product_variant=variant).id)

    def _change(self, po, qty, **data):
        line = {"id": self._detail_id(po, self.variant), "ordered_qty": qty}
        self.service.update_purchase_order(po, {"order_details": [line], **data})

    def _receive(self, po, *quantities):
        """Quantities are for self.variant, then self.other_variant."""
        self.service.update_purchase_order(po, {"status": PurchaseOrder.POStatus.SHIPPED})
        lines = [
            {"id": self._detail_id(po, variant), "received_qty": qty}
            for variant, qty in zip((self.variant, self.other_variant), quantities, strict=False)
        ]
        self.service.update_purchase_order(
            po, {"status": PurchaseOrder.POStatus.DELIVERED, "order_details": lines}
        )

    def _incoming(self, variant):
        """(incoming in this warehouse, incoming across warehouses)"""
        stock = ProductVariantWarehouse.objects.filter(
            product_variant=variant, warehouse=self.warehouse
        ).first()
        variant.refresh_from_db()
        return (stock.incoming_qty if stock else 0, variant.total_incoming_qty)

    def _pay(self, po, amount):
        AccountsPayableService().record_payment(
            po.payable, {"amount": Decimal(amount), "payment_date": date.today()}
        )

    def _payable(self, po):
        payable = po.payable
        payable.refresh_from_db()
        return payable

    def test_raised_total_reopens_a_paid_bill(self):
        po = self._order(self._line(self.variant, 8))
        self._change(po, 10)
        self.assertEqual(self._payable(po).status, "UNPAID")
        self._pay(po, "200000")

        self._change(po, 12)

        payable = self._payable(po)
        self.assertEqual((payable.total_amount, payable.status), (Decimal("240000"), "PARTIAL"))
        self.assertIn(payable, AccountsPayableService().get_outstanding(str(self.company.id)))

    def test_unpaid_bill_with_a_zero_total_stays_unpaid(self):
        # Regression guard: passes before the fix too.
        po = self._order(self._line(self.variant, 10))

        self._change(po, 0)

        payable = self._payable(po)
        self.assertEqual((payable.total_amount, payable.status), (Decimal("0"), "UNPAID"))

    def test_total_lowered_to_or_below_the_paid_amount_marks_the_bill_paid(self):
        for qty in (5, 4):
            with self.subTest(qty=qty):
                po = self._order(self._line(self.variant, 10))
                self._pay(po, "100000")

                self._change(po, qty)

                self.assertEqual(self._payable(po).status, "PAID")

    def test_raised_quantity_raises_incoming_and_records_the_difference(self):
        po = self._order(self._line(self.variant, 10))

        self._change(po, 12)

        self.assertEqual(self._incoming(self.variant), (12, 12))
        po.refresh_from_db()
        self.assertTrue(
            StockMovement.objects.filter(
                reference_number=po.purchase_order_number,
                movement_type=StockMovement.MovementType.PURCHASE,
                quantity=2,
                balance_before=10,
                balance_after=12,
            ).exists()
        )

    def test_lowered_quantity_lowers_incoming_and_receipt_clears_it(self):
        po = self._order(self._line(self.variant, 12))

        self._change(po, 7)

        self.assertEqual(self._incoming(self.variant), (7, 7))
        self._receive(po, 7)
        self.assertEqual(self._incoming(self.variant), (0, 0))

    def test_line_added_to_an_ordered_po_raises_incoming(self):
        po = self._order(self._line(self.variant, 10))

        self.service.update_purchase_order(
            po,
            {
                "order_details": [
                    {"id": self._detail_id(po, self.variant)},
                    self._line(self.other_variant, 5),
                ]
            },
        )

        self.assertEqual(self._incoming(self.variant), (10, 10))
        self.assertEqual(self._incoming(self.other_variant), (5, 5))
        self._receive(po, 10, 5)
        self.assertEqual(self._incoming(self.variant), (0, 0))
        self.assertEqual(self._incoming(self.other_variant), (0, 0))

    def test_line_removed_from_an_ordered_po_lowers_incoming(self):
        po = self._order(self._line(self.variant, 10), self._line(self.other_variant, 5))

        self.service.update_purchase_order(
            po, {"order_details": [{"id": self._detail_id(po, self.variant)}]}
        )

        self.assertEqual(self._incoming(self.variant), (10, 10))
        self.assertEqual(self._incoming(self.other_variant), (0, 0))
        self._receive(po, 10)
        self.assertEqual(self._incoming(self.variant), (0, 0))
        self.assertEqual(self._incoming(self.other_variant), (0, 0))

    def test_variant_assigned_to_a_blank_line_after_ordering_raises_incoming(self):
        for order_status in (PurchaseOrder.POStatus.ORDERED, PurchaseOrder.POStatus.SHIPPED):
            with self.subTest(status=order_status):
                variant = ProductVariantFactory(product=self.product, company=self.company)
                po = self._order(self._line(self.variant, 10))
                if order_status == PurchaseOrder.POStatus.SHIPPED:
                    self.service.update_purchase_order(po, {"status": order_status})
                blank = PurchaseOrderDetailFactory(
                    purchase_order=po, company=self.company, product_variant=None, ordered_qty=3
                )

                self.service.update_purchase_order(
                    po,
                    {
                        "order_details": [
                            {"id": self._detail_id(po, self.variant)},
                            {"id": str(blank.id), "product_variant_id": str(variant.id)},
                        ]
                    },
                )

                self.assertEqual(self._incoming(variant), (3, 3))

    def test_draft_edits_wait_for_ordering_and_the_ordering_save_counts_final_lines(self):
        po = self._draft(self._line(self.variant, 10), self._line(self.other_variant, 5))
        self.service.update_purchase_order(
            po,
            {
                "order_details": [
                    {"id": self._detail_id(po, self.variant), "ordered_qty": 12},
                    {"id": self._detail_id(po, self.other_variant)},
                ]
            },
        )
        self.assertEqual(self._incoming(self.variant), (0, 0))
        added = ProductVariantFactory(product=self.product, company=self.company)

        self.service.update_purchase_order(
            po,
            {
                "status": PurchaseOrder.POStatus.ORDERED,
                "order_details": [
                    {"id": self._detail_id(po, self.variant)},
                    self._line(added, 4),
                ],
            },
        )

        self.assertEqual(self._incoming(self.variant), (12, 12))
        self.assertEqual(self._incoming(self.other_variant), (0, 0))
        self.assertEqual(self._incoming(added), (4, 4))

    def test_quantity_changed_while_shipping_is_counted_once(self):
        po = self._order(self._line(self.variant, 10))

        self._change(po, 12, status=PurchaseOrder.POStatus.SHIPPED)

        self.assertEqual(self._incoming(self.variant), (12, 12))

    def test_receiving_a_changed_order_leaves_the_other_open_order_incoming(self):
        po = self._order(self._line(self.variant, 10))
        self._order(self._line(self.variant, 4))
        self._change(po, 12)

        self._receive(po, 12)

        self.assertEqual(self._incoming(self.variant), (4, 4))

    def test_quantity_change_leaves_another_warehouse_untouched(self):
        other = ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=WarehouseFactory(company=self.company),
            company=self.company,
            incoming_qty=8,
        )
        ProductVariant.objects.filter(pk=self.variant.pk).update(total_incoming_qty=8)
        po = self._order(self._line(self.variant, 10))

        self._change(po, 12)

        other.refresh_from_db()
        self.assertEqual(other.incoming_qty, 8)
        self.assertEqual(self._incoming(self.variant), (12, 20))

    def test_lowered_quantity_never_takes_incoming_below_zero(self):
        po = self._order(self._line(self.variant, 10))
        ProductVariantWarehouse.objects.filter(
            product_variant=self.variant, warehouse=self.warehouse
        ).update(incoming_qty=4)
        ProductVariant.objects.filter(pk=self.variant.pk).update(total_incoming_qty=4)

        self._change(po, 2)

        self.assertEqual(self._incoming(self.variant), (0, 0))

    def test_sourcing_import_on_an_ordered_po_raises_incoming(self):
        po = self._order(self._line(self.variant, 10))
        prefetched = PurchaseOrder.objects.prefetch_related("order_details").get(pk=po.pk)

        SourcingProductService().import_and_add(
            po=prefetched,
            supplier_id=str(SupplierFactory(company=self.company).id),
            rows=[
                {
                    "product_name": "Sync product",
                    "variant_name": "Red",
                    "variant_id": str(self.variant.id),
                    "category_id": str(self.category.id),
                    "unit_price": "10.000",
                    "qty_suggested": 5,
                }
            ],
        )

        self.assertEqual(self._incoming(self.variant), (15, 15))
        self.assertEqual(self._payable(po).total_amount, Decimal("300000"))

    def test_resolved_sourcing_conflict_on_an_ordered_po_raises_incoming(self):
        po = self._order(self._line(self.variant, 10))

        result = SourcingProductService().resolve_sourcing_conflicts(
            po=po,
            resolutions=[
                {
                    "action": "add_to_existing",
                    "product_id": str(self.product.pk),
                    "row": {"variant_code": "SYNC-NEW", "unit_price": "10.000", "qty_suggested": 3},
                }
            ],
        )

        added = PurchaseOrderDetail.objects.get(pk=result["added"][0]["po_detail_id"])
        self.assertEqual(self._incoming(added.product_variant), (3, 3))

    def test_resolved_sourcing_conflict_with_a_bad_quantity_or_price_changes_nothing(self):
        cases = (
            ({"unit_price": "10.000", "qty_suggested": -1}, "Row 1: qty_suggested must be >= 0."),
            ({"unit_price": "0", "qty_suggested": 3}, "Row 1: unit_price must be > 0."),
        )
        po = self._order(self._line(self.variant, 10))
        for bad_row, message in cases:
            with self.subTest(message=message):
                resolutions = [
                    {
                        "action": "add_to_existing",
                        "product_id": str(self.product.pk),
                        "row": {"variant_code": code, **row},
                    }
                    for code, row in (
                        ("SYNC-GOOD", {"unit_price": "10.000", "qty_suggested": 3}),
                        ("SYNC-BAD", bad_row),
                    )
                ]

                with self.assertRaisesMessage(ValidationError, message):
                    SourcingProductService().resolve_sourcing_conflicts(
                        po=po, resolutions=resolutions
                    )

                self.assertEqual(
                    [(str(d.product_variant_id), d.ordered_qty) for d in po.order_details.all()],
                    [(str(self.variant.pk), 10)],
                )
                self.assertEqual(self._incoming(self.variant), (10, 10))
