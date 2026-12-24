from datetime import UTC, datetime

from django.test import TestCase
from django.utils import timezone

from apps.catalog.services.product_service import ProductService
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.models import SalesOrder, SalesOrderItem
from apps.sales.services.sales_import_service import SalesImportService
from apps.sales.services.sales_service import SalesOrderService
from core.factories import CompanyFactory, WarehouseFactory
from core.parsers.import_sales_parser import ParsedSalesItem, ParsedSalesOrder


class OrderLineEntitySnapshotTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.old_entity = BusinessEntityFactory(company=self.company)
        self.new_entity = BusinessEntityFactory(company=self.company)
        self.product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=self.old_entity,
        )
        self.variant = ProductVariantFactory(product=self.product, company=self.company)
        ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=100,
        )
        ProductCogsFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            original_qty=100,
            remaining_qty=100,
            cogs_amount=50000,
        )
        self.shop_channel = MarketplaceConnectionFactory(company=self.company)

    def _manual_order(self, **extra: object) -> SalesOrder:
        return SalesOrderService().create_sales_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "order_date": timezone.now(),
                "sales_channel_id": self.shop_channel.pk,
                "items": [
                    {
                        "product_variant_id": str(self.variant.id),
                        "quantity": 2,
                        "selling_price": 100000,
                    }
                ],
                **extra,
            }
        )

    def _import_order(self) -> SalesOrder:
        item = ParsedSalesItem(
            sku_code=self.variant.sku_variant_code,
            quantity=2,
            selling_price=100000,
            line_total=200000,
        )
        parsed = ParsedSalesOrder(
            order_number="PKG-SNAP-1",
            status="PENDING",
            is_stock_affecting=False,
            order_date=datetime(2026, 1, 1, tzinfo=UTC),
            customer_name="Test Customer",
            courier_name="JNE",
            tracking_number="TRK001",
            subtotal=200000,
            net_revenue=200000,
            sheet_name="Sales Test 2026",
            items=[item],
        )
        SalesImportService().import_sales(
            company=self.company,
            warehouse=self.warehouse,
            variant_map={self.variant.sku_variant_code: str(self.variant.id)},
            parsed_orders=[parsed],
            channel_id=str(self.shop_channel.id),
        )
        return SalesOrder.objects.get(order_number="PKG-SNAP-1")

    def test_manual_order_line_carries_the_products_entity(self) -> None:
        so = self._manual_order()

        self.assertEqual(so.items.get().business_entity_id, self.old_entity.id)

    def test_imported_order_line_carries_the_products_entity(self) -> None:
        so = self._import_order()

        self.assertEqual(so.items.get().business_entity_id, self.old_entity.id)

    def test_order_line_of_a_product_without_entity_has_no_entity(self) -> None:
        self.product.business_entity = None
        self.product.save()

        so = self._manual_order()

        self.assertIsNone(so.items.get().business_entity_id)

    def test_moving_a_product_leaves_existing_order_lines_unchanged(self) -> None:
        imported = self._import_order()  # import wipes earlier company orders
        manual = self._manual_order(order_number="SO-SNAP-1")

        ProductService().move_to_business_entity(
            product_id=str(self.product.id),
            business_entity_id=str(self.new_entity.id),
            company_id=str(self.company.id),
        )

        self.assertEqual(manual.items.get().business_entity_id, self.old_entity.id)
        self.assertEqual(imported.items.get().business_entity_id, self.old_entity.id)
        later = self._manual_order(order_number="SO-SNAP-2")
        self.assertEqual(later.items.get().business_entity_id, self.new_entity.id)

    def test_order_can_be_booked_to_a_sales_channel(self) -> None:
        channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.old_entity, platform="MANUAL"
        )

        so = self._manual_order(sales_channel_id=channel.id)

        so.refresh_from_db()
        self.assertEqual(so.sales_channel_id, channel.id)
        self.assertEqual(SalesOrderItem.objects.filter(sales_order=so).count(), 1)

    def test_order_line_of_another_companys_variant_gets_no_entity(self) -> None:
        foreign_variant = ProductVariantFactory(
            product=ProductFactory(business_entity=BusinessEntityFactory())
        )

        so = SalesOrderService().create_sales_order(
            {
                "warehouse_id": str(self.warehouse.id),
                "company_id": str(self.company.id),
                "order_date": timezone.now(),
                "sales_channel_id": self.shop_channel.pk,
                "items": [
                    {
                        "product_variant_id": str(foreign_variant.id),
                        "quantity": 1,
                        "selling_price": 100000,
                    }
                ],
            }
        )

        self.assertIsNone(so.items.get().business_entity_id)
