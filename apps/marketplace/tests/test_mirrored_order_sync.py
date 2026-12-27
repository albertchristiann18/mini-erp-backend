from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from apps.catalog.models import Product
from apps.inventory.models import ProductVariantWarehouse
from apps.inventory.tests.factories import create_mirrored_stock
from apps.marketplace.shopee.order_sync import ShopeeOrderSyncer
from apps.marketplace.shopee.tests.factories import ShopeeShopFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer
from apps.marketplace.tiktok.tests.factories import TikTokShopFactory
from apps.sales.models import SalesOrder
from core.factories import CompanyFactory, WarehouseFactory


class MirroredOrderSyncTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        seller = BusinessEntityFactory(company=self.company)
        self.stock, self.mirror = create_mirrored_stock(self.company, self.warehouse, seller)
        self.shopee = ShopeeShopFactory(company=self.company, default_warehouse=self.warehouse)
        MarketplaceConnectionFactory(
            company=self.company, business_entity=seller, shopee_shop=self.shopee
        )
        self.tiktok = TikTokShopFactory(company=self.company, warehouse=self.warehouse)
        MarketplaceConnectionFactory(
            company=self.company,
            business_entity=seller,
            platform="TIKTOK",
            tiktok_shop=self.tiktok,
            display_name="TikTok shop",
        )

    def _shopee_data(self, number: str, state: str, quantity: int = 1) -> dict:
        return {
            "order_sn": number,
            "order_status": state,
            "create_time": int(timezone.now().timestamp()),
            "item_list": [{"model_sku": "SHIRT-S", "model_quantity_purchased": quantity}],
        }

    def _shopee_order(self, number: str, state: str) -> SalesOrder:
        with patch("apps.marketplace.shopee.order_sync.ShopeeClient") as client:
            client.return_value.get_order_detail.return_value = {
                "order_list": [self._shopee_data(number, state)]
            }
            order = ShopeeOrderSyncer(self.shopee).sync_order_by_sn(number)
        assert order is not None
        order.refresh_from_db()
        return order

    def _physical_qty(self) -> int:
        return ProductVariantWarehouse.objects.get(pk=self.stock.pk).physical_qty

    def test_shopee_orders_take_the_sources_stock(self) -> None:
        confirmed = self._shopee_order("S-1", "READY_TO_SHIP")
        shipping = self._shopee_order("S-2", "SHIPPED")

        self.assertEqual((confirmed.status, shipping.status), ("CONFIRMED", "SHIPPING"))
        self.assertEqual(self._physical_qty(), 3)

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_tiktok_orders_take_the_sources_stock(self, _client: MagicMock) -> None:
        syncer = TikTokOrderSyncer(self.tiktok)
        statuses = []
        for number, state in (("T-1", "AWAITING_SHIPMENT"), ("T-2", "IN_TRANSIT")):
            order = syncer.upsert_order(
                {
                    "order_id": number,
                    "status": state,
                    "line_items": [{"seller_sku": "SHIRT-S", "quantity": 1}],
                }
            )
            assert order is not None
            order.refresh_from_db()
            statuses.append(order.status)

        self.assertEqual(statuses, ["CONFIRMED", "SHIPPING"])
        self.assertEqual(self._physical_qty(), 3)

    def test_a_paid_order_for_a_stopped_mirror_stays_pending(self) -> None:
        Product.objects.filter(pk=self.mirror.pk).update(is_active=False)

        with self.assertLogs("apps.sales.services.sales_service", "WARNING"):
            order = self._shopee_order("S-1", "READY_TO_SHIP")

        self.assertEqual(order.status, "PENDING")
        self.assertEqual(self._physical_qty(), 5)

    def _assert_refused_then_accepted(self, refused: str, accepted: str) -> None:
        statuses = dict(SalesOrder.objects.values_list("marketplace_order_id", "status"))
        self.assertEqual(statuses, {refused: "PENDING", accepted: "CONFIRMED"})
        self.assertEqual(self._physical_qty(), 4)

    @patch("apps.marketplace.shopee.order_sync.ShopeeClient")
    def test_a_refused_shopee_order_does_not_stop_the_run(self, client: MagicMock) -> None:
        client.return_value.get_order_list.return_value = {
            "order_list": [{"order_sn": "S-1"}, {"order_sn": "S-2"}],
            "more": False,
        }
        client.return_value.get_order_detail.return_value = {
            "order_list": [
                self._shopee_data("S-1", "SHIPPED", quantity=9),
                self._shopee_data("S-2", "READY_TO_SHIP"),
            ]
        }

        with self.assertLogs("apps.sales.services.sales_service", "WARNING"):
            self.assertEqual(ShopeeOrderSyncer(self.shopee).sync_recent_orders(), 2)

        self._assert_refused_then_accepted("S-1", "S-2")

    @patch("apps.marketplace.tiktok.order_sync.TikTokClient")
    def test_a_refused_tiktok_order_does_not_stop_the_run(self, client: MagicMock) -> None:
        client.return_value.get.return_value = {
            "orders": [
                {
                    "order_id": number,
                    "status": state,
                    "line_items": [{"seller_sku": "SHIRT-S", "quantity": quantity}],
                }
                for number, state, quantity in (
                    ("T-1", "IN_TRANSIT", 9),
                    ("T-2", "AWAITING_SHIPMENT", 1),
                )
            ]
        }

        with self.assertLogs("apps.sales.services.sales_service", "WARNING"):
            self.assertEqual(TikTokOrderSyncer(self.tiktok).sync_orders(), 2)

        self._assert_refused_then_accepted("T-1", "T-2")
