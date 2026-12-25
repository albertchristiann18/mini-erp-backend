from decimal import Decimal
from unittest.mock import MagicMock, call, patch

from django.test import TestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.inventory.models import Warehouse
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.marketplace.tiktok.client import TikTokAPIError
from apps.marketplace.tiktok.models import TikTokSyncLog
from apps.marketplace.tiktok.tests.factories import TikTokShopFactory
from apps.sales.models import SalesOrder
from apps.sales.tests.factories import SalesOrderFactory
from core.factories import CompanyFactory, WarehouseFactory
from core.models import Company


class TikTokOrderSyncTest(TestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.entity = BusinessEntityFactory(company=self.company)
        self.product = ProductFactory(company=self.company, business_entity=self.entity)
        self.variant = ProductVariantFactory(
            product=self.product,
            company=self.company,
            total_available_qty=100,
        )
        self.variant.refresh_from_db()
        self.pvw = ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=100,
        )
        self.cogs = ProductCogsFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            original_qty=100,
            remaining_qty=100,
            cogs_amount=50000,
        )
        self.shop = TikTokShopFactory(
            company=self.company,
            warehouse=self.warehouse,
        )
        self.channel = MarketplaceConnectionFactory(
            company=self.company,
            platform="TIKTOK",
            tiktok_shop=self.shop,
            business_entity=self.entity,
        )

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_order_upsert_creates_sales_order(self, MockClient):
        sku = self.variant.sku_variant_code
        mock_client = MockClient.return_value
        mock_client.get.return_value = {
            "order": {
                "order_id": "TT_ORDER_001",
                "status": "AWAITING_SHIPMENT",
                "shipping_provider": "JNE",
                "tracking_number": "TRK001",
                "shipping_fee": 10000,
                "recipient_address": {
                    "name": "John Doe",
                    "phone": "08123456789",
                    "full_address": "Jl. Test 123",
                    "city": "Jakarta",
                    "state": "DKI Jakarta",
                },
                "line_items": [
                    {
                        "seller_sku": sku,
                        "original_price": 100000,
                        "sale_price": 100000,
                        "quantity": 2,
                    }
                ],
            }
        }

        from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer

        syncer = TikTokOrderSyncer(self.shop)
        so = syncer.upsert_order(mock_client.get.return_value["order"])

        self.assertIsNotNone(so)
        self.assertEqual(so.marketplace_order_id, "TT_ORDER_001")
        self.assertEqual(so.customer_name, "John Doe")
        self.assertEqual(so.items.count(), 1)
        item = so.items.first()
        self.assertEqual(item.quantity, 2)
        self.assertEqual(item.selling_price, 100000)

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_order_upsert_skips_duplicate(self, MockClient):
        sku = self.variant.sku_variant_code
        order_data = {
            "order_id": "TT_ORDER_DUP",
            "status": "AWAITING_SHIPMENT",
            "shipping_provider": "",
            "tracking_number": "",
            "shipping_fee": 0,
            "recipient_address": {
                "name": "Jane",
                "phone": "081",
                "full_address": "Addr",
                "city": "City",
                "state": "State",
            },
            "line_items": [
                {
                    "seller_sku": sku,
                    "original_price": 100000,
                    "sale_price": 100000,
                    "quantity": 1,
                }
            ],
        }

        from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer

        syncer = TikTokOrderSyncer(self.shop)
        so1 = syncer.upsert_order(order_data)
        so2 = syncer.upsert_order(order_data)

        self.assertIsNotNone(so1)
        self.assertIsNotNone(so2)
        self.assertEqual(SalesOrder.objects.filter(marketplace_order_id="TT_ORDER_DUP").count(), 1)

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_order_known_only_by_its_number_is_reused(self, client_class: MagicMock) -> None:
        existing = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            sales_channel=self.channel,
            marketplace_order_number="TT_NUMBER_ONLY",
        )

        from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer

        synced = TikTokOrderSyncer(self.shop).upsert_order(
            {"order_id": "TT_NUMBER_ONLY", "status": "UNPAID"}
        )

        self.assertIsNotNone(synced)
        self.assertEqual(SalesOrder.objects.get().pk, existing.pk)

    def assert_local_stock_unchanged(self) -> None:
        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, Decimal("100"))
        self.assertEqual(self.pvw.checkout_qty, Decimal("0"))

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_order_search_reports_zero_after_rejection(self, client_class: MagicMock) -> None:
        from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer

        client_class.return_value.get.side_effect = TikTokAPIError("rejected", "Search rejected")

        self.assertEqual(TikTokOrderSyncer(self.shop).sync_orders(), 0)
        self.assertFalse(SalesOrder.objects.filter(company=self.company).exists())
        self.assert_local_stock_unchanged()

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_order_detail_rejection_does_not_stop_later_orders(
        self, client_class: MagicMock
    ) -> None:
        from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer

        get = client_class.return_value.get
        get.side_effect = [
            TikTokAPIError("rejected", "Detail rejected"),
            {
                "order": {
                    "order_id": "TT_DETAIL_OK",
                    "status": "UNPAID",
                    "line_items": [
                        {"seller_sku": self.variant.sku_variant_code, "quantity": 2},
                    ],
                },
            },
        ]

        synced = TikTokOrderSyncer(self.shop).sync_orders(["TT_DETAIL_REJECTED", "TT_DETAIL_OK"])

        self.assertEqual(synced, 1)
        self.assertEqual(
            get.call_args_list,
            [
                call("/api/orders/detail", params={"order_id": "TT_DETAIL_REJECTED"}),
                call("/api/orders/detail", params={"order_id": "TT_DETAIL_OK"}),
            ],
        )
        order = SalesOrder.objects.get(company=self.company)
        self.assertEqual(order.marketplace_order_id, "TT_DETAIL_OK")
        self.assertEqual(order.items.get().product_variant_id, self.variant.pk)
        self.assert_local_stock_unchanged()

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_order_search_keeps_mapped_items_and_defaults_unknown_status_to_pending(
        self, client_class: MagicMock
    ) -> None:
        from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer

        client_class.return_value.get.return_value = {
            "orders": [
                {
                    "order_id": "TT_MIXED_SKUS",
                    "status": "UNMAPPED_STATUS",
                    "line_items": [
                        {"seller_sku": "UNKNOWN_SKU"},
                        {"seller_sku": " "},
                        {"seller_sku": self.variant.sku_variant_code, "quantity": 3},
                    ],
                },
                {
                    "order_id": "TT_UNMAPPED_SKUS",
                    "line_items": [{"seller_sku": "UNKNOWN_SKU"}],
                },
            ],
        }

        self.assertEqual(TikTokOrderSyncer(self.shop).sync_orders(), 1)

        order = SalesOrder.objects.get(company=self.company)
        self.assertEqual(order.marketplace_order_id, "TT_MIXED_SKUS")
        self.assertEqual(order.status, SalesOrder.OrderStatus.PENDING)
        item = order.items.get()
        self.assertEqual(item.product_variant_id, self.variant.pk)
        self.assertEqual(item.quantity, Decimal("3"))
        self.assert_local_stock_unchanged()


