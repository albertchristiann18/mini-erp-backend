from apps.marketplace.models import Brand, BusinessEntity, MarketplaceConnection
from core.models import Company
from core.selectors import get_or_not_found


def get_company_entity(company: Company, entity_id: object) -> BusinessEntity:
    """The company's BusinessEntity, else 404 (unknown, other company, or malformed id)."""
    return get_or_not_found(
        BusinessEntity.objects.all(), "Business entity not found", id=entity_id, company=company
    )


def get_company_brand(company: Company, brand_id: object) -> Brand:
    """The company's Brand, else 404 (unknown, other company, or malformed id)."""
    return get_or_not_found(Brand.objects.all(), "Brand not found", id=brand_id, company=company)


def get_company_channel(company: Company, channel_id: object) -> MarketplaceConnection:
    """The company's sales channel, else 404 (unknown, other company, or malformed id)."""
    return get_or_not_found(
        MarketplaceConnection.objects.all(), "Channel not found", id=channel_id, company=company
    )
