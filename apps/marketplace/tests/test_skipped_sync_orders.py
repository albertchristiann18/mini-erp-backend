from datetime import datetime
from decimal import Decimal
from io import BytesIO
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.services.period_service import COMPANY_TZ
from apps.finance.services.shopee_order_upload_service import upload_orders
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.models import SkippedSyncOrder
from apps.marketplace.shopee.order_sync import ShopeeOrderSyncer
from apps.marketplace.shopee.tests.factories import ShopeeShopFactory, ShopeeWebhookLogFactory
from apps.marketplace.shopee.webhook_handler import WebhookProcessor
from apps.marketplace.tests.factories import MarketplaceConnectionFactory, SkippedSyncOrderFactory
from apps.marketplace.tiktok.order_sync import TikTokOrderSyncer
from apps.marketplace.tiktok.tests.factories import TikTokShopFactory
from apps.sales.models import SalesOrder
from apps.sales.tests.factories import SalesOrderFactory
from core.factories import CompanyFactory, WarehouseFactory

ORDER_SN = "SYNC-0001"
CLIENT = "apps.marketplace.shopee.order_sync.ShopeeClient"
SERVICE_LOGGER = "apps.marketplace.services.skipped_sync_order_service"


class SyncChannelTestCase(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.shop = ShopeeShopFactory(company=self.company, default_warehouse=self.warehouse)
        self.tiktok_shop = TikTokShopFactory(company=self.company, warehouse=self.warehouse)

    def _stocked_variant(self, entity: object) -> str:
        product = ProductFactory(
            company=self.company, category__company=self.company, business_entity=entity
        )
        variant = ProductVariantFactory(
            product=product, company=self.company, total_available_qty=10
        )
        variant.refresh_from_db()
        ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=variant,
            physical_qty=10,
        )
        ProductCogsFactory(
            company=self.company,
            warehouse=self.warehouse,
            product_variant=variant,
            original_qty=10,
            remaining_qty=10,
        )
        return variant.sku_variant_code

    def _shopee_order(self, sku: str, order_sn: str = ORDER_SN) -> dict:
        return {
            "order_sn": order_sn,
            "order_status": "UNPAID",
            "create_time": int(datetime(2026, 4, 2, 10, 0, 37, tzinfo=COMPANY_TZ).timestamp()),
            "item_list": [
                {
                    "model_sku": sku,
                    "model_original_price": 59500,
                    "model_quantity_purchased": 2,
                }
            ],
        }

    def _upload_file(self, sku: str, status: str, paid: str) -> SimpleUploadedFile:
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet.append(
            [
                "No. Pesanan",
                "Status Pesanan",
                "Waktu Pesanan Dibuat",
                "Waktu Pembayaran Dilakukan",
                "Waktu Pesanan Selesai",
                "SKU Induk",
                "Nomor Referensi SKU",
                "Jumlah",
                "Subtotal Pesanan",
                "Harga Setelah Diskon",
            ]
        )
        sheet.append(
            [ORDER_SN, status, "2026-04-02 10:00", paid, "", "", sku, "2", "119.000", "59.500"]
        )
        data = BytesIO()
        workbook.save(data)
        return SimpleUploadedFile("orders.xlsx", data.getvalue())


