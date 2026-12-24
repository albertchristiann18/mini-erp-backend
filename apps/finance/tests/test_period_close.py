from datetime import datetime, timezone

from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.finance.models import PeriodClose
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    ShopeeIncomeEntryFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class ReopenAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_reopen_stales_later_closes_only_for_the_entity(self) -> None:
        opening = PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-08"
        )
        target = PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-09", is_opening=False
        )
        later = PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-10", is_opening=False
        )
        other = PeriodCloseFactory(company=self.company, period="2026-10", is_opening=False)
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        for close in (opening, target, later):
            PeriodCloseBalanceFactory(
                company=self.company, period_close=close, cash_account=account
            )

        response = self.client.post(
            "/finance/periods/reopen/",
            {"entity": str(self.entity.id), "period": "2026-09"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for close in (opening, target, later, other):
            close.refresh_from_db()
        self.assertEqual(opening.status, PeriodClose.Status.CLOSED)
        self.assertEqual(target.status, PeriodClose.Status.OPEN)
        self.assertEqual(later.status, PeriodClose.Status.STALE)
        self.assertEqual(other.status, PeriodClose.Status.CLOSED)
        self.assertEqual(opening.balances.count(), 1)
        self.assertFalse(target.balances.exists())
        self.assertFalse(later.balances.exists())

    def test_reopen_rejects_finance_and_foreign_entity(self) -> None:
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)
        body = {"entity": str(self.entity.id), "period": "2026-09"}
        response = self.client.post("/finance/periods/reopen/", body, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=self.user)
        body["entity"] = str(BusinessEntityFactory().id)
        response = self.client.post("/finance/periods/reopen/", body, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_opening_cannot_be_reopened(self) -> None:
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-09")
        response = self.client.post(
            "/finance/periods/reopen/",
            {"entity": str(self.entity.id), "period": "2026-09"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_imported_period_cannot_be_reopened_or_stale_later_period(self) -> None:
        history = PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-08",
            is_opening=False,
            snapshot={"retroloaded": True},
        )
        later = PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=True,
            snapshot={"retroloaded": True},
        )
        response = self.client.post(
            "/finance/periods/reopen/",
            {"entity": str(self.entity.id), "period": "2026-08"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        history.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual(history.status, PeriodClose.Status.CLOSED)
        self.assertEqual(later.status, PeriodClose.Status.CLOSED)


class CloseAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.account = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="finance")
        self.client.force_authenticate(user=self.user)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2020-01")

    def post(self, **overrides: object) -> Response:
        body: dict[str, object] = {
            "entity": str(self.entity.id),
            "period": "2020-02",
            "statement_balances": [{"account": str(self.account.id), "amount": "0.00"}],
            "confirm_empty": True,
        }
        body.update(overrides)
        return self.client.post("/finance/periods/close/", body, format="json")

    def test_close_requires_confirmation_for_empty_period(self) -> None:
        response = self.post(confirm_empty=False)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            PeriodClose.objects.filter(business_entity=self.entity, period="2020-02").exists()
        )

    def test_close_rejects_missing_or_duplicate_account(self) -> None:
        for balances in ([], [{"account": str(self.account.id), "amount": "0.00"}] * 2):
            response = self.post(statement_balances=balances)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_close_requires_immediately_previous_period(self) -> None:
        response = self.post(period="2020-03")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_close_rejects_future_cutoff(self) -> None:
        response = self.post(period="9999-12")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_year_boundaries_are_rejected(self) -> None:
        for period in ("0000-12", "0001-01"):
            with self.subTest(period=period):
                response = self.post(period=period)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                response = self.client.get(
                    "/finance/periods/close-check/",
                    {"scope": f"entity:{self.entity.id}", "period": period},
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unresolved_income_blocks_close(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.company, business_entity=self.entity)
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=channel,
            occurred_at=datetime(2020, 2, 1, tzinfo=timezone.utc),
            applied=False,
        )
        response = self.post()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("blockers", response.data)

    def test_statement_difference_warns_without_blocking_close(self) -> None:
        response = self.post(
            statement_balances=[{"account": str(self.account.id), "amount": "10.00"}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(
            "statement_difference", [warning["code"] for warning in response.data["warnings"]]
        )

    def test_close_check_requires_finance_role_and_entity_scope(self) -> None:
        response = self.client.get(
            "/finance/periods/close-check/", {"scope": "company", "period": "2020-02"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        viewer = UserFactory()
        UserProfileFactory(user=viewer, company=self.company, role="viewer")
        self.client.force_authenticate(user=viewer)
        response = self.client.get(
            "/finance/periods/close-check/",
            {"scope": f"entity:{self.entity.id}", "period": "2020-02"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
