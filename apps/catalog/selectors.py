from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from django.core.exceptions import ValidationError
from django.db.models import QuerySet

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
    Without `business_entity_id` the whole company is searched, mirrored products left out.
    `active_only` leaves inactive matches out, but they still count towards ambiguity."""
    variants = ProductVariant.objects.filter(
        company_id=company_id, sku_variant_code__in=skus
    ).select_related("product")
    if business_entity_id:
        variants = variants.filter(product__business_entity_id=business_entity_id)
    else:
        variants = variants.filter(mirror_of__isnull=True)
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
    """Products by SKU code across the company, plus the codes held more than once.
    Mirrored products are left out."""
    return _split_ambiguous(
        Product.objects.filter(company_id=company_id, sku_code__in=skus, mirror_of__isnull=True),
        lambda p: p.sku_code,
        lambda p: getattr(p, "business_entity_id"),
        preferred_entity_id,
    )


def mirror_sku_codes(company_id: object, skus: Iterable[str]) -> set[str]:
    """The codes among `skus` held by a mirrored product's variant."""
    return set(
        ProductVariant.objects.filter(
            company_id=company_id, sku_variant_code__in=skus, mirror_of__isnull=False
        ).values_list("sku_variant_code", flat=True)
    )


def mirror_variants(company_id: object, variant_ids: Iterable[object]) -> QuerySet[ProductVariant]:
    """The mirrored variants among `variant_ids`."""
    return ProductVariant.objects.filter(
        company_id=company_id, pk__in=variant_ids, mirror_of__isnull=False
    )


def refuse_mirror_variants(company_id: object, variant_ids: Iterable[object]) -> None:
    """A mirrored product holds no stock: stock changes and purchases are refused."""
    code = (
        mirror_variants(company_id, variant_ids).values_list("sku_variant_code", flat=True).first()
    )
    if code is not None:
        raise ValidationError(
            f"'{code}' belongs to a mirrored product, which takes no stock changes "
            "or purchases. Use the source product."
        )


def check_purchase_variants(
    company_id: object, variant_ids: Iterable[object], buying_entity_id: object
) -> None:
    """Purchase lines take no mirror, and a mirrored source is bought by its own entity only.
    Locks the variants' products until the transaction ends."""
    ids = list(variant_ids)
    # Waits out a role swap, so the mirror state read below is the settled one.
    products = ProductVariant.objects.filter(company_id=company_id, pk__in=ids).values("product")
    list(
        Product.objects.select_for_update(no_key=True)
        .filter(pk__in=products)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    refuse_mirror_variants(company_id, ids)
    code = (
        ProductVariant.objects.filter(
            company_id=company_id, pk__in=ids, product__mirrors__isnull=False
        )
        .exclude(product__business_entity_id=buying_entity_id)
        .values_list("sku_variant_code", flat=True)
        .first()
    )
    if code is not None:
        raise ValidationError(
            f"'{code}' has mirrored products: only its own business entity can buy it."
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
