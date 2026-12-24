from datetime import datetime
from zoneinfo import ZoneInfo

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


class PeriodClosed(APIException):
    status_code = 409

    def __init__(self) -> None:
        super().__init__({"code": "period_closed"})


def closed_period_q(period: str) -> Q:
    """PeriodClose rows that make `period` closed: its own close, or an openings period at/after it."""
    return Q(status=PeriodClose.Status.CLOSED) & (
        Q(period=period) | Q(is_opening=True, period__gte=period)
    )


def assert_period_open(entity: BusinessEntity, moment: datetime) -> None:
    """Reject a moment inside a closed period, or at/before the entity's openings period."""
    period = period_for(entity.company, moment)
    if PeriodClose.objects.filter(business_entity=entity).filter(closed_period_q(period)).exists():
        raise PeriodClosed()