class SkippedSyncOrderTest(SyncChannelTestCase):
    @patch(CLIENT)
    def test_shop_without_a_channel_marks_the_order_and_keeps_going(
        self, client: MagicMock
    ) -> None:
        client.return_value.get_order_list.return_value = {
            "order_list": [{"order_sn": "A"}, {"order_sn": "B"}]
        }
        client.return_value.get_order_detail.return_value = {
            "order_list": [self._shopee_order("x", "A"), self._shopee_order("x", "B")]
        }

        with self.assertLogs(SERVICE_LOGGER, "ERROR"):
            count = ShopeeOrderSyncer(self.shop).sync_recent_orders()

        self.assertEqual(count, 0)
        self.assertFalse(SalesOrder.objects.exists())
        self.assertCountEqual(
            SkippedSyncOrder.objects.values_list(
                "company_id", "platform", "shop_id", "marketplace_order_id"
            ),
            [(self.company.id, "SHOPEE", str(self.shop.shop_id), sn) for sn in ("A", "B")],
        )

    @patch(CLIENT)
    def test_webhook_keeps_the_mark_and_a_repeat_does_not_add_another(
        self, client: MagicMock
    ) -> None:
        client.return_value.get_order_detail.return_value = {
            "order_list": [self._shopee_order("x")]
        }
        for _ in range(2):
            log = ShopeeWebhookLogFactory(shop_id=self.shop.shop_id, payload={"ordersn": ORDER_SN})
            WebhookProcessor().process(log)
            log.refresh_from_db()
            self.assertTrue(log.processed)

        self.assertEqual(SkippedSyncOrder.objects.get().marketplace_order_id, ORDER_SN)

    @patch(CLIENT)
    def test_channel_of_the_wrong_platform_or_company_is_not_used(self, client: MagicMock) -> None:
        client.return_value.get_order_detail.return_value = {
            "order_list": [self._shopee_order("x")]
        }
        channel = MarketplaceConnectionFactory(
            company=self.company, platform="MANUAL", shopee_shop=self.shop
        )
        self.assertIsNone(ShopeeOrderSyncer(self.shop).sync_order_by_sn(ORDER_SN))

        channel.delete()
        MarketplaceConnectionFactory(company=CompanyFactory(), shopee_shop=self.shop)
        self.assertIsNone(ShopeeOrderSyncer(self.shop).sync_order_by_sn(ORDER_SN))
        self.assertFalse(SalesOrder.objects.exists())

    @patch(CLIENT)
    def test_sync_after_linking_saves_one_order_on_the_channel_and_clears_the_mark(
        self, client: MagicMock
    ) -> None:
        channel = MarketplaceConnectionFactory(
            company=self.company, shopee_shop=self.shop, is_active=False
        )
        sku = self._stocked_variant(channel.business_entity)
        client.return_value.get_order_detail.return_value = {
            "order_list": [self._shopee_order(sku)]
        }
        SkippedSyncOrderFactory(company=self.company, marketplace_order_id=ORDER_SN)

        for _ in range(2):
            ShopeeOrderSyncer(self.shop).sync_order_by_sn(ORDER_SN)

        order = SalesOrder.objects.get()
        self.assertEqual(order.sales_channel, channel)
        self.assertEqual(order.marketplace_order_number, ORDER_SN)
        self.assertFalse(SkippedSyncOrder.objects.exists())

    def test_tiktok_shop_without_a_channel_marks_the_order(self) -> None:
        with self.assertLogs(SERVICE_LOGGER, "ERROR"):
            result = TikTokOrderSyncer(self.tiktok_shop).upsert_order({"order_id": "TT-1"})

        self.assertIsNone(result)
        self.assertFalse(SalesOrder.objects.exists())
        self.assertEqual(
            SkippedSyncOrder.objects.values_list("platform", "shop_id").get(),
            ("TIKTOK", self.tiktok_shop.shop_id),
        )

    def test_tiktok_sync_saves_the_order_on_the_channel_and_clears_the_mark(self) -> None:
        channel = MarketplaceConnectionFactory(
            company=self.company, platform="TIKTOK", tiktok_shop=self.tiktok_shop
        )
        sku = self._stocked_variant(channel.business_entity)
        SkippedSyncOrderFactory(
            company=self.company, platform="TIKTOK", marketplace_order_id="TT-1"
        )
        data = {"order_id": "TT-1", "line_items": [{"seller_sku": sku, "sale_price": 1000}]}

        for _ in range(2):
            TikTokOrderSyncer(self.tiktok_shop).upsert_order(data)

        self.assertEqual(SalesOrder.objects.get().sales_channel, channel)
        self.assertFalse(SkippedSyncOrder.objects.exists())


