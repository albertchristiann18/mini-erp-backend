from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.finance.models import RecapCategory
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
    ShopeeIncomeEntryFactory,
)
from apps.inventory.models import StockMovement
from apps.inventory.tests.factories import StockMovementFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory, SalesReturnFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

WIB = ZoneInfo("Asia/Jakarta")


class PnlPerformanceTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity
        )
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)

    def report(self, start="2026-09", end="2026-09", scope=None):
        return self.client.get(
            "/finance/reports/pnl-performance/",
            {
                "scope": scope or f"entity:{self.entity.id}",
                "from": start,
                "to": end,
            },
        )

    def historical(self, entity, month, net, *, opening=False, totals=None):
        PeriodCloseFactory(
            company=self.company,
            business_entity=entity,
            period=month,
            is_opening=opening,
            status="CLOSED",
            snapshot={
                "retroloaded": True,
                "pnl_performance": {
                    "net": net,
                    "cogs_sales": "20",
                    "cogs_endorse": "5",
                    "operational": "4",
                    "marketing": "3",
                    "salary": "2",
                    "other_expense": "1",
                    "interest": "5",
                    "pl": "60",
                    **(totals or {}),
                },
            },
        )

    def sale(self, entity, channel, month, amount, cogs="0"):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=channel,
            confirmed_date=datetime(2026, month, 10, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(
            sales_order=order,
            business_entity=entity,
            line_total=Decimal(amount),
            actual_cogs_total=Decimal(cogs),
        )

    def test_endorsement_counts_in_its_event_month_not_its_entry_month(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        movement = StockMovementFactory(
            company=self.company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
            valuation_by_entity=[
                {"entity_id": str(self.entity.id), "quantity": -1, "amount": "-25"}
            ],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            cdate=datetime(2026, 8, 10, 12, tzinfo=WIB)
        )
        performance = self.report("2026-08", "2026-09")
        self.assertEqual([row["cogs"] for row in performance.data["months"]], ["0", "25"])
        for month, expected in (("2026-08", "0"), ("2026-09", "25")):
            statement = self.client.get(
                "/finance/reports/income-statement/",
                {"scope": f"entity:{self.entity.id}", "period": month},
            )
            cogs = next(line["amount"] for line in statement.data["lines"] if line["key"] == "cogs")
            self.assertEqual(cogs, expected)

    def test_live_range_uses_previous_month_and_zero_denominator(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        self.sale(self.entity, self.channel, 8, "100", "20")
        self.sale(self.entity, self.channel, 9, "150", "30")
        response = self.report("2026-09", "2026-11")
        self.assertEqual(response.status_code, 200)
        september, october, november = response.data["months"]
        self.assertEqual(
            (september["net"], september["cogs"], september["growth"]), ("150", "30", "0.5")
        )
        self.assertEqual((october["growth"], november["growth"]), ("-1", "0"))
        self.assertEqual(response.data["ratios"][0]["cogs_sales"], "0.2")
        self.assertEqual(response.data["ratios"][1]["cogs_sales"], "0")

    def test_live_range_uses_exact_custom_cutoffs_and_matches_income_statement(self):
        self.company.cutoff_day = 15
        self.company.cutoff_time = time(8, 30)
        self.company.save(update_fields=["cutoff_day", "cutoff_time"])
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        august = datetime(2026, 8, 15, 8, 30, tzinfo=WIB)
        september = datetime(2026, 9, 15, 8, 30, tzinfo=WIB)
        for moment, amount in (
            (august, "10"),
            (august + timedelta(microseconds=1), "20"),
            (september, "30"),
            (september + timedelta(microseconds=1), "40"),
        ):
            order = SalesOrderFactory(
                company=self.company, sales_channel=self.channel, confirmed_date=moment
            )
            SalesOrderItemFactory(
                sales_order=order, business_entity=self.entity, line_total=Decimal(amount)
            )
        response = self.report("2026-09", "2026-10")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["net"] for row in response.data["months"]], ["50", "40"])
        self.assertEqual(response.data["months"][0]["growth"], "4")
        for row in response.data["months"]:
            statement = self.client.get(
                "/finance/reports/income-statement/",
                {"scope": f"entity:{self.entity.id}", "period": row["month"]},
            )
            self.assertEqual(statement.status_code, 200)
            net = next(line["amount"] for line in statement.data["lines"] if line["key"] == "net")
            self.assertEqual(row["net"], net)

    def test_live_range_matches_income_statement_with_refunds_fees_and_wallet(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        for month in (9, 10):
            moment = datetime(2026, month, 10, 12, tzinfo=WIB)
            order = SalesOrderFactory(
                company=self.company, sales_channel=self.channel, confirmed_date=moment
            )
            SalesOrderItemFactory(
                sales_order=order,
                business_entity=self.entity,
                line_total=Decimal("100"),
                actual_cogs_total=Decimal("20"),
            )
            SalesReturnFactory(
                sales_order=order,
                status="APPROVED",
                refund_date=moment,
                refund_amount=Decimal("10"),
            )
            ShopeeIncomeEntryFactory(
                company=self.company,
                channel=self.channel,
                business_entity=self.entity,
                applied=True,
                occurred_at=moment,
                payload={
                    "marketplace_fee": "-5",
                    "seller_discounts": "-2",
                    "tax": "-1",
                    "return_cost": "-3",
                },
            )
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=moment,
                category=RecapCategory.OPERATIONAL,
                amount=Decimal("4"),
            )
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=moment,
                category=RecapCategory.SALES,
                subcategory=None,
                direction="IN",
                amount=Decimal("15"),
                go_live_sales_channel=self.channel,
            )
        with CaptureQueriesContext(connection) as single:
            self.assertEqual(self.report("2026-09", "2026-09").status_code, 200)
        with CaptureQueriesContext(connection) as multiple:
            response = self.report("2026-09", "2026-10")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(single), len(multiple))
        for row in response.data["months"]:
            statement = self.client.get(
                "/finance/reports/income-statement/",
                {"scope": f"entity:{self.entity.id}", "period": row["month"]},
            )
            self.assertEqual(statement.status_code, 200)
            lines = {line["key"]: line["amount"] for line in statement.data["lines"]}
            self.assertEqual(row["gross"], lines["gross"])
            self.assertEqual(row["net"], lines["net"])
            self.assertEqual(row["cogs"], lines["cogs"])
            self.assertEqual(row["pl"], lines["net_profit"])
            self.assertEqual(row["exp_interest"], lines["OPERATIONAL"])

    def test_historical_opening_keeps_gross_unknown_and_cached_profit(self):
        self.historical(self.entity, "2026-09", "100", opening=True)
        response = self.report()
        self.assertEqual(response.status_code, 200)
        row = response.data["months"][0]
        self.assertEqual(
            (row["gross"], row["net"], row["cogs"], row["exp_interest"], row["pl"]),
            (None, "100", "25", "15", "60"),
        )
        self.assertTrue(row["retroloaded"])
        self.assertEqual(response.data["ratios"][0]["cogs_endorse"], "0.05")

    def test_historical_cached_totals_override_component_sums(self):
        self.historical(
            self.entity, "2026-09", "100", opening=True, totals={"cogs": "26", "exp_interest": "17"}
        )
        response = self.report()
        self.assertEqual(
            (response.data["months"][0]["cogs"], response.data["months"][0]["exp_interest"]),
            ("26", "17"),
        )
        self.assertEqual(response.data["ratios"][0]["cogs_sales"], "0.2")

    def test_historical_entity_growth_uses_cached_value(self):
        self.historical(self.entity, "2026-09", "100", opening=True, totals={"growth": "0.25"})
        self.assertEqual(self.report().data["months"][0]["growth"], "0.25")
        company = self.report(scope="company").data["months"][0]
        self.assertEqual(company["growth"], "0")
        self.assertEqual(company["entities"][0]["growth"], "0.25")

    def test_brand_and_company_sum_before_dividing_and_keep_unknown_gross(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        self.historical(self.entity, "2026-09", "100", opening=True)
        self.historical(other, "2026-09", "300", opening=True)
        for scope in (f"brand:{self.entity.brand_id}", "company"):
            response = self.report(scope=scope)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["months"][0]["net"], "400")
            self.assertIsNone(response.data["months"][0]["gross"])
            self.assertEqual(response.data["ratios"][0]["cogs_sales"], "0.1")
            self.assertEqual(len(response.data["months"][0]["entities"]), 2)

    def test_mixed_historical_and_live_gross_is_unknown(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=other, display_name="Other connection"
        )
        self.historical(self.entity, "2026-09", "100", opening=True)
        PeriodCloseFactory(company=self.company, business_entity=other, period="2025-12")
        self.sale(other, channel, 9, "200")
        response = self.report(scope="company")
        self.assertEqual(response.data["months"][0]["net"], "300")
        self.assertIsNone(response.data["months"][0]["gross"])

    def test_closed_month_uses_frozen_values_while_open_month_is_live(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        self.historical(self.entity, "2026-09", "100")
        self.sale(self.entity, self.channel, 9, "900")
        self.sale(self.entity, self.channel, 10, "150")
        response = self.report("2026-09", "2026-10")
        self.assertEqual([row["net"] for row in response.data["months"]], ["100", "150"])
        self.assertEqual(response.data["months"][1]["growth"], "0.5")

    def test_closed_live_period_uses_frozen_sales_and_endorsement_components(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        values = {
            "gross": "100",
            "net": "90",
            "cogs": "30",
            "OPERATIONAL": "4",
            "MARKETING": "3",
            "SALARY": "2",
            "OTHERS": "1",
            "LOAN_INTEREST": "5",
            "net_profit": "45",
        }
        lines = [
            {
                "key": key,
                "amount": amount,
                "entities": [{"entity": str(self.entity.id), "amount": amount}],
            }
            for key, amount in values.items()
        ]
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={
                "income_statement_exact": {"lines": lines},
                "sales_expenses_exact": {"channels": [], "expenses": []},
                "cogs_sales": {"summaries": {"channel": {"confirmed_cogs": "20"}}},
            },
        )
        self.sale(self.entity, self.channel, 9, "900", "200")
        response = self.report()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["months"][0]["net"], "90")
        self.assertEqual(response.data["ratios"][0]["cogs_sales"], "0.2222222222222222222222222222")
        self.assertEqual(
            response.data["ratios"][0]["cogs_endorse"], "0.1111111111111111111111111111"
        )

    def test_invalid_range_and_cross_company_scope(self):
        self.assertEqual(self.report("2026-10", "2026-09").status_code, 400)
        self.assertEqual(self.report("2026-13", "2026-12").status_code, 400)
        self.assertEqual(self.report("2016-01", "2026-01").status_code, 400)
        foreign = BusinessEntityFactory()
        self.assertEqual(self.report(scope=f"entity:{foreign.id}").status_code, 404)
        self.assertEqual(self.report(scope=f"brand:{foreign.brand_id}").status_code, 404)

    def test_default_range_includes_twelve_months(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        response = self.client.get(
            "/finance/reports/pnl-performance/",
            {
                "scope": f"entity:{self.entity.id}",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["months"]), 12)
        self.assertEqual(response.data["months"][0]["month"], response.data["from"])
        self.assertEqual(response.data["months"][-1]["month"], response.data["to"])

    def test_non_historical_entity_requires_openings(self):
        self.assertEqual(self.report().status_code, 409)

    def test_query_count_does_not_grow_per_entity(self):
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        with CaptureQueriesContext(connection) as single:
            self.assertEqual(self.report(scope="company").status_code, 200)
        for _ in range(3):
            entity = BusinessEntityFactory(company=self.company)
            PeriodCloseFactory(company=self.company, business_entity=entity, period="2025-12")
        with CaptureQueriesContext(connection) as multiple:
            self.assertEqual(self.report(scope="company").status_code, 200)
        self.assertLessEqual(len(multiple), len(single) + 1)
