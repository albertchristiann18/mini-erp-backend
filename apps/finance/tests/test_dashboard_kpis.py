from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.finance.models import AccountsPayable, RecapCategory
from apps.finance.services.dashboard_service import dashboard_kpis
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    AccountsReceivableFactory,
    CashAccountFactory,
    RecapTransactionFactory,
    ShopeeIncomeEntryFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory, SalesReturnFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

WIB = ZoneInfo("Asia/Jakarta")


class DashboardKpisTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity
        )
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)

    def dashboard(self, start="2026-09-15", end="2026-11-01", **extra):
        return self.client.get(
            "/finance/dashboard-kpis/", {"start_date": start, "end_date": end, **extra}
        )

    def test_calendar_range_profit_balances_and_company_scope(self):
        start = datetime(2026, 9, 15, tzinfo=WIB)
        end = datetime(2026, 11, 1, 23, 59, 59, 999999, tzinfo=WIB)
        order = SalesOrderFactory(
            company=self.company, sales_channel=self.channel, confirmed_date=start
        )
        SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            line_total=Decimal("100.50"),
            actual_cogs_total=Decimal("40"),
        )
        SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            line_total=Decimal("20"),
            actual_cogs_total=Decimal("5"),
        )
        SalesReturnFactory(
            sales_order=order, status="APPROVED", refund_date=end, refund_amount=Decimal("10")
        )
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        RecapTransactionFactory(
            company=self.company,
            cash_account=account,
            occurred_at=end,
            category=RecapCategory.LOAN_INTEREST,
            amount=Decimal("2.50"),
        )
        for moment in (start - timedelta(microseconds=1), end + timedelta(microseconds=1)):
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=moment,
                amount=Decimal("999"),
            )
        AccountsPayableFactory(
            company=self.company,
            total_amount=Decimal("50"),
            paid_amount=Decimal("15"),
            status=AccountsPayable.PaymentStatus.PARTIAL,
        )
        AccountsReceivableFactory(
            company=self.company, expected_amount=Decimal("80"), settled_amount=Decimal("20")
        )
        foreign = CompanyFactory()
        AccountsPayableFactory(company=foreign, total_amount=Decimal("999"))
        foreign_entity = BusinessEntityFactory(company=foreign)
        foreign_order = SalesOrderFactory(company=foreign, confirmed_date=start)
        SalesOrderItemFactory(
            sales_order=foreign_order, business_entity=foreign_entity, line_total=Decimal("999")
        )
        result = self.dashboard(company=str(foreign.pk))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.data,
            {
                "total_revenue": "110.50",
                "total_expenses": "2.50",
                "gross_profit": "65.50",
                "net_profit": "63.00",
                "outstanding_payables": "35.00",
                "outstanding_receivables": "60.00",
                "total_orders": 1,
                "monthly_revenue": [
                    {"month": "2026-09", "revenue": "120.50", "expenses": "0"},
                    {"month": "2026-10", "revenue": "0", "expenses": "0"},
                    {"month": "2026-11", "revenue": "-10.00", "expenses": "2.50"},
                ],
            },
        )
        other_range = self.dashboard("2025-01-01", "2025-01-01")
        self.assertEqual(other_range.data["outstanding_payables"], "35.00")
        self.assertEqual(other_range.data["outstanding_receivables"], "60.00")

    def test_invalid_dates_and_authentication(self):
        for params in (
            {},
            {"start_date": "bad", "end_date": "2026-01-01"},
            {"start_date": "2026-02-01", "end_date": "2026-01-01"},
        ):
            self.assertEqual(self.client.get("/finance/dashboard-kpis/", params).status_code, 400)
        self.client.force_authenticate(user=UserFactory())
        self.assertEqual(self.dashboard().status_code, 403)
        self.client.force_authenticate(user=None)
        self.assertIn(self.dashboard().status_code, (401, 403))

    def test_cancellation_and_marketplace_fees_follow_recognition_dates(self):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            confirmed_date=datetime(2026, 9, 1, 12, tzinfo=WIB),
            cancelled_date=datetime(2026, 10, 1, 12, tzinfo=WIB),
        )
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            line_total=Decimal("100"),
            actual_cogs_total=Decimal("40"),
        )
        order.cancellation_cogs = [{"item_id": str(item.id), "total_cost": "40"}]
        order.save(update_fields=["cancellation_cogs"])
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            business_entity=self.entity,
            applied=True,
            occurred_at=datetime(2026, 9, 2, 12, tzinfo=WIB),
            payload={
                "marketplace_fee": "-5",
                "seller_discounts": "-2",
                "tax": "-1",
                "return_cost": "-3",
            },
        )
        result = dashboard_kpis(self.company, date(2026, 9, 1), date(2026, 10, 31))
        self.assertEqual(Decimal(result["total_revenue"]), Decimal("-11"))
        self.assertEqual(Decimal(result["gross_profit"]), Decimal("-11"))
        self.assertEqual(result["total_orders"], 1)
        self.assertEqual(Decimal(result["monthly_revenue"][0]["revenue"]), Decimal("89"))
        self.assertEqual(Decimal(result["monthly_revenue"][1]["revenue"]), Decimal("-100"))

    def test_supported_date_and_month_boundaries(self):
        rejected = self.dashboard("0001-01-01", "0001-01-01")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("start_date", rejected.data)
        self.assertEqual(self.dashboard("0001-01-02", "0001-01-02").status_code, 200)
        self.assertEqual(self.dashboard("9999-12-31", "9999-12-31").status_code, 200)
        allowed = self.dashboard("2020-01-31", "2029-12-01")
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(len(allowed.data["monthly_revenue"]), 120)
        rejected = self.dashboard("2020-01-31", "2030-01-01")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("end_date", rejected.data)

    def test_query_count_does_not_grow_with_months(self):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            confirmed_date=datetime(2026, 1, 15, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=self.entity)
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        RecapTransactionFactory(
            company=self.company,
            cash_account=account,
            occurred_at=datetime(2026, 1, 15, 12, tzinfo=WIB),
        )
        with CaptureQueriesContext(connection) as short:
            dashboard_kpis(self.company, date(2026, 1, 1), date(2026, 1, 31))
        with CaptureQueriesContext(connection) as long:
            dashboard_kpis(self.company, date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual(len(short), len(long))

    def test_legacy_dashboard_remains_available(self):
        self.assertEqual(self.client.get("/reports/dashboard/").status_code, 200)
