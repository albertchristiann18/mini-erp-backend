from datetime import date, datetime, timedelta, timezone
from typing import Any

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.finance.models import PeriodClose
from apps.finance.services.period_close_checks import check_period_close
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    ShopeeIncomeEntryFactory,
)
from apps.finance.tests.test_financial_position_stock import MonthEndStockTestCase
from apps.inventory.models import StockMovement
from apps.inventory.tests.factories import StockMovementFactory
from apps.inventory.tests.test_stock_value import APRIL, MARCH
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.models import SalesOrder
from apps.sales.services.sales_service import SalesOrderService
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
            {"entity": str(self.entity.id), "period": "2026-09", "reason": "Missed expense"},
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
        body = {"entity": str(self.entity.id), "period": "2026-09", "reason": "Missed expense"}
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
            {"entity": str(self.entity.id), "period": "2026-09", "reason": "Missed expense"},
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
            {"entity": str(self.entity.id), "period": "2026-08", "reason": "Missed expense"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("period", response.data)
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

    def test_month_can_still_be_closed_for_a_switched_off_entity(self) -> None:
        self.entity.is_active = False
        self.entity.save()

        response = self.post()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_stock_makes_its_event_month_non_empty_not_its_entry_month(self) -> None:
        movement = StockMovementFactory(
            company=self.company,
            occurred_at=datetime(2020, 2, 10, tzinfo=timezone.utc),
            valuation_by_entity=[{"entity_id": str(self.entity.id), "amount": "5"}],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            cdate=datetime(2020, 3, 10, tzinfo=timezone.utc)
        )
        self.assertFalse(check_period_close(self.company, self.entity, "2020-02")["empty"])
        self.assertTrue(check_period_close(self.company, self.entity, "2020-03")["empty"])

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


class PeriodHistoryAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.account = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.user = UserFactory(first_name="Ada", last_name="Admin")
        UserProfileFactory(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2020-01")

    def close(self, *periods: str) -> None:
        for period in periods:
            response = self.client.post(
                "/finance/periods/close/",
                {
                    "entity": str(self.entity.id),
                    "period": period,
                    "statement_balances": [{"account": str(self.account.id), "amount": "0.00"}],
                    "confirm_empty": True,
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def reopen(self, period: str, **body: str) -> Response:
        return self.client.post(
            "/finance/periods/reopen/",
            {"entity": str(self.entity.id), "period": period, **body},
            format="json",
        )

    def history(
        self, period: str, entity: BusinessEntity | None = None, expected: int = 200
    ) -> Any:
        response = self.client.get(
            "/finance/periods/history/",
            {"scope": f"entity:{(entity or self.entity).id}", "period": period},
        )
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def test_closing_a_month_records_who_closed_it_without_a_reason(self) -> None:
        self.close("2020-02")

        data = self.history("2020-02")

        self.assertEqual(data["later_closed_periods"], [])
        [row] = data["history"]
        self.assertEqual(
            set(row),
            {
                "id",
                "action",
                "user_name",
                "created_at",
                "reason",
                "caused_by_period",
                "outdated_periods",
            },
        )
        self.assertEqual(row["action"], "CLOSED")
        self.assertEqual(row["user_name"], "Ada Admin")
        self.assertIsNotNone(row["created_at"])
        self.assertIsNone(row["reason"])
        self.assertIsNone(row["caused_by_period"])
        self.assertEqual(row["outdated_periods"], [])

    def test_reopening_marks_later_months_outdated_and_names_the_cause(self) -> None:
        other = PeriodCloseFactory(company=self.company, period="2020-03", is_opening=False)
        self.close("2020-02", "2020-03", "2020-04")
        self.assertEqual(self.history("2020-02")["later_closed_periods"], ["2020-03", "2020-04"])

        response = self.reopen("2020-02", reason="Missed expense")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = self.history("2020-02")
        self.assertEqual(data["later_closed_periods"], [])
        reopened = data["history"][0]
        self.assertEqual(reopened["action"], "REOPENED")
        self.assertEqual(reopened["user_name"], "Ada Admin")
        self.assertEqual(reopened["reason"], "Missed expense")
        self.assertIsNone(reopened["caused_by_period"])
        self.assertEqual(reopened["outdated_periods"], ["2020-03", "2020-04"])
        for period in ("2020-03", "2020-04"):
            marked, closed = self.history(period)["history"]
            self.assertEqual(closed["action"], "CLOSED")
            self.assertEqual(marked["action"], "MARKED_OUTDATED")
            self.assertEqual(marked["user_name"], "Ada Admin")
            self.assertEqual(marked["caused_by_period"], "2020-02")
            self.assertIsNone(marked["reason"])
            self.assertEqual(marked["outdated_periods"], [])
        self.assertEqual(self.history("2020-03", other.business_entity)["history"], [])

    def test_each_reopen_of_the_same_month_lists_only_its_own_outdated_months(self) -> None:
        self.close("2020-02", "2020-03")
        self.reopen("2020-02", reason="First fix")
        self.close("2020-02", "2020-03", "2020-04")
        self.reopen("2020-02", reason="Second fix")

        rows = self.history("2020-02")["history"]

        self.assertEqual(
            [(row["action"], row["reason"], row["outdated_periods"]) for row in rows],
            [
                ("REOPENED", "Second fix", ["2020-03", "2020-04"]),
                ("CLOSED", None, []),
                ("REOPENED", "First fix", ["2020-03"]),
                ("CLOSED", None, []),
            ],
        )

    def test_reopen_without_a_valid_reason_changes_nothing(self) -> None:
        self.close("2020-02", "2020-03")
        bodies: list[dict[str, str]] = [
            {},
            {"reason": ""},
            {"reason": "   "},
            {"reason": "x" * 501},
        ]

        for body in bodies:
            with self.subTest(body=body):
                response = self.reopen("2020-02", **body)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("reason", response.data)

        for period in ("2020-02", "2020-03"):
            close = PeriodClose.objects.get(business_entity=self.entity, period=period)
            self.assertEqual(close.status, PeriodClose.Status.CLOSED)
            self.assertEqual(close.balances.count(), 1)
            self.assertEqual([row["action"] for row in self.history(period)["history"]], ["CLOSED"])

    def test_reason_is_trimmed_before_the_length_limit(self) -> None:
        self.close("2020-02")

        response = self.reopen("2020-02", reason=f"  {'x' * 500}  ")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.history("2020-02")["history"][0]["reason"], "x" * 500)

    def test_report_readers_can_read_history_of_own_company_only(self) -> None:
        viewer = UserFactory()
        UserProfileFactory(user=viewer, company=self.company, role="viewer")
        self.client.force_authenticate(user=viewer)

        self.history("2020-02")
        self.history("2020-02", BusinessEntityFactory(), expected=404)
        self.history("2020-13", expected=400)

    def test_later_closed_months_skip_opening_imported_and_other_entities(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        for period, extra in (
            ("2020-02", {}),
            ("2020-06", {}),
            ("2020-03", {}),
            ("2020-04", {"snapshot": {"retroloaded": True}}),
            ("2020-05", {"is_opening": True}),
        ):
            PeriodCloseFactory(
                company=self.company,
                business_entity=entity,
                period=period,
                **{"is_opening": False, **extra},
            )
        PeriodCloseFactory(company=self.company, period="2020-07", is_opening=False)

        data = self.history("2020-02", entity)

        self.assertEqual(data["later_closed_periods"], ["2020-03", "2020-06"])

    def test_months_closed_before_history_existed_have_no_history(self) -> None:
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2020-02", is_opening=False
        )

        self.assertEqual(self.history("2020-02")["history"], [])

    def test_history_query_count_does_not_grow_with_rows(self) -> None:
        self.close("2020-02", "2020-03")
        self.reopen("2020-02", reason="First fix")
        with CaptureQueriesContext(connection) as few:
            self.history("2020-02")
        for _ in range(3):
            self.close("2020-02", "2020-03")
            self.reopen("2020-02", reason="Another fix")

        with CaptureQueriesContext(connection) as many:
            self.history("2020-02")

        self.assertEqual(len(many), len(few))


class StockReceivedAfterSaleWarningTest(MonthEndStockTestCase):
    """Stock received on 5 April, sold with a March date."""

    def setUp(self) -> None:
        super().setUp()
        self.receive(self.order(), date(2026, 4, 5), 10)
        self.account = self.opening("2026-02")

    def warned(self, period: str = "2026-03") -> list[dict[str, Any]]:
        response = self.client.get(
            "/finance/periods/close-check/",
            {"scope": f"entity:{self.entity.pk}", "period": period},
        )
        self.assertEqual(response.status_code, 200, response.data)
        return [
            row for row in response.data["warnings"] if row["code"] == "stock_received_after_sale"
        ]

    def test_sale_before_the_stock_arrived_warns_and_the_month_still_closes(self) -> None:
        order = self.sell(2, MARCH)
        order.refresh_from_db()

        self.assertEqual(order.status, SalesOrder.OrderStatus.CONFIRMED)
        self.assertEqual(
            self.warned(),
            [
                {
                    "code": "stock_received_after_sale",
                    "order": str(order.pk),
                    "order_number": order.order_number,
                    "confirmed_at": MARCH.isoformat(),
                    "products": [self.variant.product.name],
                }
            ],
        )
        self.close("2026-03", self.account)

    def test_stock_received_on_the_day_of_the_sale_does_not_warn(self) -> None:
        self.sell(2, datetime(2026, 4, 5, 12, tzinfo=timezone.utc))

        self.assertEqual(self.warned("2026-04"), [])

    def test_sale_cancelled_before_the_cutoff_does_not_warn(self) -> None:
        SalesOrderService().cancel_order(self.sell(2, MARCH), MARCH + timedelta(days=1))

        self.assertEqual(self.warned(), [])

    def test_sale_cancelled_in_the_next_month_still_warns_for_its_month(self) -> None:
        order = self.sell(2, MARCH)
        SalesOrderService().cancel_order(order, APRIL)

        self.assertEqual([row["order"] for row in self.warned()], [str(order.pk)])
        self.assertEqual(self.warned("2026-04"), [])

    def test_sale_returned_in_the_next_month_still_warns_for_its_month(self) -> None:
        order = self.sell(1, MARCH)
        self.return_one(order, APRIL)

        self.assertEqual([row["order"] for row in self.warned()], [str(order.pk)])

    def test_another_entitys_sale_does_not_warn(self) -> None:
        self.sell(2, MARCH, seller=BusinessEntityFactory(company=self.company))

        self.assertEqual(self.warned(), [])
