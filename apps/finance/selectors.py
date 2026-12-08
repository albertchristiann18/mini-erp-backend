from django.db.models import QuerySet

from apps.finance.models import CashAccount
from apps.marketplace.selectors import get_company_entity
from core.models import Company
from core.selectors import get_or_not_found


def list_cash_accounts(company: Company, entity_id: str | None = None) -> QuerySet[CashAccount]:
    qs = CashAccount.objects.filter(company=company)
    if entity_id:
        qs = qs.filter(business_entity=get_company_entity(company, entity_id))
    return qs


def get_company_cash_account(company: Company, account_id: object) -> CashAccount:
    """The company's CashAccount, else 404 (unknown, other company, or malformed id)."""
    return get_or_not_found(
        CashAccount.objects.select_related("business_entity"),
        "Cash account not found",
        id=account_id,
        company=company,
    )
