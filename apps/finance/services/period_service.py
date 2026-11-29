from datetime import datetime
from zoneinfo import ZoneInfo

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
