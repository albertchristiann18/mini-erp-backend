from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from django.test import TestCase

from apps.finance.services.period_service import months_between, period_bounds, period_for
from core.factories import CompanyFactory

WIB = ZoneInfo("Asia/Jakarta")


class PeriodResolverTest(TestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory(cutoff_day=25, cutoff_time=time(22, 0))

    def test_period_runs_from_previous_cutoff_exclusive_to_this_cutoff_inclusive(self) -> None:
        start, end = period_bounds(self.company, "2026-03")

        self.assertEqual(start, datetime(2026, 2, 25, 22, 0, tzinfo=WIB))
        self.assertEqual(end, datetime(2026, 3, 25, 22, 0, tzinfo=WIB))

    def test_january_period_starts_in_previous_year(self) -> None:
        start, end = period_bounds(self.company, "2027-01")

        self.assertEqual(start, datetime(2026, 12, 25, 22, 0, tzinfo=WIB))
        self.assertEqual(end, datetime(2027, 1, 25, 22, 0, tzinfo=WIB))

    def test_cutoff_is_company_local_time_wib_not_utc(self) -> None:
        # 22:00 WIB on the 25th is 15:00 UTC.
        at_cutoff = datetime(2026, 3, 25, 15, 0, tzinfo=timezone.utc)

        self.assertEqual(period_for(self.company, at_cutoff), "2026-03")
        self.assertEqual(period_for(self.company, at_cutoff + timedelta(seconds=1)), "2026-04")

    def test_moment_exactly_at_cutoff_belongs_to_that_period(self) -> None:
        at_cutoff = datetime(2026, 3, 25, 22, 0, tzinfo=WIB)

        self.assertEqual(period_for(self.company, at_cutoff), "2026-03")

    def test_one_second_after_cutoff_belongs_to_next_period(self) -> None:
        after = datetime(2026, 3, 25, 22, 0, tzinfo=WIB) + timedelta(seconds=1)

        self.assertEqual(period_for(self.company, after), "2026-04")

    def test_month_list_is_inclusive_across_a_year_boundary(self) -> None:
        self.assertEqual(
            months_between("2025-11", "2026-02"), ["2025-11", "2025-12", "2026-01", "2026-02"]
        )

    def test_late_december_after_cutoff_rolls_into_january_of_next_year(self) -> None:
        moment = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)

        self.assertEqual(period_for(self.company, moment), "2027-01")
