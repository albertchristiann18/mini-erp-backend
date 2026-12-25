from collections.abc import Iterable
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import Q
from rest_framework.exceptions import APIException

from apps.finance.models import PeriodClose
from apps.marketplace.models import BusinessEntity
from core.models import Company

# shortcut: one company timezone (WIB); add Company.timezone when a non-WIB company exists
COMPANY_TZ = ZoneInfo("Asia/Jakarta")


def _cutoff(company: Company, year: int, month: int) -> datetime:
    return datetime(
        year,
        month,
        company.cutoff_day,
        company.cutoff_time.hour,
        company.cutoff_time.minute,
        company.cutoff_time.second,
        tzinfo=COMPANY_TZ,
    )


def _shift(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


MAX_REPORT_MONTHS = 120


def months_between(first: str, last: str) -> list[str]:
    """Ascending "YYYY-MM" months from `first` to `last`, both inclusive."""
    year, month = int(first[:4]), int(first[5:])
    count = (int(last[:4]) - year) * 12 + int(last[5:]) - month + 1
    shifted = (_shift(year, month, offset) for offset in range(count))
    return [f"{y:04d}-{m:02d}" for y, m in shifted]


def period_bounds(company: Company, period: str) -> tuple[datetime, datetime]:
    """Period "YYYY-MM" = the one whose cutoff falls in that month: (previous cutoff, this]."""
    year, month = (int(part) for part in period.split("-"))
    return _cutoff(company, *_shift(year, month, -1)), _cutoff(company, year, month)


def period_for(company: Company, moment: datetime) -> str:
    local = moment.astimezone(COMPANY_TZ)
    year, month = local.year, local.month
    if local > _cutoff(company, year, month):
        year, month = _shift(year, month, 1)
    return f"{year:04d}-{month:02d}"


def action_time(occurred_at: datetime | None, now: datetime) -> datetime:
    """When an action happened: the given moment, else now."""
    moment = occurred_at or now
    if moment > now:
        raise ValidationError("Date cannot be in the future.")
    return moment


def day_start(day: date, now: datetime) -> datetime:
    """A date-only value as a moment: 00:00 WIB, never later than now."""
    return min(datetime.combine(day, time.min, tzinfo=COMPANY_TZ), now)


class PeriodClosed(APIException):
    status_code = 409

    def __init__(self) -> None:
        super().__init__({"code": "period_closed"})


def closed_period_q(period: str) -> Q:
    """PeriodClose rows that make `period` closed: its own close, or an openings period at/after it."""
    return Q(status=PeriodClose.Status.CLOSED) & (
        Q(period=period) | Q(is_opening=True, period__gte=period)
    )


def entity_closes(company: Company, entity_ids: Iterable[Any]) -> dict[str, tuple[set[str], str]]:
    """Per entity: its closed periods and its openings period ("" when none)."""
    closes: dict[str, tuple[set[str], str]] = {str(key): (set(), "") for key in entity_ids}
    for entity_id, period, is_opening in PeriodClose.objects.filter(
        company=company, business_entity__in=list(closes), status=PeriodClose.Status.CLOSED
    ).values_list("business_entity_id", "period", "is_opening"):
        closed, opening = closes[str(entity_id)]
        closed.add(period)
        closes[str(entity_id)] = (closed, period if is_opening else opening)
    return closes


def first_open_period(period: str, close: tuple[set[str], str]) -> str:
    """`period`, or the first later one the entity of `close` can still post to."""
    closed, opening = close
    while period in closed or period <= opening:
        year, month = _shift(int(period[:4]), int(period[5:]), 1)
        period = f"{year:04d}-{month:02d}"
    return period


def lock_company_entities(company: Company, *entity_ids: Any) -> list[Any]:
    """Lock the named entities, or all of the company's when none is named; return their ids."""
    # pk order. Sales paths lock these before the order row; purchase-order update locks it first.
    # NO KEY: conflicts with month close and itself, not with inserts that reference an entity.
    entities = BusinessEntity.objects.select_for_update(no_key=True).filter(company=company)
    named = [entity_id for entity_id in entity_ids if entity_id is not None]
    if named:
        entities = entities.filter(pk__in=named)
    return list(entities.order_by("pk").values_list("pk", flat=True))


def assert_periods_open(company: Company, entity_ids: Iterable[Any], *moments: datetime) -> None:
    """Reject any moment in a closed period, or at/before an openings period, of any entity."""
    closed = Q()
    for period in {period_for(company, moment) for moment in moments}:
        closed |= closed_period_q(period)
    # An empty Q would match every close.
    if moments and PeriodClose.objects.filter(closed, business_entity__in=entity_ids).exists():
        raise PeriodClosed()


def assert_period_open(entity: BusinessEntity, moment: datetime) -> None:
    """Reject a moment inside a closed period, or at/before the entity's openings period."""
    assert_periods_open(entity.company, [entity.pk], moment)
