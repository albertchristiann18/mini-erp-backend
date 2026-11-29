from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.test import APITestCase

from apps.finance.models import PeriodClose, PeriodCloseBalance
from apps.finance.services.openings_service import require_openings
from apps.finance.tests.factories import CashAccountFactory, PeriodCloseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

FIGURES = {
    "sales_receivable": "1500000.50",
    "upcoming_inventory": "200000.00",
    "equipment": "3000000.00",
    "loans_given": "100000.00",
    "other_receivable": "50000.25",
    "other_payable": "75000.00",
    "loans": [{"who": "Budi", "amount": "1000000.00"}, {"who": "Sari", "amount": "250000.10"}],
    "capital": [{"who": "Albert", "amount": "5000000.00"}],
    "retained_earnings": "-120000.00",
}


class OpeningsAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.wallet = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.admin = UserFactory()
        UserProfileFactory(user=self.admin, company=self.company, role="admin")
        self.client.force_authenticate(user=self.admin)

    def _post(self, **overrides: object) -> object:
        body = {"entity": str(self.entity.id), "period": "2026-09", "fresh_start": False}
        body.update(overrides)
        return self.client.post("/finance/openings/", body, format="json")

    def test_entity_without_openings_reports_set_up_state_not_zeros(self) -> None:
        response = self.client.get(f"/finance/openings/?entity={self.entity.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["has_openings"])
        self.assertIsNone(response.data["period"])
        self.assertEqual(response.data["accounts"], [])
        self.assertIsNone(response.data["lines"]["sales_receivable"])
        self.assertIsNone(response.data["lines"]["loans"])

    def test_fresh_start_saves_every_active_account_and_line_at_zero(self) -> None:
        archived = CashAccountFactory(
            company=self.company, business_entity=self.entity, is_active=False
        )

        response = self._post(
            fresh_start=True,
            accounts=[{"account": str(self.bank.id), "amount": "999.00"}],
            lines={"equipment": "888.00"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["has_openings"])
        self.assertEqual(response.data["period"], "2026-09")
        amounts = {a["account"]: a["amount"] for a in response.data["accounts"]}
        self.assertEqual(amounts, {str(self.bank.id): "0.00", str(self.wallet.id): "0.00"})
        self.assertNotIn(str(archived.id), amounts)
        self.assertEqual(response.data["lines"]["equipment"], "0.00")
        self.assertEqual(response.data["lines"]["loans"], [])
        self.assertEqual(response.data["lines"]["capital"], [])
        close = PeriodClose.objects.get()
        self.assertTrue(close.is_opening)
        self.assertEqual(close.closed_by_id, self.admin.id)

    def test_full_figures_round_trip_as_exact_decimal_strings(self) -> None:
        response = self._post(
            accounts=[
                {"account": str(self.bank.id), "amount": "12345678.90"},
                {"account": str(self.wallet.id), "amount": "0.05"},
            ],
            lines=FIGURES,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        read = self.client.get(f"/finance/openings/?entity={self.entity.id}")

        amounts = {a["account"]: a["amount"] for a in read.data["accounts"]}
        self.assertEqual(amounts, {str(self.bank.id): "12345678.90", str(self.wallet.id): "0.05"})
        self.assertEqual(read.data["lines"], FIGURES)
        self.assertEqual(
            PeriodCloseBalance.objects.get(cash_account=self.wallet).amount, Decimal("0.05")
        )

    def test_active_account_left_out_of_figures_is_stored_at_zero(self) -> None:
        response = self._post(
            accounts=[{"account": str(self.bank.id), "amount": "10.00"}], lines=FIGURES
        )

        amounts = {a["account"]: a["amount"] for a in response.data["accounts"]}
        self.assertEqual(amounts[str(self.wallet.id)], "0.00")

    def test_account_of_another_entity_is_rejected(self) -> None:
        foreign = CashAccountFactory(company=self.company)

        response = self._post(accounts=[{"account": str(foreign.id), "amount": "1.00"}])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(PeriodClose.objects.exists())

    def test_amount_with_more_than_two_decimals_is_rejected(self) -> None:
        response = self._post(
            accounts=[{"account": str(self.bank.id), "amount": "1.005"}], lines=FIGURES
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_second_post_before_any_real_close_replaces_the_openings(self) -> None:
        first = self._post(
            accounts=[{"account": str(self.bank.id), "amount": "10.00"}], lines=FIGURES
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        old_close = PeriodClose.objects.get()

        second = self._post(
            period="2026-08",
            accounts=[{"account": str(self.wallet.id), "amount": "77.00"}],
            lines={"equipment": "5.00"},
        )

        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["period"], "2026-08")
        amounts = {a["account"]: a["amount"] for a in second.data["accounts"]}
        self.assertEqual(amounts, {str(self.bank.id): "0.00", str(self.wallet.id): "77.00"})
        self.assertEqual(second.data["lines"]["equipment"], "5.00")
        self.assertEqual(second.data["lines"]["sales_receivable"], "0.00")
        self.assertEqual(second.data["lines"]["loans"], [])
        close = PeriodClose.objects.get()
        self.assertEqual(close.id, old_close.id)
        self.assertEqual(close.period, "2026-08")
        self.assertEqual(PeriodCloseBalance.objects.filter(period_close=close).count(), 2)
        self.assertEqual(
            PeriodCloseBalance.objects.get(cash_account=self.bank).amount, Decimal("0.00")
        )

    def test_replace_after_a_real_close_is_409_openings_locked(self) -> None:
        self._post(fresh_start=True)
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-10", is_opening=False
        )

        response = self._post(period="2026-08", fresh_start=True)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "openings_locked")
        self.assertEqual(PeriodClose.objects.get(is_opening=True).period, "2026-09")

    def test_real_close_of_another_entity_does_not_lock_this_one(self) -> None:
        self._post(fresh_start=True)
        PeriodCloseFactory(company=self.company, period="2026-10", is_opening=False)

        response = self._post(fresh_start=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_non_admin_cannot_replace_openings(self) -> None:
        self._post(fresh_start=True)
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        response = self._post(period="2026-08", fresh_start=True)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(PeriodClose.objects.get().period, "2026-09")

    def test_concurrent_duplicate_post_hitting_unique_constraint_is_409(self) -> None:
        self._post(fresh_start=True)

        # Simulates the race: the existence pre-check passed, the DB constraint catches it.
        with patch("apps.finance.services.openings_service._opening", return_value=None):
            response = self._post(fresh_start=True)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "openings_exist")
        self.assertEqual(PeriodClose.objects.count(), 1)

    def test_concurrent_first_posts_with_different_periods_leave_one_opening_row(self) -> None:
        self._post(period="2026-09", fresh_start=True)

        # The race: the other request also saw "no openings", so it tries to insert a second one.
        with patch("apps.finance.services.openings_service._opening", return_value=None):
            response = self._post(period="2026-08", fresh_start=True)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(PeriodClose.objects.filter(is_opening=True).count(), 1)

    def test_opening_period_must_be_earlier_than_current_period(self) -> None:
        now = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)  # current period 2026-11

        with patch("apps.finance.services.openings_service.timezone.now", return_value=now):
            current = self._post(period="2026-11", fresh_start=True)
            future = self._post(period="2026-12", fresh_start=True)
            earlier = self._post(period="2026-10", fresh_start=True)

        self.assertEqual(current.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(future.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(earlier.status_code, status.HTTP_201_CREATED)

    def test_malformed_entity_id_is_404_not_500(self) -> None:
        read = self.client.get("/finance/openings/?entity=garbage")
        write = self._post(entity="garbage", fresh_start=True)

        self.assertEqual(read.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(write.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_without_profile_is_403_not_500(self) -> None:
        self.client.force_authenticate(user=UserFactory())

        response = self.client.get(f"/finance/openings/?entity={self.entity.id}")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_malformed_period_is_rejected(self) -> None:
        response = self._post(period="2026-13", fresh_start=True)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_admin_can_read_but_not_post(self) -> None:
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        read = self.client.get(f"/finance/openings/?entity={self.entity.id}")
        write = self._post(fresh_start=True)

        self.assertEqual(read.status_code, status.HTTP_200_OK)
        self.assertEqual(write.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(PeriodClose.objects.exists())

    def test_other_company_entity_is_404_on_get_and_post(self) -> None:
        foreign = BusinessEntityFactory()

        read = self.client.get(f"/finance/openings/?entity={foreign.id}")
        write = self.client.post(
            "/finance/openings/",
            {"entity": str(foreign.id), "period": "2026-09", "fresh_start": True},
            format="json",
        )

        self.assertEqual(read.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(write.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(PeriodClose.objects.exists())


class OpeningsGateTest(APITestCase):
    def test_gate_raises_409_openings_required_until_openings_exist(self) -> None:
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)

        with self.assertRaises(APIException) as ctx:
            require_openings(entity)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "openings_required")  # type: ignore[call-overload]

        PeriodCloseFactory(company=company, business_entity=entity)
        require_openings(entity)
