from apps.marketplace.models import BusinessEntity
from core.models import Company
from core.selectors import get_or_not_found


def get_company_entity(company: Company, entity_id: object) -> BusinessEntity:
    """The company's BusinessEntity, else 404 (unknown, other company, or malformed id)."""
    return get_or_not_found(
        BusinessEntity.objects.all(), "Business entity not found", id=entity_id, company=company
    )
