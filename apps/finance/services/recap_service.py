from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.finance.models import RecapCategory, RecapTransaction, Subcategory
from apps.finance.selectors import _opening_balance, get_company_cash_account
from apps.finance.services.openings_service import require_openings
from apps.finance.services.period_service import assert_period_open, period_for
from apps.marketplace.models import MarketplaceConnection
from core.models import Company
from core.selectors import get_or_not_found

IN = RecapTransaction.Direction.IN
OUT = RecapTransaction.Direction.OUT
TRANSFER_FIELDS = {"amount", "occurred_at", "label"}


def shopee_withdrawal_warning(row: RecapTransaction) -> dict[str, str] | None:
    if row.category != RecapCategory.TRANSFER:
        return None
    if row.direction == IN:
        pair = row.transfer_pair
        if pair is None:
            return None
        row = pair
    if not MarketplaceConnection.objects.filter(
        company=row.company, cash_account=row.cash_account, platform="SHOPEE", is_active=True
    ).exists():
        return None
    before = Q(occurred_at__lt=row.occurred_at) | (
        Q(occurred_at=row.occurred_at)
        & (Q(cdate__lt=row.cdate) | Q(cdate=row.cdate, id__lte=row.id))
    )
    balance = _opening_balance(
        row.company, row.cash_account, period_for(row.company, row.occurred_at), before
    )
    if balance < 0:
        return {
            "code": "shopee_withdrawal_exceeds_expected",
            "cash_account": str(row.cash_account.id),
            "expected_amount": str(balance + row.amount),
        }
    return None


@dataclass(frozen=True)
class CategoryRule:
    report_line: str | None  # None = excluded from P&L
    directions: tuple[str, ...]
    manual: bool  # may a user type it


RULES: dict[str, CategoryRule] = {
    RecapCategory.SALES: CategoryRule("SALES", (IN,), False),
    RecapCategory.OTHERS: CategoryRule("OTHER_EXPENSE", (IN, OUT), True),
    RecapCategory.EQUITY: CategoryRule("EQUITY", (IN,), True),
    RecapCategory.LOAN: CategoryRule("LOAN_PRINCIPAL", (IN, OUT), True),
    RecapCategory.ORDER: CategoryRule("UPCOMING_INVENTORY", (OUT,), False),
    RecapCategory.SHIPPING: CategoryRule("INVENTORY_COST", (OUT,), False),
    RecapCategory.OPERATIONAL: CategoryRule("OPERATIONAL_EXPENSE", (OUT,), True),
    RecapCategory.MARKETING: CategoryRule("MARKETING_EXPENSE", (OUT,), True),
    RecapCategory.SALARY: CategoryRule("SALARY_EXPENSE", (OUT,), True),
    RecapCategory.LOAN_INTEREST: CategoryRule("LOAN_INTEREST", (OUT,), True),
    RecapCategory.EQUIPMENT: CategoryRule("EQUIPMENT", (OUT,), True),
    RecapCategory.TRANSFER: CategoryRule(None, (IN, OUT), True),
    RecapCategory.MARKETPLACE_FEE: CategoryRule("MARKETPLACE_FEE", (OUT,), False),
    RecapCategory.TAX: CategoryRule("TAX", (OUT,), False),
}


def _typed_fields(
    company: Company, data: dict[str, Any], keep: Subcategory | None = None
) -> dict[str, Any]:
    """Validate a non-transfer row's category / direction / subcategory; return model fields.

    A new subcategory must be active; `keep` (the row's current one) may be inactive."""
    category = data["category"]
    rule = RULES[category]
    if category == RecapCategory.TRANSFER or not rule.manual:
        raise ValidationError({"category": "This category cannot be typed here"})
    if data.get("direction") not in rule.directions:
        raise ValidationError({"direction": "Direction does not fit this category"})
    if not data.get("subcategory"):
        raise ValidationError({"subcategory": "Subcategory is required"})
    try:
        subcategory = get_or_not_found(
            Subcategory.objects.all(),
            "Subcategory not found",
            id=data["subcategory"],
            company=company,
            category=category,
        )
    except NotFound:
        raise ValidationError({"subcategory": "Unknown or wrong-category subcategory"})
    if not subcategory.is_active and subcategory != keep:
        raise ValidationError({"subcategory": "Subcategory is inactive"})
    return {
        "category": category,
        "direction": data["direction"],
        "subcategory": subcategory,
        "label": data.get("label", ""),
        "amount": data["amount"],
        "occurred_at": data["occurred_at"],
    }


