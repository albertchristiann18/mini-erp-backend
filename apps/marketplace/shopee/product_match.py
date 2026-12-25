import logging
from collections import defaultdict
from typing import Any

from django.utils import timezone

from apps.marketplace.shopee.client import ShopeeClient
from apps.marketplace.shopee.exceptions import ShopeeAPIError
from apps.marketplace.shopee.models import ShopeeShop, ShopeeSyncLog

logger = logging.getLogger(__name__)


class ShopeeProductMatchService:
    """
    Pulls all items from Shopee and writes shopee_item_id / shopee_model_id
    back into ProductVariantMarketplace by matching:
      - item_sku (SKU INDUK)  ->  single-variant items: match to ProductVariant.sku_variant_code
      - model_sku             ->  multi-variant items:  match to ProductVariant.sku_variant_code
    Only updates existing ProductVariantMarketplace records. Never creates new ones.
    Never raises — errors are returned in the result dict.
    """

    def match_products_for_shop(self, shop: ShopeeShop) -> dict[str, Any]:
        from apps.catalog.models import ProductVariantMarketplace
        from apps.catalog.selectors import variants_by_sku
        from apps.marketplace.models import MarketplaceConnection

        matched = 0
        skipped = 0
        errors: list[str] = []

        # Resolve marketplace and company
        connection = (
            MarketplaceConnection.objects.select_related("company")
            .filter(shopee_shop=shop, company=shop.company, is_active=True)
            .first()
        )
        if not connection:
            return {
                "matched": 0,
                "skipped": 0,
                "errors": ["No active MarketplaceConnection for this shop"],
            }

        marketplace = shop.marketplace
        if not marketplace:
            return {"matched": 0, "skipped": 0, "errors": ["ShopeeShop has no linked Marketplace"]}

        client = ShopeeClient(shop)

        # Step 1: paginate get_item_list to collect all item_ids
        item_ids: list[int] = []
        try:
            offset = 0
            page_size = 50
            while True:
                resp = client.get_item_list(offset=offset, page_size=page_size)
                batch = resp.get("item_id_list", [])
                item_ids.extend(batch)
                if not resp.get("has_next_page", False):
                    break
                offset += page_size
        except ShopeeAPIError as e:
            return {"matched": 0, "skipped": 0, "errors": [f"get_item_list failed: {e}"]}

        if not item_ids:
            return {"matched": 0, "skipped": 0, "errors": []}

        # Step 2: get_item_base_info in batches of 50
        items: list[dict[str, Any]] = []
        for i in range(0, len(item_ids), 50):
            batch = item_ids[i : i + 50]
            try:
                resp = client.get_item_base_info(batch)
                items.extend(resp.get("item_list", []))
            except ShopeeAPIError as e:
                errors.append(f"get_item_base_info batch {i}: {e}")
                continue

        # Step 3: collect the SKU of each model (model_id 0 for single-variant items)
        listings: list[tuple[int, int, str]] = []
        for item in items:
            item_id: int = item["item_id"]
            item_sku: str = item.get("item_sku", "").strip()

            try:
                # Get models for this item
                model_resp = client.get_model_list(item_id)
                models = [m for m in model_resp.get("model", []) if m.get("model_sku", "").strip()]
            except ShopeeAPIError as e:
                errors.append(f"get_model_list item {item_id}: {e}")
                skipped += 1
                continue

            if models:
                listings.extend(
                    (item_id, m.get("model_id", 0), m["model_sku"].strip()) for m in models
                )
            elif item_sku:
                listings.append((item_id, 0, item_sku))
            else:
                skipped += 1

        # Step 4: match each SKU -> sku_variant_code and write the Shopee ids
        variants, _ = variants_by_sku(
            connection.company.pk,
            {sku for _, _, sku in listings},
            business_entity_id=getattr(connection, "business_entity_id"),
        )
        rows_by_variant: defaultdict[str, list[ProductVariantMarketplace]] = defaultdict(list)
        for row in ProductVariantMarketplace.objects.filter(
            product_variant__in=variants.values(),
            marketplace=marketplace,
            product_variant__company=connection.company,
        ):
            rows_by_variant[str(getattr(row, "product_variant_id"))].append(row)

        changed: dict[str, ProductVariantMarketplace] = {}
        for item_id, model_id, sku in listings:
            variant = variants.get(sku)
            rows = rows_by_variant.get(str(variant.pk), []) if variant else []
            if not rows:
                skipped += 1
                continue
            for row in rows:
                row.shopee_item_id = item_id
                row.shopee_model_id = model_id
                changed[str(row.pk)] = row  # a later listing with the same SKU wins
            matched += len(rows)
        ProductVariantMarketplace.objects.bulk_update(
            changed.values(), ["shopee_item_id", "shopee_model_id"]
        )

        return {"matched": matched, "skipped": skipped, "errors": errors}

    def sync_all_active_shops_product_match(self) -> dict[str, Any]:
        shops = ShopeeShop.objects.filter(is_active=True)
        total_matched = 0
        total_shops = 0
        for shop in shops:
            total_shops += 1
            log = ShopeeSyncLog.objects.create(
                shop=shop,
                sync_type="product_match",
                status="running",
            )
            try:
                result = self.match_products_for_shop(shop)
                log.status = "success"
                log.records_synced = result["matched"]
                log.finished_at = timezone.now()
                log.save(update_fields=["status", "records_synced", "finished_at"])
                total_matched += result["matched"]
            except Exception as e:
                log.status = "failed"
                log.error_message = str(e)
                log.finished_at = timezone.now()
                log.save(update_fields=["status", "error_message", "finished_at"])
                logger.exception(
                    "sync_all_active_shops_product_match failed for shop %s", shop.shop_id
                )
        return {"shops": total_shops, "matched": total_matched}
