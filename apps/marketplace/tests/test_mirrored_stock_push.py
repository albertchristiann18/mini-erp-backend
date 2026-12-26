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