class TestTikTokSyncService(TestCase):
    @patch("apps.marketplace.tiktok.stock_sync.TikTokClient")
    def test_stock_push_continues_after_rejected_update(self, client_class: MagicMock) -> None:
        from apps.marketplace.tiktok.stock_sync import TikTokStockSyncer

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse)
        entity = BusinessEntityFactory(company=company)
        MarketplaceConnectionFactory(
            company=company, platform="TIKTOK", tiktok_shop=shop, business_entity=entity
        )
        product = ProductFactory(company=company, business_entity=entity)
        variant_a = ProductVariantFactory(product=product)
        variant_b = ProductVariantFactory(product=product)
        stock_a = ProductVariantWarehouseFactory(
            product_variant=variant_a,
            company=company,
            warehouse=warehouse,
            physical_qty=Decimal("12"),
        )
        stock_b = ProductVariantWarehouseFactory(
            product_variant=variant_b,
            company=company,
            warehouse=warehouse,
            physical_qty=Decimal("7"),
        )
        post = client_class.return_value.post
        post.side_effect = [TikTokAPIError("rejected", "Stock update rejected"), {}]

        self.assertEqual(TikTokStockSyncer(shop).push_stock(), 1)
        self.assertCountEqual(
            post.call_args_list,
            [
                call(
                    "/api/products/stocks/update",
                    data={"sku": variant_a.sku_variant_code, "available_stock": 12},
                ),
                call(
                    "/api/products/stocks/update",
                    data={"sku": variant_b.sku_variant_code, "available_stock": 7},
                ),
            ],
        )
        stock_a.refresh_from_db()
        stock_b.refresh_from_db()
        self.assertEqual(stock_a.physical_qty, Decimal("12"))
        self.assertEqual(stock_b.physical_qty, Decimal("7"))

    def _shared_sku_stock(
        self, company: Company, warehouse: Warehouse, entity: BusinessEntity, qty: int
    ) -> None:
        variant = ProductVariantFactory(
            product=ProductFactory(company=company, business_entity=entity),
            sku_variant_code="SHARED",
        )
        ProductVariantWarehouseFactory(
            product_variant=variant, company=company, warehouse=warehouse, physical_qty=qty
        )

    @patch("apps.marketplace.tiktok.stock_sync.TikTokClient")
    def test_stock_push_sends_only_the_shop_entitys_quantity(self, client_class: MagicMock) -> None:
        from apps.marketplace.tiktok.stock_sync import TikTokStockSyncer

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse)
        channel = MarketplaceConnectionFactory(company=company, platform="TIKTOK", tiktok_shop=shop)
        self._shared_sku_stock(company, warehouse, channel.business_entity, 12)
        self._shared_sku_stock(company, warehouse, BusinessEntityFactory(company=company), 7)

        self.assertEqual(TikTokStockSyncer(shop).push_stock(), 1)

        client_class.return_value.post.assert_called_once_with(
            "/api/products/stocks/update", data={"sku": "SHARED", "available_stock": 12}
        )

    @patch("apps.marketplace.tiktok.stock_sync.TikTokClient")
    def test_stock_push_without_a_channel_sends_nothing(self, client_class: MagicMock) -> None:
        from apps.marketplace.tiktok.stock_sync import TikTokStockSyncer

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse)
        self._shared_sku_stock(company, warehouse, BusinessEntityFactory(company=company), 7)

        with self.assertLogs("apps.marketplace.tiktok.stock_sync", "WARNING"):
            self.assertEqual(TikTokStockSyncer(shop).push_stock(), 0)

        client_class.return_value.post.assert_not_called()

    def test_sync_orders_creates_sync_log(self):
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse, is_active=True)

        with patch(
            "apps.marketplace.tiktok.order_sync.TikTokOrderSyncer.sync_orders",
            return_value=2,
        ):
            from apps.marketplace.tiktok.order_sync import sync_all_active_shops_orders

            sync_all_active_shops_orders()

        log = TikTokSyncLog.objects.get(shop=shop, sync_type="orders")
        self.assertEqual(log.status, "success")
        self.assertEqual(log.orders_synced, 2)

    def test_sync_orders_filters_by_shop_id(self):
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop1 = TikTokShopFactory(company=company, warehouse=warehouse, is_active=True)
        TikTokShopFactory(company=company, warehouse=warehouse, is_active=True)

        with patch(
            "apps.marketplace.tiktok.order_sync.TikTokOrderSyncer.sync_orders",
            return_value=1,
        ):
            from apps.marketplace.tiktok.order_sync import sync_all_active_shops_orders

            sync_all_active_shops_orders(shop_id=shop1.shop_id)

        logs = TikTokSyncLog.objects.filter(sync_type="orders")
        self.assertEqual(logs.count(), 1)
        self.assertEqual(logs.first().shop, shop1)

    def test_sync_orders_logs_error_on_exception(self):
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse, is_active=True)

        with patch(
            "apps.marketplace.tiktok.order_sync.TikTokOrderSyncer.sync_orders",
            side_effect=Exception("fail"),
        ):
            from apps.marketplace.tiktok.order_sync import sync_all_active_shops_orders

            sync_all_active_shops_orders()

        log = TikTokSyncLog.objects.get(shop=shop, sync_type="orders")
        self.assertEqual(log.status, "error")
        self.assertEqual(log.message, "fail")

    def test_sync_stock_creates_sync_log(self):
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse, is_active=True)

        with patch(
            "apps.marketplace.tiktok.stock_sync.TikTokStockSyncer.push_stock",
            return_value=4,
        ):
            from apps.marketplace.tiktok.stock_sync import sync_all_active_shops_stock

            sync_all_active_shops_stock()

        log = TikTokSyncLog.objects.get(shop=shop, sync_type="stock")
        self.assertEqual(log.status, "success")
        self.assertEqual(log.orders_synced, 4)

    def test_sync_stock_logs_error_on_exception(self):
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        shop = TikTokShopFactory(company=company, warehouse=warehouse, is_active=True)

        with patch(
            "apps.marketplace.tiktok.stock_sync.TikTokStockSyncer.push_stock",
            side_effect=Exception("stock fail"),
        ):
            from apps.marketplace.tiktok.stock_sync import sync_all_active_shops_stock

            sync_all_active_shops_stock()

        log = TikTokSyncLog.objects.get(shop=shop, sync_type="stock")
        self.assertEqual(log.status, "error")
