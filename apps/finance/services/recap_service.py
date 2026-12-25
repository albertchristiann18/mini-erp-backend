from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.finance.models import RecapCategory, RecapTransaction, Subcategory
from apps.finance.selectors import _opening_balance, get_company_cash_account, get_company_recap
from apps.finance.services.intercompany_service import PayBack, assert_pay_backs_within_owed
from apps.finance.services.openings_service import require_openings
from apps.finance.services.period_service import assert_period_open, period_for
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from core.models import Company
from core.selectors import get_or_not_found

IN = RecapTransaction.Direction.IN
OUT = RecapTransaction.Direction.OUT
PAY_BACK_STOCK = RecapTransaction.Purpose.PAY_BACK_STOCK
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


def _lock_entities(first: BusinessEntity, second: BusinessEntity) -> None:
    """Sales postings and month close lock the same rows, so this serialises against them too."""
    list(
        BusinessEntity.objects.select_for_update()
        .filter(pk__in=[first.pk, second.pk])
        .order_by("pk")
    )


def _assert_both_open(first: BusinessEntity, second: BusinessEntity, moment: datetime) -> None:
    require_openings(first)
    require_openings(second)
    assert_period_open(first, moment)
    assert_period_open(second, moment)


def _locked_transfer(row: RecapTransaction) -> tuple[RecapTransaction, RecapTransaction]:
    """Lock both entities of a transfer between entities, then read its OUT and IN rows again.

    Both entities must be open at the transfer's date."""
    pair = cast(RecapTransaction, row.transfer_pair)
    _lock_entities(row.cash_account.business_entity, pair.cash_account.business_entity)
    fresh = get_company_recap(row.company, row.id)
    pair = cast(RecapTransaction, fresh.transfer_pair)
    source, target = (fresh, pair) if fresh.direction == OUT else (pair, fresh)
    _assert_both_open(
        source.cash_account.business_entity, target.cash_account.business_entity, fresh.occurred_at
    )
    return source, target


def _pay_back(out: RecapTransaction) -> PayBack:
    return PayBack(
        out.occurred_at,
        out.cdate,
        str(out.id),
        str(out.cash_account.business_entity.pk),
        out.amount,
    )


@transaction.atomic
def create_recap(company: Company, data: dict[str, Any]) -> RecapTransaction:
    account = get_company_cash_account(company, data["cash_account"])
    entity = account.business_entity
    require_openings(entity)
    assert_period_open(entity, data["occurred_at"])
    purpose = data.get("purpose")
    if data["category"] != RecapCategory.TRANSFER:
        if data.get("to_account"):
            raise ValidationError({"to_account": "Only a transfer has a destination account"})
        if purpose:
            raise ValidationError({"purpose": "Only a transfer between two entities has one"})
        return RecapTransaction.objects.create(
            company=company, cash_account=account, **_typed_fields(company, data)
        )
    if data.get("subcategory"):
        raise ValidationError({"subcategory": "A transfer has no subcategory"})
    if not data.get("to_account"):
        raise ValidationError({"to_account": "Destination account is required"})
    target = get_company_cash_account(company, data["to_account"])
    if target.id == account.id:
        raise ValidationError({"to_account": "Must be another account"})
    other = target.business_entity
    between_entities = other.pk != entity.pk
    if between_entities != bool(purpose):
        raise ValidationError(
            {
                "purpose": "Required between two entities"
                if between_entities
                else "Only a transfer between two entities has one"
            }
        )
    if between_entities:
        _lock_entities(entity, other)
        _assert_both_open(entity, other, data["occurred_at"])
    common = {
        "company": company,
        "occurred_at": data["occurred_at"],
        "category": RecapCategory.TRANSFER,
        "label": data.get("label", ""),
        "amount": data["amount"],
        "purpose": purpose,
    }
    source = RecapTransaction(cash_account=account, direction=OUT, **common)
    destination = RecapTransaction(cash_account=target, direction=IN, **common)
    source.transfer_pair = destination
    destination.transfer_pair = source
    if purpose == PAY_BACK_STOCK:
        new = PayBack(
            data["occurred_at"], timezone.now(), str(source.id), str(entity.pk), data["amount"]
        )
        assert_pay_backs_within_owed(company, str(entity.pk), str(other.pk), new=new)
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
    if "purpose" in data:
        raise ValidationError({"purpose": "Delete the transfer and enter it again"})
    _guard_editable(row)
    pair = row.transfer_pair
    if pair is not None:
        if not set(data) <= TRANSFER_FIELDS:
            raise ValidationError({"detail": "A transfer only changes amount, date and label"})
        if row.purpose:
            source, target = _locked_transfer(row)
            # Still the row the client sent, as read under the lock.
            row, pair = (source, target) if row.direction == OUT else (target, source)
            entity, other = source.cash_account.business_entity, target.cash_account.business_entity
            if data.get("occurred_at", row.occurred_at) != row.occurred_at:
                _assert_both_open(entity, other, data["occurred_at"])
            if row.purpose == PAY_BACK_STOCK:
                old = _pay_back(source)
                new = old._replace(
                    occurred_at=data.get("occurred_at", old.occurred_at),
                    amount=data.get("amount", old.amount),
                )
                if new != old:  # a label-only edit of an already broken pay back stays possible
                    assert_pay_backs_within_owed(
                        row.company, old.source, str(other.pk), old=old, new=new
                    )
        else:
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
    if row.purpose:
        source, target = _locked_transfer(row)
        if source.purpose == PAY_BACK_STOCK:
            old = _pay_back(source)
            other_id = str(target.cash_account.business_entity.pk)
            assert_pay_backs_within_owed(row.company, old.source, other_id, old=old)
    ids = [row.id, pair.id] if pair else [row.id]
    RecapTransaction.objects.filter(id__in=ids).delete()
