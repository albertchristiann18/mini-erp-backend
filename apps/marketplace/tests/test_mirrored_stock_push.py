from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.catalog.models import Product, ProductVariant
from apps.catalog.tests.factories import (
    ProductFactory,
    ProductVariantFactory,
    ProductVariantMarketplaceFactory,
    create_mirror_of,
)
from apps.inventory.tests.factories import ProductVariantWarehouseFactory
from apps.marketplace.shopee.models import ShopeeShop
from apps.marketplace.shopee.product_push import ShopeeProductPushService
from apps.marketplace.shopee.stock_sync import ShopeeStockSyncService
from apps.marketplace.shopee.tests.factories import ShopeeShopFactory
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
    MarketplaceFactory,
)
from apps.marketplace.tiktok.stock_sync import TikTokStockSyncer
from apps.marketplace.tiktok.tests.factories import TikTokShopFactory
from apps.purchasing.models import PurchaseOrder
from apps.purchasing.services.purchasing_service import PurchaseOrderService
from apps.purchasing.tests.factories import PurchaseOrderDetailFactory, PurchaseOrderFactory
from core.factories import CompanyFactory, WarehouseFactory


class MirroredStockPushTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company, is_marketplace_visible=True)
        self.shop = TikTokShopFactory(company=self.company, warehouse=self.warehouse)
        channel = MarketplaceConnectionFactory(
            company=self.company, platform="TIKTOK", tiktok_shop=self.shop
        )
        product = ProductFactory(
            company=self.company,
            category__company=self.company,
            business_entity=BusinessEntityFactory(company=self.company),
        )
        self.variant = ProductVariantFactory(
            product=product, sku_variant_code="SHIRT-S", total_available_qty=7
        )
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=12
        )
        self.copy = create_mirror_of(product, channel.business_entity).variants.get()

    @patch("apps.marketplace.tiktok.stock_sync.TikTokClient")
    def test_tiktok_push_sends_the_sources_stock_for_a_mirror(self, client: MagicMock) -> None:
        self.assertEqual(TikTokStockSyncer(self.shop).push_stock(), 1)

        client.return_value.post.assert_called_once_with(
            "/api/products/stocks/update", data={"sku": "SHIRT-S", "available_stock": 12}
        )

    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_shopee_sync_of_a_mirror_sends_the_sources_stock(self, client: MagicMock) -> None:
        shop = ShopeeShopFactory(company=self.company, marketplace=MarketplaceFactory())
        ProductVariantMarketplaceFactory(
            product_variant=self.copy,
            marketplace=shop.marketplace,
            company=self.company,
            shopee_item_id=1,
            shopee_model_id=2,
        )
        client.return_value.update_stock.return_value = {}

        ShopeeStockSyncService().sync_batch([str(self.copy.id)], shop)

        client.return_value.update_stock.assert_called_once_with(
            1, [{"model_id": 2, "normal_stock": 12}]
        )

    @patch("apps.marketplace.shopee.product_push.ShopeeClient")
    def test_shopee_product_push_of_a_mirror_sends_the_sources_stock(
        self, client: MagicMock
    ) -> None:
        shop = ShopeeShopFactory(company=self.company, marketplace=MarketplaceFactory())
        ProductVariantMarketplaceFactory(
            product_variant=self.copy, marketplace=shop.marketplace, company=self.company
        )
        mirror = Product.objects.select_related("category").get(pk=self.copy.product.pk)
        mirror.category.shopee_category_id = 111
        client.return_value.get_channel_list.return_value = {}
        client.return_value.add_item.return_value = {"item_id": 5}
        client.return_value.add_model.return_value = {}

        ShopeeProductPushService().push_product(mirror, shop)
        single = client.return_value.add_item.call_args.args[0]
        mirror.variant_options = [{"id": "size", "name": "Size", "order": 1, "values": []}]
        ProductVariant.objects.filter(pk=self.copy.pk).update(variant_values={"size": "S"})
        ShopeeProductPushService().push_product(mirror, shop)
        models = client.return_value.add_model.call_args.args[1]

        self.assertEqual(single["normal_stock"], 7)
        self.assertEqual([model["normal_stock"] for model in models], [7])

    def _shopee_shop(self, *variants: ProductVariant) -> ShopeeShop:
        shop = ShopeeShopFactory(company=self.company, marketplace=MarketplaceFactory())
        for model_id, variant in enumerate(variants, start=1):
            ProductVariantMarketplaceFactory(
                product_variant=variant,
                marketplace=shop.marketplace,
                company=self.company,
                shopee_item_id=model_id,
                shopee_model_id=model_id,
            )
        return shop

    def _stop(self) -> None:
        Product.objects.filter(pk=self.copy.product.pk).update(is_active=False)

    @patch("apps.marketplace.tiktok.stock_sync.TikTokClient")
    def test_tiktok_push_sends_zero_for_a_stopped_mirror(self, client: MagicMock) -> None:
        self._stop()

        TikTokStockSyncer(self.shop).push_stock()

        client.return_value.post.assert_called_once_with(
            "/api/products/stocks/update", data={"sku": "SHIRT-S", "available_stock": 0}
        )

    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_every_shopee_sync_sends_zero_for_a_stopped_mirror_only(
        self, client: MagicMock
    ) -> None:
        shop = self._shopee_shop(self.variant, self.copy)
        client.return_value.update_stock.return_value = {}
        self._stop()
        service = ShopeeStockSyncService()
        both = (self.variant, self.copy)

        for name, run in (
            ("single", lambda: [service.sync_single_variant(str(v.id), shop) for v in both]),
            ("batch", lambda: service.sync_batch([str(v.id) for v in both], shop)),
            ("all", lambda: service.sync_all_variants(shop)),
        ):
            with self.subTest(name):
                client.return_value.update_stock.reset_mock()
                run()
                sent = {
                    row["model_id"]: row["normal_stock"]
                    for call in client.return_value.update_stock.call_args_list
                    for row in call.args[1]
                }
                self.assertEqual(sent, {1: 12, 2: 0})

    @patch("apps.marketplace.shopee.product_push.ShopeeClient")
    def test_shopee_product_push_of_a_stopped_mirror_sends_zero(self, client: MagicMock) -> None:
        shop = self._shopee_shop(self.copy)
        self._stop()
        mirror = Product.objects.select_related("category").get(pk=self.copy.product.pk)
        mirror.category.shopee_category_id = 111
        client.return_value.get_channel_list.return_value = {}
        client.return_value.add_item.return_value = {"item_id": 5}

        ShopeeProductPushService().push_product(mirror, shop)

        self.assertEqual(client.return_value.add_item.call_args.args[0]["normal_stock"], 0)

    @patch("apps.marketplace.shopee.stock_sync.ShopeeClient")
    def test_a_receipt_on_the_source_pushes_the_mirrors_listing(self, client: MagicMock) -> None:
        shop = self._shopee_shop(self.copy)
        MarketplaceConnectionFactory(
            company=self.company, shopee_shop=shop, display_name="Shopee shop"
        )
        client.return_value.update_stock.return_value = {}

        po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            status=PurchaseOrder.POStatus.SHIPPED,
            buying_entity=self.variant.product.business_entity,
            total_ordered_qty=3,
        )
        detail = PurchaseOrderDetailFactory(
            company=self.company, purchase_order=po, product_variant=self.variant, ordered_qty=3
        )

        with self.captureOnCommitCallbacks(execute=True):
            PurchaseOrderService().update_purchase_order(
                po,
                {
                    "status": PurchaseOrder.POStatus.DELIVERED,
                    "order_details": [{"id": str(detail.pk), "received_qty": 3}],
                },
            )

        client.return_value.update_stock.assert_called_once_with(
            1, [{"model_id": 1, "normal_stock": 15}]
        )
