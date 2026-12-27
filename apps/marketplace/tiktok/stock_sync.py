import logging

from django.utils import timezone

from apps.catalog.models import ProductVariant
from apps.inventory.models import ProductVariantWarehouse
from apps.marketplace.selectors import get_tiktok_channel
from apps.marketplace.tiktok.client import TikTokAPIError, TikTokClient
from apps.marketplace.tiktok.models import TikTokShop, TikTokSyncLog

logger = logging.getLogger(__name__)


class TikTokStockSyncer:
    def __init__(self, shop: TikTokShop):
        self.shop = shop
        self.client = TikTokClient(shop)

    def push_stock(self, variant_ids: list | None = None) -> int:
        """Push current stock of the shop channel's business entity to TikTok."""
        if not self.shop.warehouse:
            logger.warning(f"Shop {self.shop.shop_id} has no warehouse configured")
            return 0

        channel = get_tiktok_channel(self.shop)
        if not channel:
            logger.warning(f"Shop {self.shop.shop_id} has no sales channel, stock not pushed")
            return 0

        variants = ProductVariant.objects.filter(
            product__business_entity_id=getattr(channel, "business_entity_id")
        ).select_related("product")
        if variant_ids:
            variants = variants.filter(id__in=variant_ids)
        # A mirrored variant has no stock row of its own: read its source's.
        stock_ids = {v: getattr(v, "mirror_of_id") or v.pk for v in variants}
        quantities = {
            str(variant_id): qty
            for variant_id, qty in ProductVariantWarehouse.objects.filter(
                warehouse=self.shop.warehouse, product_variant_id__in=stock_ids.values()
            ).values_list("product_variant_id", "physical_qty")
        }

        count = 0
        for variant, stock_id in stock_ids.items():
            sku = variant.sku_variant_code
            stopped = variant.is_stopped_mirror
            if not sku or not (stopped or str(stock_id) in quantities):
                continue
            try:
                self.client.post(
                    "/api/products/stocks/update",
                    data={
                        "sku": sku,
                        "available_stock": 0 if stopped else quantities[str(stock_id)],
                    },
                )
                count += 1
            except TikTokAPIError as e:
                logger.error(f"Failed to push stock for SKU {sku}: {e}")

        return count


def sync_all_active_shops_stock() -> dict[str, int]:
    """Push stock to TikTok for all active shops. Returns summary."""
    total_count = 0
    shops_processed = 0

    for shop in TikTokShop.objects.filter(is_active=True):
        log = TikTokSyncLog.objects.create(shop=shop, sync_type="stock", status="running")
        try:
            syncer = TikTokStockSyncer(shop)
            count = syncer.push_stock()
            log.status = "success"
            log.orders_synced = count
            shops_processed += 1
            total_count += count
        except Exception as e:
            log.status = "error"
            log.message = str(e)
        finally:
            log.finished_at = timezone.now()
            log.save()

    return {"shops": shops_processed, "synced": total_count}
