from decimal import Decimal
from typing import Any, cast

from django.contrib.auth.models import User
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.finance.models import (
    CashAccount,
    PeriodClose,
    PeriodCloseBalance,
    PeriodCloseHistory,
)
from apps.finance.period_snapshots import build_period_snapshot
from apps.finance.selectors import later_closed_periods, later_closes
from apps.finance.services.period_close_checks import check_period_close
from apps.finance.services.period_service import period_bounds
from apps.marketplace.models import BusinessEntity


@transaction.atomic
def close_period(
    entity: BusinessEntity,
    period: str,
    actor: User,
    balances: list[tuple[str, Decimal]],
    confirm_empty: bool,
) -> tuple[PeriodClose, list[dict[str, Any]]]:
    BusinessEntity.objects.select_for_update().get(pk=entity.pk)
    try:
        previous, cutoff = period_bounds(entity.company, period)
    except ValueError as error:
        raise ValidationError({"period": "Period must have valid cutoff dates"}) from error
    if timezone.now() <= cutoff:
        raise ValidationError({"period": "The cutoff must have passed"})
    if not PeriodClose.objects.filter(
        business_entity=entity,
        period=f"{previous.year:04d}-{previous.month:02d}",
        status=PeriodClose.Status.CLOSED,
    ).exists():
        raise ValidationError({"period": "The previous period must be closed"})

    existing = (
        PeriodClose.objects.select_for_update()
        .filter(business_entity=entity, period=period)
        .first()
    )
    if existing is not None and (
        existing.is_opening or existing.status == PeriodClose.Status.CLOSED
    ):
        raise ValidationError({"period": "The period is already closed"})
    accounts = {
        str(account.id): account
        for account in CashAccount.objects.filter(business_entity=entity, is_active=True)
    }
    amounts = dict(balances)
    if len(amounts) != len(balances) or amounts.keys() != accounts.keys():
        raise ValidationError({"statement_balances": "Provide each active account exactly once"})
    if any(
        not isinstance(amount, Decimal)
        or not amount.is_finite()
        or cast(int, amount.as_tuple().exponent) < -2
        or abs(amount) >= Decimal("10000000000000000")
        for amount in amounts.values()
    ):
        raise ValidationError({"statement_balances": "Provide valid decimal amounts"})

    result = check_period_close(entity.company, entity, period)
    if result["blockers"]:
        raise ValidationError({"blockers": result["blockers"]})
    if result["empty"] and not confirm_empty:
        raise ValidationError({"confirm_empty": "Confirm closing an empty period"})
    warnings = result["warnings"]
    closing = {account["id"]: Decimal(account["closing"]) for account in result["accounts"]}
    for account, amount in balances:
        difference = amount - closing[account]
        if difference:
            warnings.append(
                {"code": "statement_difference", "account": account, "difference": str(difference)}
            )
    snapshot = build_period_snapshot(entity.company, entity, period)
    if existing is None:
        existing = PeriodClose(company=entity.company, business_entity=entity, period=period)
    else:
        existing.balances.all().delete()
    existing.status = PeriodClose.Status.CLOSED
    existing.closed_by = actor
    existing.closed_at = timezone.now()
    existing.snapshot = snapshot
    existing.save()
    PeriodCloseHistory.objects.create(
        company=entity.company,
        business_entity=entity,
        period=period,
        action=PeriodCloseHistory.Action.CLOSED,
        user=actor,
    )
    PeriodCloseBalance.objects.bulk_create(
        PeriodCloseBalance(
            company=entity.company,
            period_close=existing,
            cash_account=accounts[account],
            amount=amount,
        )
        for account, amount in amounts.items()
    )
    return existing, warnings


@transaction.atomic
def reopen_period(entity: BusinessEntity, period: str, actor: User, reason: str) -> None:
    BusinessEntity.objects.select_for_update().get(pk=entity.pk)
    target = get_object_or_404(
        PeriodClose.objects.select_for_update(),
        business_entity=entity,
        period=period,
        is_opening=False,
        status=PeriodClose.Status.CLOSED,
    )
    if target.snapshot.get("retroloaded"):
        raise ValidationError({"period": "Imported history cannot be reopened"})
    later = later_closes(entity, period)
    # Read before the update: the queryset filters on CLOSED, so it is empty afterwards.
    later_periods = later_closed_periods(entity, period)
    PeriodCloseBalance.objects.filter(period_close__in=later).delete()
    later.update(status=PeriodClose.Status.STALE)
    target.balances.all().delete()
    target.status = PeriodClose.Status.OPEN
    target.save(update_fields=["status"])
    reopened = PeriodCloseHistory.objects.create(
        company=entity.company,
        business_entity=entity,
        period=period,
        action=PeriodCloseHistory.Action.REOPENED,
        user=actor,
        reason=reason,
    )
    PeriodCloseHistory.objects.bulk_create(
        PeriodCloseHistory(
            company=entity.company,
            business_entity=entity,
            period=later_period,
            action=PeriodCloseHistory.Action.MARKED_OUTDATED,
            user=actor,
            caused_by=reopened,
        )
        for later_period in later_periods
    )
