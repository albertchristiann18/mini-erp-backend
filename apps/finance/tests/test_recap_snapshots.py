from decimal import Decimal

from apps.finance.models import RecapCategory, RecapTransaction
from apps.finance.recap_snapshots import build_recap_snapshot
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
)
from apps.finance.tests.test_recap import RecapBase, at
from apps.marketplace.tests.factories import BusinessEntityFactory


class FrozenRecapTest(RecapBase):
    def test_company_combines_frozen_and_live_rows_and_account_balance(self) -> None:
        first = self.row(occurred_at=at(5), direction="OUT", amount=Decimal("100.00"))
        snapshot = build_recap_snapshot(self.company, self.entity, "2026-09")
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={"recap": snapshot},
        )
        RecapTransaction.objects.filter(pk=first.pk).update(amount=Decimal("900.00"))
        other = BusinessEntityFactory(company=self.company)
        account = CashAccountFactory(company=self.company, business_entity=other)
        live = self.row(
            cash_account=account, occurred_at=at(10), direction="OUT", amount=Decimal("200.00")
        )
        response = self.client.get(self.list_url(scope="company"))
        self.assertEqual(
            [row["id"] for row in response.data["results"]], [str(live.id), str(first.id)]
        )
        self.assertEqual(Decimal(response.data["totals"]["out"]), Decimal("300.00"))
        response = self.client.get(self.list_url(scope="company", account=str(self.bank.pk)))
        self.assertEqual(response.data["scope"], "company")
        self.assertEqual(Decimal(response.data["closing"]), Decimal("999900.00"))
        self.assertEqual(Decimal(response.data["results"][0]["balance"]), Decimal("999900.00"))

    def test_closed_recap_keeps_rows_and_calculates_filtered_running_balance(self) -> None:
        first = self.row(
            occurred_at=at(5),
            category=RecapCategory.OPERATIONAL,
            direction="OUT",
            amount=Decimal("100.00"),
        )
        self.row(
            occurred_at=at(10),
            category=RecapCategory.OPERATIONAL,
            direction="OUT",
            amount=Decimal("200.00"),
        )
        snapshot = build_recap_snapshot(self.company, self.entity, "2026-09")
        close = PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={"recap": snapshot},
        )
        PeriodCloseBalanceFactory(
            company=self.company,
            period_close=close,
            cash_account=self.bank,
            amount=Decimal("999650.00"),
        )
        RecapTransaction.objects.filter(pk=first.pk).update(amount=Decimal("900.00"))
        response = self.client.get(self.list_url(account=str(self.bank.pk)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.data["closing"]), Decimal("999700.00"))
        self.assertEqual(Decimal(response.data["difference"]), Decimal("-50.00"))
        response = self.client.get(self.list_url(account=str(self.bank.pk), date_from="2026-09-06"))
        self.assertEqual(Decimal(response.data["opening"]), Decimal("999900.00"))
        self.assertEqual(Decimal(response.data["results"][0]["balance"]), Decimal("999700.00"))