@transaction.atomic
def create_recap(company: Company, data: dict[str, Any]) -> RecapTransaction:
    account = get_company_cash_account(company, data["cash_account"])
    entity = account.business_entity
    require_openings(entity)
    assert_period_open(entity, data["occurred_at"])
    if data["category"] != RecapCategory.TRANSFER:
        if data.get("to_account"):
            raise ValidationError({"to_account": "Only a transfer has a destination account"})
        return RecapTransaction.objects.create(
            company=company, cash_account=account, **_typed_fields(company, data)
        )
    if data.get("subcategory"):
        raise ValidationError({"subcategory": "A transfer has no subcategory"})
    if not data.get("to_account"):
        raise ValidationError({"to_account": "Destination account is required"})
    target = get_company_cash_account(company, data["to_account"])
    if target.id == account.id or target.business_entity.id != entity.id:
        raise ValidationError({"to_account": "Must be another account of the same entity"})
    common = {
        "company": company,
        "occurred_at": data["occurred_at"],
        "category": RecapCategory.TRANSFER,
        "label": data.get("label", ""),
        "amount": data["amount"],
    }
    source = RecapTransaction(cash_account=account, direction=OUT, **common)
    destination = RecapTransaction(cash_account=target, direction=IN, **common)
    source.transfer_pair = destination
    destination.transfer_pair = source
    RecapTransaction.objects.bulk_create([source, destination])
    return source


def _guard_editable(row: RecapTransaction) -> None:
    if row.is_system:
        raise ValidationError({"detail": "System rows cannot be changed"})
    entity = row.cash_account.business_entity
    require_openings(entity)
    assert_period_open(entity, row.occurred_at)


@transaction.atomic
def update_recap(row: RecapTransaction, data: dict[str, Any]) -> RecapTransaction:
    _guard_editable(row)
    pair = row.transfer_pair
    if pair is not None:
        if not set(data) <= TRANSFER_FIELDS:
            raise ValidationError({"detail": "A transfer only changes amount, date and label"})
        assert_period_open(
            row.cash_account.business_entity, data.get("occurred_at", row.occurred_at)
        )
        for side in (row, pair):
            for field, value in {**data, "udate": timezone.now()}.items():
                setattr(side, field, value)
        RecapTransaction.objects.bulk_update([row, pair], [*data, "udate"])
        return row
    merged = {
        "cash_account": str(row.cash_account.id),
        "occurred_at": row.occurred_at,
        "category": row.category,
        "subcategory": str(row.subcategory.id) if row.subcategory else None,
        "direction": row.direction,
        "label": row.label,
        "amount": row.amount,
        **data,
    }
    if merged.pop("to_account", None):
        raise ValidationError({"to_account": "Only a transfer has a destination account"})
    account = get_company_cash_account(row.company, merged["cash_account"])
    require_openings(account.business_entity)
    assert_period_open(account.business_entity, merged["occurred_at"])
    fields = _typed_fields(row.company, merged, keep=row.subcategory)
    fields["cash_account"] = account
    for field, value in fields.items():
        setattr(row, field, value)
    row.save()
    return row


@transaction.atomic
def delete_recap(row: RecapTransaction) -> None:
    _guard_editable(row)
    pair = row.transfer_pair
    ids = [row.id, pair.id] if pair else [row.id]
    RecapTransaction.objects.filter(id__in=ids).delete()
