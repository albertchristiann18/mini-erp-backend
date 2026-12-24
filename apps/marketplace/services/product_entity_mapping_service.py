import logging
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import Product
from apps.marketplace.models import BusinessEntity, ProductBusinessEntity, ProductEntityConflict
from core.models import Company

logger = logging.getLogger(__name__)


@dataclass
class MappingCounts:
    assigned: int = 0
    already_assigned: int = 0
    conflicts: int = 0
    unmapped: int = 0
    skipped_resolved: int = 0


@transaction.atomic
def map_product_entities(company: Company) -> MappingCounts:
    """Map legacy brand links to Product.business_entity; safe to rerun. Links are kept."""
    links = ProductBusinessEntity.objects.filter(
        company=company, product__company=company, business_entity__company=company
    )
    products = list(
        Product.objects.select_for_update()
        .filter(company=company, id__in=links.values("product_id"))
        .order_by("pk")
    )

    brand_entities: dict[str, list[str]] = {}
    for brand_id, entity_id in BusinessEntity.objects.filter(
        company=company, brand__company=company
    ).values_list("brand_id", "id"):
        brand_entities.setdefault(str(brand_id), []).append(str(entity_id))
    candidates: dict[str, set[str]] = {}
    for product_id, brand_id in links.values_list("product_id", "business_entity_id"):
        candidates.setdefault(str(product_id), set()).update(brand_entities.get(str(brand_id), []))
    resolved_times = {
        str(product_id): resolved_at
        for product_id, resolved_at in ProductEntityConflict.objects.select_for_update()
        .filter(product__in=products)
        .values_list("product_id", "resolved_at")
    }

    now = timezone.now()
    counts = MappingCounts()
    to_assign: list[Product] = []
    to_record: list[ProductEntityConflict] = []
    for product in products:
        key = str(product.id)
        if resolved_times.get(key):
            counts.skipped_resolved += 1
            continue
        entity_ids = sorted(candidates.get(key, set()))
        if not entity_ids:
            counts.unmapped += 1
            continue
        direct = getattr(product, "business_entity_id")
        reason = None
        if direct is None:
            if len(entity_ids) == 1:
                setattr(product, "business_entity_id", entity_ids[0])
                product.udate = now
                to_assign.append(product)
                counts.assigned += 1
            else:
                reason = ProductEntityConflict.Reason.MULTIPLE_ENTITIES
        elif str(direct) in entity_ids:
            counts.already_assigned += 1
        else:
            reason = ProductEntityConflict.Reason.DIRECT_MISMATCH

        if reason:
            counts.conflicts += 1
            to_record.append(
                ProductEntityConflict(
                    company=company,
                    product=product,
                    candidate_entity_ids=entity_ids,
                    reason=reason,
                )
            )

    Product.objects.bulk_update(to_assign, ["business_entity", "udate"])
    ProductEntityConflict.objects.bulk_create(
        to_record,
        update_conflicts=True,
        unique_fields=["product"],
        update_fields=["candidate_entity_ids", "reason", "udate"],
    )
    # Open conflicts not found again in this run are stale; resolved ones are kept.
    ProductEntityConflict.objects.filter(company=company, resolved_at__isnull=True).exclude(
        product__in=[conflict.product for conflict in to_record]
    ).delete()
    logger.info(
        "Mapped product entities for company %s: assigned %s, already assigned %s, "
        "conflicts %s, unmapped %s, skipped resolved %s",
        company.pk,
        counts.assigned,
        counts.already_assigned,
        counts.conflicts,
        counts.unmapped,
        counts.skipped_resolved,
    )
    return counts