class SyncThenUploadTest(SyncChannelTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.channel = MarketplaceConnectionFactory(
            company=self.company, shopee_shop=self.shop, default_warehouse=self.warehouse
        )
        self.sku = self._stocked_variant(self.channel.business_entity)
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
        )

    @patch(CLIENT)
    def test_uploading_a_synced_unpaid_order_leaves_one_order(self, client: MagicMock) -> None:
        client.return_value.get_order_detail.return_value = {
            "order_list": [self._shopee_order(self.sku)]
        }
        ShopeeOrderSyncer(self.shop).sync_order_by_sn(ORDER_SN)

        upload_orders(
            self.company,
            str(self.channel.id),
            self._upload_file(self.sku, "Perlu Dikirim", "2026-04-02 11:00"),
        )

        order = SalesOrder.objects.get()
        self.assertEqual(order.status, SalesOrder.OrderStatus.CONFIRMED)
        self.assertEqual(order.items.get().selling_price, Decimal("59500"))

    @patch(CLIENT)
    def test_syncing_an_uploaded_order_leaves_one_order_that_can_be_uploaded_again(
        self, client: MagicMock
    ) -> None:
        client.return_value.get_order_detail.return_value = {
            "order_list": [{**self._shopee_order(self.sku), "order_status": "CANCELLED"}]
        }

        def upload() -> None:
            result = upload_orders(
                self.company,
                str(self.channel.id),
                self._upload_file(self.sku, "Belum Bayar", ""),
            )
            self.assertEqual(result["skipped"], [])

        upload()
        ShopeeOrderSyncer(self.shop).sync_order_by_sn(ORDER_SN)
        upload()

        self.assertEqual(SalesOrder.objects.get().status, SalesOrder.OrderStatus.PENDING)

    @patch(CLIENT)
    def test_shop_without_a_channel_leaves_an_uploaded_order_alone_and_clears_its_mark(
        self, client: MagicMock
    ) -> None:
        client.return_value.get_order_detail.return_value = {
            "order_list": [{**self._shopee_order(self.sku), "order_status": "CANCELLED"}]
        }
        upload_orders(
            self.company,
            str(self.channel.id),
            self._upload_file(self.sku, "Belum Bayar", ""),
        )
        before = SalesOrder.objects.values().get()
        unlinked = ShopeeShopFactory(company=self.company, default_warehouse=self.warehouse)
        # Created after the upload, which clears marks itself.
        SkippedSyncOrderFactory(company=self.company, marketplace_order_id=ORDER_SN)

        with self.assertNoLogs(SERVICE_LOGGER, "ERROR"):
            result = ShopeeOrderSyncer(unlinked).sync_order_by_sn(ORDER_SN)

        self.assertIsNone(result)
        self.assertEqual(SalesOrder.objects.values().get(), before)
        self.assertFalse(SkippedSyncOrder.objects.exists())

    @patch(CLIENT)
    def test_same_number_in_another_company_or_platform_is_still_marked(
        self, client: MagicMock
    ) -> None:
        client.return_value.get_order_detail.return_value = {
            "order_list": [self._shopee_order(self.sku)]
        }
        unlinked = ShopeeShopFactory(company=self.company, default_warehouse=self.warehouse)
        other = CompanyFactory()

        for company, platform in ((other, "SHOPEE"), (self.company, "TIKTOK")):
            with self.subTest(platform=platform):
                SalesOrderFactory(
                    company=company,
                    sales_channel=MarketplaceConnectionFactory(company=company, platform=platform),
                    marketplace_order_number=ORDER_SN,
                )

                ShopeeOrderSyncer(unlinked).sync_order_by_sn(ORDER_SN)

                self.assertEqual(SkippedSyncOrder.objects.get().marketplace_order_id, ORDER_SN)
                SalesOrder.objects.all().delete()
                SkippedSyncOrder.objects.all().delete()

    def test_upload_clears_the_mark_of_a_saved_order(self) -> None:
        SkippedSyncOrderFactory(company=self.company, marketplace_order_id=ORDER_SN)
        other = SkippedSyncOrderFactory(company=self.company)

        upload_orders(
            self.company,
            str(self.channel.id),
            self._upload_file(self.sku, "Belum Bayar", ""),
        )

        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(list(SkippedSyncOrder.objects.all()), [other])

    def test_upload_keeps_the_mark_of_a_skipped_order(self) -> None:
        mark = SkippedSyncOrderFactory(company=self.company, marketplace_order_id=ORDER_SN)

        result = upload_orders(
            self.company,
            str(self.channel.id),
            self._upload_file(self.sku, "Misterius", ""),
        )

        self.assertEqual(result["skipped"][0]["order_number"], ORDER_SN)
        self.assertEqual(list(SkippedSyncOrder.objects.all()), [mark])

    def test_upload_keeps_the_mark_of_a_held_order(self) -> None:
        mark = SkippedSyncOrderFactory(company=self.company, marketplace_order_id=ORDER_SN)

        upload_orders(
            self.company,
            str(self.channel.id),
            self._upload_file("UNKNOWN-SKU", "Belum Bayar", ""),
        )

        self.assertFalse(SalesOrder.objects.exists())
        self.assertEqual(list(SkippedSyncOrder.objects.all()), [mark])
