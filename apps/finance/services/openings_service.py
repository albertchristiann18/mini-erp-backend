from decimal import Decimal
from typing import Any

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from apps.finance.models import CashAccount, PeriodClose, PeriodCloseBalance, RecapTransaction
from apps.finance.services.period_service import period_bounds, period_for
from apps.inventory.models import ProductCogs
from apps.marketplace.models import BusinessEntity

SCALAR_LINES = (
    "sales_receivable",
    "upcoming_inventory",
    "equipment",
    "loans_given",
    "other_receivable",
    "other_payable",
    "retained_earnings",
)
WHO_LINES = ("loans", "capital")
ZERO = Decimal("0.00")
OPENINGS_REQUIRED = "openings_required"
OPENINGS_EXIST = "openings_exist"  # concurrent first POST lost the race; re-POST to replace
OPENINGS_LOCKED = "openings_locked"


class OpeningsConflict(APIException):
    status_code = 409

    def __init__(self, code: str) -> None:
        super().__init__({"code": code})


def _opening(entity: BusinessEntity) -> PeriodClose | None:
    return PeriodClose.objects.filter(business_entity=entity, is_opening=True).first()


def require_openings(entity: BusinessEntity) -> None:
    """Gate for finance endpoints: an entity without openings must be set up first."""
    if _opening(entity) is None:
        raise OpeningsConflict(OPENINGS_REQUIRED)


def get_openings(entity: BusinessEntity) -> dict[str, Any]:
    close = _opening(entity)
    if close is None:
        lines: dict[str, Any] = {code: None for code in (*SCALAR_LINES, *WHO_LINES)}
        return {
            "entity": str(entity.id),
            "has_openings": False,
            "period": None,
            "accounts": [],
            "lines": lines,
        }
    balances = close.balances.select_related("cash_account").order_by("cash_account__name")
    return {
        "entity": str(entity.id),
        "has_openings": True,
        "period": close.period,
        "accounts": [
            {"account": str(b.cash_account.id), "amount": str(b.amount)} for b in balances
        ],
        "lines": {code: close.snapshot[code] for code in (*SCALAR_LINES, *WHO_LINES)},
    }


def save_openings(
    entity: BusinessEntity,
    period: str,
    fresh_start: bool,
    accounts: list[dict[str, Any]],
    lines: dict[str, Any],
    user: User,
) -> tuple[dict[str, Any], bool]:
    """Create the entity's openings, or replace them until its first real close.

    Returns (openings, created).
    """
    try:
        period_bounds(entity.company, period)
    except ValueError as error:
        raise ValidationError({"period": "Opening period must have valid cutoff dates"}) from error
    if period >= period_for(entity.company, timezone.now()):
        raise ValidationError({"period": "Opening period must be earlier than the current period"})
    try:
        return _save_openings(entity, period, fresh_start, accounts, lines, user)
    except IntegrityError:  # a concurrent first POST won the unique opening constraint
        raise OpeningsConflict(OPENINGS_EXIST)


@transaction.atomic
def _save_openings(
    entity: BusinessEntity,
    period: str,
    fresh_start: bool,
    accounts: list[dict[str, Any]],
    lines: dict[str, Any],
    user: User,
) -> tuple[dict[str, Any], bool]:
    # Lock the entity so a real close cannot slip in between the checks and the write.
    BusinessEntity.objects.select_for_update().get(pk=entity.pk)
    from apps.inventory.services.opening_fifo_service import opening_fifo_reference

    if (
        ProductCogs.objects.filter(
            company=entity.company,
            buying_entity=entity,
            reference_number=opening_fifo_reference(entity),
        )
        .exclude(transaction_date=period_bounds(entity.company, period)[1].date())
        .exists()
    ):
        raise ValidationError({"period": "Opening period must match imported stock cutoff"})
    existing = _opening(entity)
    if (
        existing is not None
        and PeriodClose.objects.filter(business_entity=entity, is_opening=False)
        .filter(Q(snapshot__retroloaded__isnull=True) | ~Q(snapshot__retroloaded=True))
        .exists()
    ):
        raise OpeningsConflict(OPENINGS_LOCKED)
    historical = (
        PeriodClose.objects.filter(business_entity=entity, snapshot__retroloaded=True)
        .order_by("-period")
        .first()
    )
    if historical is not None and period < historical.period:
        raise ValidationError({"period": "Opening cannot precede imported history"})
    if existing is not None and existing.snapshot.get("retroloaded") and period != existing.period:
        raise ValidationError({"period": "An imported opening cannot change period"})
    entity_accounts = {str(a.id): a for a in CashAccount.objects.filter(business_entity=entity)}
    amounts: dict[str, Decimal] = {}
    snapshot: dict[str, Any] = {code: str(ZERO) for code in SCALAR_LINES}
    snapshot.update({code: [] for code in WHO_LINES})
    if not fresh_start:
        for row in accounts:
            if row["account"] not in entity_accounts:
                raise ValidationError({"accounts": "Account does not belong to this entity"})
            amounts[row["account"]] = row["amount"]
        snapshot.update({c: str(lines[c]) for c in SCALAR_LINES if c in lines})
        snapshot.update(
            {
                c: [{"who": r["who"], "amount": str(r["amount"])} for r in lines.get(c, [])]
                for c in WHO_LINES
            }
        )

    wallet_sale = RecapTransaction.objects.filter(
        company=entity.company,
        cash_account__business_entity=entity,
        go_live_sales_channel__isnull=False,
    ).first()
    if wallet_sale is not None:
        wallet_id = str(getattr(wallet_sale, "cash_account_id"))
        if existing is None or period != existing.period:
            raise ValidationError({"period": "Opening period must match imported wallet sale"})
        if (not entity_accounts[wallet_id].is_active and wallet_id not in amounts) or amounts.get(
            wallet_id, ZERO
        ) != ZERO:
            raise ValidationError(
                {"accounts": "Imported wallet sale requires a zero wallet opening"}
            )

    created = existing is None
    if existing is None and historical is not None and historical.period == period:
        existing = historical
        existing.is_opening = True
    if existing is None:
        close = PeriodClose.objects.create(
            company=entity.company,
            business_entity=entity,
            period=period,
            status=PeriodClose.Status.CLOSED,
            closed_by=user,
            closed_at=timezone.now(),
            snapshot=snapshot,
            is_opening=True,
        )
    else:
        close = existing
        close.period = period
        close.snapshot = {**close.snapshot, **snapshot}
        close.closed_by = user
        close.closed_at = timezone.now()
        close.save()
        close.balances.all().delete()
    PeriodCloseBalance.objects.bulk_create(
        PeriodCloseBalance(
            company=entity.company,
            period_close=close,
            cash_account=account,
            amount=amounts.get(str(account.id), ZERO),
        )
        for account in entity_accounts.values()
        if account.is_active or str(account.id) in amounts
    )
    return get_openings(entity), created
