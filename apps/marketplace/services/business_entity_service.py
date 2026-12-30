from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.marketplace.models import Brand, BusinessEntity, MarketplaceConnection
from apps.marketplace.selectors import get_company_brand
from core.models import Company

NAME_TAKEN = "A business entity with this name already exists."
CHANNEL_NAME_TAKEN = "A manual sales channel with this name already exists. Choose another name."
BRAND_INVALID = "Brand not found or inactive."
BRAND_LOCKED = "The brand cannot be changed after creation."
MANUAL_PLATFORM = "MANUAL"


def _check_name_free(company: Company, name: str) -> None:
    if BusinessEntity.objects.filter(company=company, name=name).exists():
        raise ValidationError({"name": [NAME_TAKEN]})
    if MarketplaceConnection.objects.filter(
        company=company, platform=MANUAL_PLATFORM, display_name=name
    ).exists():
        raise ValidationError({"name": [CHANNEL_NAME_TAKEN]})


def _get_active_brand(company: Company, brand_id: str) -> Brand:
    try:
        brand = get_company_brand(company, brand_id)
    except NotFound as err:
        raise ValidationError({"brand_id": [BRAND_INVALID]}) from err
    if not brand.is_active:
        raise ValidationError({"brand_id": [BRAND_INVALID]})
    return brand


def create_business_entity(company: Company, name: str, brand_id: str) -> BusinessEntity:
    """A new active entity together with its Manual sales channel."""
    brand = _get_active_brand(company, brand_id)
    _check_name_free(company, name)
    try:
        with transaction.atomic():
            entity = BusinessEntity.objects.create(company=company, name=name, brand=brand)
            MarketplaceConnection.objects.create(
                company=company,
                platform=MANUAL_PLATFORM,
                display_name=name,
                business_entity=entity,
            )
    except IntegrityError as err:
        # A concurrent write took the name after the check above.
        _check_name_free(company, name)
        err.add_note(f"creating business entity, company_id={company.id}")
        raise
    return entity


def update_business_entity(
    company: Company, entity_id: object, changes: dict[str, Any]
) -> BusinessEntity:
    """Rename and/or switch on or off; the entity's brand is fixed."""
    name = changes.get("name")
    try:
        with transaction.atomic():
            entity = (
                BusinessEntity.objects.select_for_update(of=("self",))
                .select_related("brand")
                .get(pk=entity_id, company=company)
            )
            if "brand_id" in changes and changes["brand_id"] != str(entity.brand.id):
                raise ValidationError({"brand_id": [BRAND_LOCKED]})
            if name is not None and name != entity.name:
                _check_name_free(company, name)
                # A channel the user renamed no longer matches and is left alone.
                MarketplaceConnection.objects.filter(
                    business_entity=entity, platform=MANUAL_PLATFORM, display_name=entity.name
                ).update(display_name=name, udate=timezone.now())
                entity.name = name
            entity.is_active = changes.get("is_active", entity.is_active)
            entity.save()
    except IntegrityError as err:
        if name is not None:
            _check_name_free(company, name)
        err.add_note(f"updating business entity, company_id={company.id} entity_id={entity_id}")
        raise
    return entity
