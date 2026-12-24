import logging
from collections.abc import Iterable

from django.db.models import Q

from apps.marketplace.models import SkippedSyncOrder
from apps.sales.models import SalesOrder
from core.models import Company

logger = logging.getLogger(__name__)


def mark_skipped_sync_order(
    company: Company, platform: str, shop_id: object, marketplace_order_id: str
) -> None:
    """Record an order a shop without a sales channel cannot save, unless the ERP has it."""
    # A Data Pesanan upload stores only the order number.
    if SalesOrder.objects.filter(
        Q(marketplace_order_id=marketplace_order_id)
        | Q(marketplace_order_number=marketplace_order_id),
        company=company,
        sales_channel__platform=platform,
    ).exists():
        clear_skipped_sync_orders(company, platform, [marketplace_order_id])
        return

    logger.error(
        f"Order {marketplace_order_id} skipped: {platform} shop {shop_id} has no sales channel"
    )
    SkippedSyncOrder.objects.update_or_create(
        company=company,
        platform=platform,
        shop_id=str(shop_id),
        marketplace_order_id=marketplace_order_id,
        defaults={"reason": "Shop has no usable sales channel"},
    )


def clear_skipped_sync_orders(
    company: Company, platform: str, marketplace_order_ids: Iterable[str]
) -> None:
    SkippedSyncOrder.objects.filter(
        company=company, platform=platform, marketplace_order_id__in=marketplace_order_ids
    ).delete()
