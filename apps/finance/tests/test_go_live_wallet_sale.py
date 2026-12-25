from datetime import datetime, time, timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from rest_framework.test import APITestCase

from apps.finance.models import RecapCategory, RecapTransaction
from apps.finance.services.go_live_wallet_service import go_live_wallet_sales
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.models import SalesOrder, SalesOrderCogsDetail
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class GoLiveWalletSaleTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory(cutoff_day=30, cutoff_time=time(22))
        self.entity = BusinessEntityFactory(company=self.company)
        self.wallet = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, cash_account=self.wallet
        )
        self.opening = PeriodCloseFactory(company=self.company, business_entity=self.entity)
        self.balance = PeriodCloseBalanceFactory(
            company=self.company, period_close=self.opening, cash_account=self.wallet
        )

    def load(self, **overrides):
        options = {
            "company": str(self.company.pk),
            "entity": str(self.entity.pk),
            "channel": str(self.channel.pk),
            "amount": "120.50",
            "stdout": StringIO(),
        }
        options.update(overrides)
        call_command("import_go_live_wallet_sale", **options)
        return options["stdout"].getvalue()

    def test_command_books_single_sales_row_and_exact_retry_is_noop(self):
        self.assertIn("Created", self.load())
        self.assertIn("Already imported", self.load())
        row = RecapTransaction.objects.get()
        self.assertEqual(row.amount, Decimal("120.50"))
        self.assertEqual(row.occurred_at, datetime(2026, 10, 1, tzinfo=COMPANY_TZ))
        self.assertEqual(row.category, RecapCategory.SALES)
        self.assertEqual(row.direction, RecapTransaction.Direction.IN)
        self.assertTrue(row.is_system)
        self.assertEqual(row.cash_account_id, self.wallet.pk)
        self.assertEqual(row.go_live_sales_channel_id, self.channel.pk)
        self.assertIsNone(row.shopee_income_entry_id)
        self.assertFalse(SalesOrder.objects.exists())
        self.assertFalse(SalesOrderCogsDetail.objects.exists())
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.amount, Decimal("0.00"))
        with self.assertRaises(CommandError):
            self.load(amount="121.00")
        self.assertEqual(RecapTransaction.objects.count(), 1)

    def test_retry_rejects_channel_or_wallet_change(self):
        self.load()
        other = MarketplaceConnectionFactory(
            company=self.company,
            business_entity=self.entity,
            cash_account=self.wallet,
            display_name="Other",
        )
        with self.assertRaises(CommandError):
            self.load(channel=str(other.pk))
        self.channel.cash_account = CashAccountFactory(
            company=self.company, business_entity=self.entity
        )
        self.channel.save()
        with self.assertRaises(CommandError):
            self.load()
        self.assertEqual(RecapTransaction.objects.count(), 1)

    def test_command_rejects_invalid_amounts_and_foreign_or_inactive_channels(self):
        for amount in ("0", "-1", "1.001", "NaN", "Infinity", "10000000000000000", "bad"):
            with self.subTest(amount=amount), self.assertRaises(CommandError):
                self.load(amount=amount)
        foreign = MarketplaceConnectionFactory()
        with self.assertRaises(CommandError):
            self.load(channel=str(foreign.pk))
        foreign_entity = BusinessEntityFactory()
        with self.assertRaises(CommandError):
            self.load(entity=str(foreign_entity.pk))
        self.channel.is_active = False
        self.channel.save()
        with self.assertRaises(CommandError):
            self.load()
        self.assertFalse(RecapTransaction.objects.exists())

    def test_rejects_inactive_and_foreign_wallets(self):
        self.wallet.is_active = False
        self.wallet.save()
        with self.assertRaises(CommandError):
            self.load()
        self.channel.cash_account = CashAccountFactory()
        self.channel.save()
        with self.assertRaises(CommandError):
            self.load()
        self.assertFalse(RecapTransaction.objects.exists())

    def test_command_requires_opening_zero_balance_and_open_first_period(self):
        self.balance.amount = Decimal("1.00")
        self.balance.save()
        with self.assertRaises(CommandError):
            self.load()
        self.balance.delete()
        with self.assertRaises(CommandError):
            self.load()
        self.opening.delete()
        with self.assertRaises(CommandError):
            self.load()
        opening = PeriodCloseFactory(company=self.company, business_entity=self.entity)
        PeriodCloseBalanceFactory(
            company=self.company, period_close=opening, cash_account=self.wallet
        )
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-10", is_opening=False
        )
        with self.assertRaises(CommandError):
            self.load()
        self.assertFalse(RecapTransaction.objects.exists())

    def test_midnight_cutoff_still_books_inside_first_live_period(self):
        self.company.cutoff_time = time.min
        self.company.save()
        self.load()
        row = RecapTransaction.objects.get()
        self.assertEqual(row.occurred_at, datetime(2026, 10, 1, tzinfo=COMPANY_TZ))

    def test_selector_uses_recorded_channel_and_excludes_ordinary_sales(self):
        self.load()
        row = RecapTransaction.objects.get()
        RecapTransactionFactory(
            company=self.company,
            cash_account=self.wallet,
            occurred_at=row.occurred_at,
            category=RecapCategory.SALES,
            subcategory=None,
            direction=RecapTransaction.Direction.IN,
            is_system=True,
        )
        self.channel.cash_account = None
        self.channel.save()
        start, end = period_bounds(self.company, "2026-10")
        rows = list(go_live_wallet_sales(self.company, [self.entity], start, end))
        self.assertEqual([item.pk for item in rows], [row.pk])
        self.assertEqual(rows[0].go_live_sales_channel_id, self.channel.pk)
        self.assertFalse(
            go_live_wallet_sales(self.company, [self.entity], end, end + timedelta(days=1))
        )

    def test_wallet_sale_ties_recap_reports_and_cogs_without_receivable(self):
        self.load()
        RecapTransactionFactory(
            company=self.company,
            cash_account=self.wallet,
            occurred_at=datetime(2026, 10, 1, tzinfo=COMPANY_TZ),
            category=RecapCategory.SALES,
            subcategory=None,
            direction=RecapTransaction.Direction.IN,
            amount=Decimal("77"),
            is_system=True,
        )
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)
        params = {"scope": f"entity:{self.entity.pk}", "period": "2026-10"}

        recap = self.client.get("/finance/recap/", params)
        self.assertEqual(recap.status_code, 200)
        self.assertEqual(Decimal(recap.data["totals"]["in"]), Decimal("197.50"))
        self.assertEqual(len(recap.data["results"]), 2)

        statement = self.client.get("/finance/reports/income-statement/", params)
        self.assertEqual(statement.status_code, 200)
        lines = {row["key"]: row["amount"] for row in statement.data["lines"]}
        self.assertEqual((lines["gross"], lines["net"], lines["cogs"]), ("121", "121", "0"))

        performance = self.client.get(
            "/finance/reports/pnl-performance/",
            {
                "scope": params["scope"],
                "from": "2026-10",
                "to": "2026-10",
            },
        )
        self.assertEqual(performance.status_code, 200)
        self.assertEqual(performance.data["months"][0]["gross"], "121")
        self.assertEqual(performance.data["ratios"][0]["cogs_sales"], "0")

        register = self.client.get("/finance/cogs-sales/", params)
        self.assertEqual(register.status_code, 200)
        summary = register.data["summary"]
        self.assertEqual((summary["gross"], summary["cogs"]), ("121", "0"))
        self.assertEqual(summary["pre_go_live_release_gross"], "0")
        self.assertEqual(register.data["count"], 1)
        row = register.data["results"][0]
        self.assertEqual(
            (row["event"], row["gross"], row["cogs"], row["refund"]),
            ("PRE_GO_LIVE_RELEASE", "121", "0", None),
        )
        self.assertEqual(
            (row["confirmed"], row["order_id"], row["order_number"], row["sku"]),
            (None, None, None, None),
        )

        position = self.client.get("/finance/reports/financial-position/", params)
        self.assertEqual(position.status_code, 200)
        receivable = next(
            row for row in position.data["assets"] if row["key"] == "sales_receivable"
        )
        self.assertEqual(receivable["amount"], "0")
