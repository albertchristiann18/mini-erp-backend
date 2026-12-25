from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from apps.catalog.models import Product, ProductVariant

T = TypeVar("T", Product, ProductVariant)

MORE_THAN_ONE_ENTITY = "more than one business entity"


def variants_by_sku(
    company_id: object,
    skus: Iterable[str],
    *,
    business_entity_id: object = None,
    preferred_entity_id: object = None,
    active_only: bool = False,
) -> tuple[dict[str, ProductVariant], set[str]]:
    """Variants by SKU code, plus the codes held more than once (left out of the map).
    Without `business_entity_id` the whole company is searched.
    `active_only` leaves inactive matches out, but they still count towards ambiguity."""
    variants = ProductVariant.objects.filter(
        company_id=company_id, sku_variant_code__in=skus
    ).select_related("product")
    if business_entity_id:
        variants = variants.filter(product__business_entity_id=business_entity_id)
    matches, ambiguous = _split_ambiguous(
        variants,
        lambda v: v.sku_variant_code,
        lambda v: getattr(v.product, "business_entity_id"),
        preferred_entity_id,
    )
    if active_only:
        matches = {code: variant for code, variant in matches.items() if variant.is_active}
    return matches, ambiguous


def products_by_sku(
    company_id: object, skus: Iterable[str], *, preferred_entity_id: object = None
) -> tuple[dict[str, Product], set[str]]:
    """Products by SKU code across the company, plus the codes held more than once."""
    return _split_ambiguous(
        Product.objects.filter(company_id=company_id, sku_code__in=skus),
        lambda p: p.sku_code,
        lambda p: getattr(p, "business_entity_id"),
        preferred_entity_id,
    )


def _split_ambiguous(
    rows: Iterable[T],
    code_of: Callable[[T], str],
    entity_of: Callable[[T], Any],
    preferred_entity_id: object,
) -> tuple[dict[str, T], set[str]]:
    found: defaultdict[str, list[T]] = defaultdict(list)
    for row in rows:
        found[code_of(row)].append(row)
    matches: dict[str, T] = {}
    ambiguous: set[str] = set()
    for code, group in found.items():
        preferred = [
            r for r in group if preferred_entity_id and entity_of(r) == preferred_entity_id
        ]
        group = preferred or group
        if len(group) == 1:
            matches[code] = group[0]
        else:
            ambiguous.add(code)
    return matches, ambiguous
