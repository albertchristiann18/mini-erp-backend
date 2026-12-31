"""Financial Position of a month whose earlier months are not closed."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.finance.models import (
    CashAccount,
    PeriodClose,
    PurchaseOrderUpcomingEntry,
    RecapCategory,
    RecapTransaction,
)
from apps.finance.period_snapshots import build_period_snapshot
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    CashAccountFactory,
    IntercompanyFifoPostingFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
    ShopeeIncomeEntryFactory,
)
from apps.finance.tests.test_financial_position import UpcomingFactory
from apps.inventory.models import StockMovement, StockValueEntry
from apps.inventory.tests.factories import StockMovementFactory, StockValueEntryFactory
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import (
    BrandFactory,
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
)
from apps.purchasing.tests.factories import PurchaseOrderDetailFactory, PurchaseOrderFactory
from apps.sales.models import SalesOrder, SalesReturn
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory, SalesReturnFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory
from core.models import UserProfile

URL = "/finance/reports/financial-position/"
IN = RecapTransaction.Direction.IN
OUT = RecapTransaction.Direction.OUT

# December 2025, with every carried line non-zero.
DECEMBER_ASSETS = {
    "cash": "10950",
    "sales_receivable": "900",
    "inventory": "450",
    "upcoming_inventory": "150",
    "equipment": "1200",
    "loans_given": "500",
    "other_receivable": "0",
    "total": "14150",
}
DECEMBER_LIABILITIES = {
    "other_payable": "0",
    "supplier_payable": "400",
    "loans": "3000",
    "capital": "10000",
    "retained_earnings": "750",
    "total": "14150",
    "difference": "0",
}
# December's ending plus January: -100 expense, -300 equipment, +1000 loan, +2000 capital,
# +40 unreleased sale, -50 lent to Entity B.
JANUARY_ASSETS = {
    **DECEMBER_ASSETS,
    "cash": "13500",
    "sales_receivable": "940",
    "equipment": "1500",
    "loans_given": "550",
    "total": "17090",
}
JANUARY_LIABILITIES = {
    **DECEMBER_LIABILITIES,
    "loans": "4000",
    "capital": "12000",
    "retained_earnings": "690",
    "total": "17090",
}


def at(year: int, month: int, day: int = 10) -> datetime:
    return datetime(year, month, day, 12, tzinfo=COMPANY_TZ)


DECEMBER, JANUARY, FEBRUARY = at(2025, 12), at(2026, 1), at(2026, 2)


class OpenMonthTestCase(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.brand = BrandFactory(company=self.company)
        self.a, self.b = self.entity("Entity A"), self.entity("Entity B")
        self.channel = MarketplaceConnectionFactory(company=self.company, business_entity=self.a)
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role=UserProfile.ROLE_FINANCE)
        self.client.force_authenticate(user=user)

    def entity(self, name: str) -> BusinessEntity:
        entity = BusinessEntityFactory(company=self.company, brand=self.brand, name=name)
        CashAccountFactory(company=self.company, business_entity=entity, name="Bank")
        return entity

    def account(self, entity: BusinessEntity) -> CashAccount:
        return CashAccount.objects.get(business_entity=entity, name="Bank")

    def cash(
        self,
        moment: datetime,
        category: str,
        direction: str,
        amount: str,
        entity: BusinessEntity | None = None,
        **kwargs: Any,
    ) -> None:
        if category in (RecapCategory.EQUITY, RecapCategory.LOAN):
            kwargs = {"subcategory": None, "label": "Owner", **kwargs}
        RecapTransactionFactory(
            company=self.company,
            cash_account=self.account(entity or self.a),
            occurred_at=moment,
            category=category,
            direction=direction,
            amount=Decimal(amount),
            **kwargs,
        )

    def lend(self, moment: datetime, amount: str) -> None:
        """Entity A lends Entity B."""
        rows = [
            RecapTransactionFactory(
                company=self.company,
                cash_account=self.account(entity),
                occurred_at=moment,
                category=RecapCategory.TRANSFER,
                subcategory=None,
                direction=direction,
                amount=Decimal(amount),
                purpose=RecapTransaction.Purpose.LOAN,
            )
            for entity, direction in ((self.a, OUT), (self.b, IN))
        ]
        for row, pair in (rows, rows[::-1]):
            row.transfer_pair = pair
        RecapTransaction.objects.bulk_update(rows, ["transfer_pair"])

    def sale(self, moment: datetime, amount: str) -> SalesOrder:
        """A confirmed sale of Entity A that no release has paid yet."""
        order: SalesOrder = SalesOrderFactory(
            company=self.company, sales_channel=self.channel, confirmed_date=moment
        )
        SalesOrderItemFactory(sales_order=order, business_entity=self.a, line_total=Decimal(amount))
        return order

    def stock_adjustment(self, moment: datetime, period: str, amount: str) -> None:
        movement = StockMovementFactory(
            company=self.company,
            movement_type=StockMovement.MovementType.ADJUSTMENT,
            reason=StockMovement.AdjustmentReason.ADJUSTMENT,
            valuation_by_entity=[{"entity_id": str(self.a.pk), "amount": amount}],
        )
        StockMovement.objects.filter(pk=movement.pk).update(occurred_at=moment)
        StockValueEntryFactory(
            owner=self.a,
            source_id=str(movement.pk),
            cause=StockValueEntry.Cause.ADJUSTMENT,
            remaining_cost=Decimal(amount),
            received_cost=Decimal("0"),
            occurred_at=moment,
            owner_period=period,
        )

    def december(self) -> None:
        self.cash(DECEMBER, RecapCategory.EQUITY, IN, "10000")
        self.cash(DECEMBER, RecapCategory.LOAN, IN, "3000", label="Bank BCA")
        self.lend(DECEMBER, "500")
        self.cash(DECEMBER, RecapCategory.EQUIPMENT, OUT, "1200")
        self.cash(DECEMBER, RecapCategory.OPERATIONAL, OUT, "200")
        self.sale(DECEMBER, "900")
        self.stock_adjustment(DECEMBER, "2025-12", "50")
        # 400 of goods received and not paid: Inventory and Supplier Payable.
        received = PurchaseOrderFactory(company=self.company, buying_entity=self.a)
        detail = PurchaseOrderDetailFactory(company=self.company, purchase_order=received)
        AccountsPayableFactory(company=self.company, purchase_order=received)
        StockValueEntryFactory(
            owner=self.a,
            purchase_order_detail=detail,
            cause=StockValueEntry.Cause.RECEIPT,
            remaining_cost=Decimal("400"),
            received_cost=Decimal("400"),
            occurred_at=DECEMBER,
            owner_period="2025-12",
        )
        # 150 paid for goods not received: Upcoming Inventory.
        UpcomingFactory(
            company=self.company,
            purchase_order=PurchaseOrderFactory(company=self.company, buying_entity=self.a),
            occurred_at=DECEMBER,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("150"),
        )
        self.cash(DECEMBER, RecapCategory.ORDER, OUT, "150")

    def january(self) -> None:
        self.cash(JANUARY, RecapCategory.OPERATIONAL, OUT, "100")
        self.cash(JANUARY, RecapCategory.EQUIPMENT, OUT, "300")
        self.cash(JANUARY, RecapCategory.LOAN, IN, "1000", label="Bank BCA")
        self.cash(JANUARY, RecapCategory.EQUITY, IN, "2000")
        self.sale(JANUARY, "40")
        self.lend(JANUARY, "50")

    def close(self, period: str, cash: str, entity: BusinessEntity | None = None) -> None:
        entity = entity or self.a
        close = PeriodCloseFactory(
            company=self.company,
            business_entity=entity,
            period=period,
            is_opening=False,
            status=PeriodClose.Status.CLOSED,
            snapshot=build_period_snapshot(self.company, entity, period),
        )
        PeriodCloseBalanceFactory(
            company=self.company,
            period_close=close,
            cash_account=self.account(entity),
            amount=Decimal(cash),
        )

    def openings(self, period: str, cash: str, entity: BusinessEntity, **snapshot: str) -> None:
        close = PeriodCloseFactory(
            company=self.company, business_entity=entity, period=period, snapshot=snapshot
        )
        PeriodCloseBalanceFactory(
            company=self.company,
            period_close=close,
            cash_account=self.account(entity),
            amount=Decimal(cash),
        )

    def position(self, period: str, scope: str = "") -> Any:
        response = self.client.get(URL, {"scope": scope or f"entity:{self.a.pk}", "period": period})
        self.assertEqual(response.status_code, 200, response.data)
        return response.json()

    def amounts(self, report: Any, section: str) -> dict[str, str]:
        return {row["key"]: row["amount"] for row in report[section]}

    def named(self, report: Any, key: str) -> dict[str, str]:
        """Non-zero Loans or Capital rows by name."""
        line = next(row for row in report["liabilities_equity"] if row["key"] == key)
        return {row["label"]: row["amount"] for row in line["rows"] if Decimal(row["amount"])}

    def figures(self, report: Any) -> tuple[Any, ...]:
        return (
            self.amounts(report, "assets"),
            self.amounts(report, "liabilities_equity"),
            report["re_statement"],
            self.named(report, "loans"),
            self.named(report, "capital"),
        )


class CarryFromOpenMonthTest(OpenMonthTestCase):
    def test_january_starts_from_open_december_and_closing_december_changes_nothing(self) -> None:
        self.december()
        self.january()

        december = self.position("2025-12")
        january = self.position("2026-01")

        self.assertEqual(self.amounts(december, "assets"), DECEMBER_ASSETS)
        self.assertEqual(self.amounts(december, "liabilities_equity"), DECEMBER_LIABILITIES)
        self.assertEqual(self.amounts(january, "assets"), JANUARY_ASSETS)
        self.assertEqual(self.amounts(january, "liabilities_equity"), JANUARY_LIABILITIES)
        self.assertEqual(
            january["re_statement"],
            {"opening": "750", "net_profit": "-60", "adjustment_inventory": "0", "closing": "690"},
        )
        self.assertEqual(self.named(january, "loans"), {"Bank BCA": "4000"})
        self.assertEqual(self.named(january, "capital"), {"Owner": "12000"})

        self.close("2025-12", "10950")

        self.assertEqual(self.figures(self.position("2026-01")), self.figures(january))

    def test_two_open_months_in_a_row_all_count(self) -> None:
        self.december()
        self.january()
        self.cash(FEBRUARY, RecapCategory.OPERATIONAL, OUT, "10")

        february = self.position("2026-02")

        self.assertEqual(
            self.amounts(february, "assets"),
            {**JANUARY_ASSETS, "cash": "13490", "total": "17080"},
        )
        self.assertEqual(
            february["re_statement"],
            {"opening": "690", "net_profit": "-10", "adjustment_inventory": "0", "closing": "680"},
        )

        self.close("2025-12", "10950")
        self.close("2026-01", "13500")

        self.assertEqual(self.figures(self.position("2026-02")), self.figures(february))

    def test_sales_released_or_cancelled_in_a_later_open_month_leave_the_receivable(
        self,
    ) -> None:
        released = self.sale(DECEMBER, "100")
        cancelled = self.sale(DECEMBER, "60")
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            sales_order=released,
            applied=True,
            occurred_at=JANUARY,
            payload={
                "gross": "100",
                "refund": "0",
                "marketplace_fee": "0",
                "seller_discounts": "0",
                "tax": "0",
                "return_cost": "0",
            },
        )
        cancelled.cancelled_date = JANUARY
        cancelled.save(update_fields=["cancelled_date"])

        reports = [self.position(period) for period in ("2025-12", "2026-01", "2026-02")]

        self.assertEqual(
            [self.amounts(report, "assets")["sales_receivable"] for report in reports],
            ["160", "0", "0"],
        )
        self.assertEqual(reports[2]["re_statement"]["opening"], "100")

        self.close("2025-12", "0")
        self.close("2026-01", "0")

        self.assertEqual(self.figures(self.position("2026-02")), self.figures(reports[2]))

    def test_reopened_and_outdated_months_count_with_their_live_amounts(self) -> None:
        self.december()
        self.january()
        for period, status in (
            ("2025-12", PeriodClose.Status.OPEN),
            ("2026-01", PeriodClose.Status.STALE),
        ):
            PeriodCloseFactory(
                company=self.company,
                business_entity=self.a,
                period=period,
                is_opening=False,
                status=status,
                snapshot={"equipment": "9999", "retained_earnings": "9999"},
            )

        february = self.position("2026-02")

        self.assertEqual(self.amounts(february, "assets"), JANUARY_ASSETS)
        self.assertEqual(self.amounts(february, "liabilities_equity"), JANUARY_LIABILITIES)

    def test_records_on_a_closed_months_end_are_not_added_to_its_frozen_amounts(self) -> None:
        cutoff = period_bounds(self.company, "2025-12")[1]
        self.cash(DECEMBER, RecapCategory.EQUITY, IN, "1000")
        self.cash(DECEMBER, RecapCategory.OPERATIONAL, OUT, "40")
        self.cash(cutoff, RecapCategory.EQUITY, IN, "500")
        self.cash(cutoff, RecapCategory.LOAN, IN, "300", label="Bank BCA")
        self.cash(cutoff, RecapCategory.EQUIPMENT, OUT, "200")
        self.cash(cutoff, RecapCategory.OPERATIONAL, OUT, "7")
        self.close("2025-12", "1553")
        self.cash(JANUARY, RecapCategory.EQUITY, IN, "20")
        self.cash(JANUARY, RecapCategory.LOAN, IN, "30", label="Bank BCA")
        self.cash(JANUARY, RecapCategory.EQUIPMENT, OUT, "50")
        self.cash(JANUARY, RecapCategory.OPERATIONAL, OUT, "3")
        # Reopened: no balance rows, and the old snapshot must not be read.
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.a,
            period="2026-01",
            is_opening=False,
            status=PeriodClose.Status.OPEN,
            snapshot={"equipment": "9999", "retained_earnings": "9999"},
        )

        february = self.position("2026-02")

        assets = self.amounts(february, "assets")
        self.assertEqual((assets["cash"], assets["equipment"]), ("1550", "250"))
        self.assertEqual(self.named(february, "loans"), {"Bank BCA": "330"})
        self.assertEqual(self.named(february, "capital"), {"Owner": "1520"})
        self.assertEqual(february["re_statement"]["opening"], "-50")

    def test_balanced_records_keep_the_difference_at_zero_next_month(self) -> None:
        self.december()
        self.january()

        for period in ("2025-12", "2026-01", "2026-02"):
            self.assertEqual(
                self.amounts(self.position(period), "liabilities_equity")["difference"], "0"
            )

    def test_loan_between_entities_of_an_open_month_stays_on_both_sides(self) -> None:
        self.lend(DECEMBER, "500")

        lender = self.position("2026-01")
        borrower = self.position("2026-01", f"entity:{self.b.pk}")

        self.assertEqual(self.amounts(lender, "assets")["loans_given"], "500")
        self.assertEqual(self.amounts(lender, "assets")["cash"], "-500")
        self.assertEqual(self.named(borrower, "loans"), {"Entity A": "500"})
        self.assertEqual(self.amounts(borrower, "assets")["cash"], "500")

    def test_stock_and_debts_that_already_add_up_are_not_carried_twice(self) -> None:
        self.december()
        IntercompanyFifoPostingFactory(
            company=self.company,
            seller=self.b,
            owner=self.a,
            occurred_at=DECEMBER,
            owner_period="2025-12",
            seller_period="2025-12",
            amount=Decimal("70"),
        )

        owner = self.position("2026-01")
        seller = self.position("2026-01", f"entity:{self.b.pk}")

        assets = self.amounts(owner, "assets")
        self.assertEqual(
            (assets["other_receivable"], assets["inventory"], assets["upcoming_inventory"]),
            ("70", "450", "150"),
        )
        self.assertEqual(self.amounts(owner, "liabilities_equity")["supplier_payable"], "400")
        self.assertEqual(self.amounts(seller, "liabilities_equity")["other_payable"], "70")

    def test_typed_opening_balances_are_not_added_to_by_older_activity(self) -> None:
        self.openings("2025-12", "5000", self.a, equipment="1000", retained_earnings="300")
        self.cash(at(2025, 11), RecapCategory.EQUIPMENT, OUT, "70")
        self.cash(DECEMBER, RecapCategory.OPERATIONAL, OUT, "22")
        self.cash(JANUARY, RecapCategory.OPERATIONAL, OUT, "3")

        january = self.position("2026-01")
        february = self.position("2026-02")

        self.assertEqual(january["re_statement"]["opening"], "300")
        self.assertEqual(february["re_statement"]["opening"], "297")
        for report in (january, february):
            assets = self.amounts(report, "assets")
            self.assertEqual((assets["cash"], assets["equipment"]), ("4997", "1000"))

    def test_report_of_the_openings_month_shows_only_that_months_activity(self) -> None:
        for entity in (self.a, self.b):
            self.openings("2025-12", "5000", entity)
        self.lend(at(2025, 11), "40")
        self.lend(DECEMBER, "5")

        lender = self.position("2025-12")
        borrower = self.position("2025-12", f"entity:{self.b.pk}")

        assets = self.amounts(lender, "assets")
        self.assertEqual((assets["cash"], assets["loans_given"]), ("-5", "5"))
        self.assertEqual(self.named(borrower, "loans"), {"Entity A": "5"})

    def test_openings_typed_after_an_imported_month_do_not_add_the_open_month(self) -> None:
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.a,
            period="2025-12",
            is_opening=False,
            snapshot={"retroloaded": True, "financial_position": {}},
        )
        self.cash(JANUARY, RecapCategory.EQUITY, IN, "1000")
        self.cash(JANUARY, RecapCategory.EQUIPMENT, OUT, "70")
        self.cash(JANUARY, RecapCategory.OPERATIONAL, OUT, "30")
        self.openings("2026-02", "5000", self.a, equipment="1000", retained_earnings="300")
        self.cash(FEBRUARY, RecapCategory.LOAN, IN, "200", label="Bank BCA")
        self.cash(FEBRUARY, RecapCategory.EQUIPMENT, OUT, "40")
        self.cash(FEBRUARY, RecapCategory.OPERATIONAL, OUT, "5")
        self.cash(at(2026, 3), RecapCategory.OPERATIONAL, OUT, "3")

        february = self.position("2026-02")
        march = self.position("2026-03")

        assets = self.amounts(february, "assets")
        self.assertEqual((assets["cash"], assets["equipment"]), ("155", "40"))
        self.assertEqual(self.named(february, "loans"), {"Bank BCA": "200"})
        self.assertEqual(self.named(february, "capital"), {})
        self.assertEqual(
            february["re_statement"],
            {"opening": "0", "net_profit": "-5", "adjustment_inventory": "0", "closing": "-5"},
        )
        assets = self.amounts(march, "assets")
        self.assertEqual((assets["cash"], assets["equipment"]), ("4997", "1000"))
        self.assertEqual(self.named(march, "loans"), {})
        self.assertEqual(
            march["re_statement"],
            {"opening": "300", "net_profit": "-3", "adjustment_inventory": "0", "closing": "297"},
        )

    def test_loans_between_entities_with_different_starting_points(self) -> None:
        self.lend(DECEMBER, "500")
        self.close("2025-12", "-500")
        self.lend(JANUARY, "50")

        lender = self.position("2026-02")
        borrower = self.position("2026-02", f"entity:{self.b.pk}")

        self.assertEqual(self.amounts(lender, "assets")["loans_given"], "550")
        self.assertEqual(self.amounts(lender, "liabilities_equity")["loans"], "0")
        self.assertEqual(self.amounts(borrower, "assets")["loans_given"], "0")
        self.assertEqual(self.named(borrower, "loans"), {"Entity A": "550"})

        # A's January is now frozen; B stays live.
        self.close("2026-01", "-550")
        company = self.position("2026-01", "company")

        assets = {row["key"]: row for row in company["assets"]}
        liabilities = {row["key"]: row for row in company["liabilities_equity"]}
        for line, expected in (
            (assets["loans_given"], {str(self.a.pk): "550", str(self.b.pk): "0"}),
            (liabilities["loans"], {str(self.a.pk): "0", str(self.b.pk): "550"}),
            (assets["cash"], {str(self.a.pk): "-550", str(self.b.pk): "550"}),
        ):
            self.assertEqual(
                {row["entity"]: row["amount"] for row in line["entities"]}, expected, line["key"]
            )

    def test_closing_two_open_months_with_sales_and_cutoff_records_changes_nothing(self) -> None:
        self.december()
        self.january()
        order = self.sale(DECEMBER, "1000")
        order.items.update(actual_cogs_total=Decimal("300"))
        SalesReturnFactory(
            sales_order=order,
            status=SalesReturn.ReturnStatus.APPROVED,
            refund_amount=Decimal("100"),
            refund_date=at(2025, 12, 20),
        )
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            sales_order=order,
            applied=True,
            occurred_at=JANUARY,
            payload={
                "gross": "1000",
                "refund": "-100",
                "marketplace_fee": "-50",
                "seller_discounts": "0",
                "tax": "0",
                "return_cost": "0",
            },
        )
        self.cash(JANUARY, RecapCategory.ORDER, IN, "850")
        # A cutoff moment belongs to the month it ends.
        for period, amount in (("2025-12", "13"), ("2026-01", "11")):
            cutoff = period_bounds(self.company, period)[1]
            self.cash(cutoff, RecapCategory.OPERATIONAL, OUT, amount)
        self.cash(FEBRUARY, RecapCategory.OPERATIONAL, OUT, "10")

        february = self.position("2026-02")

        assets = self.amounts(february, "assets")
        self.assertEqual(
            (assets["cash"], assets["sales_receivable"], assets["inventory"]),
            ("14316", "940", "450"),
        )
        self.assertEqual(self.amounts(february, "liabilities_equity")["retained_earnings"], "1206")
        # December 750 + (1000 - 100 - 300) - 13 = 1337; January -60 - 50 - 11 = -121.
        self.assertEqual(
            february["re_statement"],
            {
                "opening": "1216",
                "net_profit": "-10",
                "adjustment_inventory": "0",
                "closing": "1206",
            },
        )

        self.close("2025-12", "10937")
        self.close("2026-01", "14326")

        self.assertEqual(self.figures(self.position("2026-02")), self.figures(february))

    def test_entity_that_never_closed_counts_all_earlier_months(self) -> None:
        self.cash(at(2024, 3), RecapCategory.EQUITY, IN, "1000")
        self.cash(at(2025, 6), RecapCategory.OPERATIONAL, OUT, "10")

        report = self.position("2026-01")

        self.assertEqual(self.amounts(report, "assets")["cash"], "990")
        self.assertEqual(self.named(report, "capital"), {"Owner": "1000"})
        self.assertEqual(report["re_statement"]["opening"], "-10")

    def test_brand_and_company_add_up_entities_with_different_closed_months(self) -> None:
        c = self.entity("Entity C")
        november = at(2025, 11)
        self.cash(november, RecapCategory.EQUITY, IN, "200", self.b)
        self.cash(november, RecapCategory.OPERATIONAL, OUT, "5", self.b)
        self.close("2025-11", "195", self.b)
        self.cash(DECEMBER, RecapCategory.EQUITY, IN, "100", self.a)
        self.close("2025-12", "100", self.a)
        self.cash(DECEMBER, RecapCategory.EQUITY, IN, "20", self.b)
        self.cash(DECEMBER, RecapCategory.OPERATIONAL, OUT, "7", self.b)
        self.cash(november, RecapCategory.EQUITY, IN, "300", c)
        self.cash(november, RecapCategory.OPERATIONAL, OUT, "9", c)
        self.cash(DECEMBER, RecapCategory.EQUITY, IN, "30", c)
        for entity, amount in ((self.a, "1"), (self.b, "2"), (c, "3")):
            self.cash(JANUARY, RecapCategory.EQUITY, IN, amount, entity)

        singles = [self.position("2026-01", f"entity:{e.pk}") for e in (self.a, self.b, c)]

        for scope in (f"brand:{self.brand.pk}", "company"):
            total = self.position("2026-01", scope)
            for section in ("assets", "liabilities_equity"):
                self.assertEqual(
                    self.amounts(total, section),
                    {
                        key: str(sum(Decimal(self.amounts(one, section)[key]) for one in singles))
                        for key in self.amounts(total, section)
                    },
                )
            self.assertEqual(self.amounts(total, "assets")["cash"], "635")
            self.assertEqual(self.amounts(total, "liabilities_equity")["capital"], "656")
            self.assertEqual(total["re_statement"]["opening"], "-21")

    def test_closed_month_keeps_its_frozen_report(self) -> None:
        self.december()
        before = self.position("2025-12")
        self.close("2025-12", "10950")

        self.cash(at(2025, 11), RecapCategory.EQUITY, IN, "77")

        after = self.position("2025-12")
        for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks"):
            self.assertEqual(after[key], before[key], key)

    def test_cash_per_account_equals_the_recap_closing_balance(self) -> None:
        self.openings("2025-11", "1000", self.a)
        petty = CashAccountFactory(company=self.company, business_entity=self.a, name="Petty")
        bank = self.account(self.a)
        self.cash(DECEMBER, RecapCategory.EQUITY, IN, "500")
        out = RecapTransactionFactory(
            company=self.company,
            cash_account=bank,
            occurred_at=DECEMBER,
            category=RecapCategory.TRANSFER,
            subcategory=None,
            direction=OUT,
            amount=Decimal("200"),
        )
        RecapTransactionFactory(
            company=self.company,
            cash_account=petty,
            occurred_at=DECEMBER,
            category=RecapCategory.TRANSFER,
            subcategory=None,
            direction=IN,
            amount=Decimal("200"),
            transfer_pair=out,
        )
        self.cash(JANUARY, RecapCategory.OPERATIONAL, OUT, "100")

        line = next(row for row in self.position("2026-01")["assets"] if row["key"] == "cash")

        cash = {row["id"]: Decimal(row["amount"]) for row in line["rows"]}
        self.assertEqual(cash, {str(bank.pk): Decimal("1200"), str(petty.pk): Decimal("200")})
        for account_id, amount in cash.items():
            recap = self.client.get(
                "/finance/recap/",
                {"scope": f"entity:{self.a.pk}", "period": "2026-01", "account": account_id},
            )
            self.assertEqual(recap.status_code, 200, recap.data)
            self.assertEqual(Decimal(recap.data["closing"]), amount)

    def test_profit_adjustment_and_ledger_show_only_the_shown_month(self) -> None:
        self.december()
        self.january()

        report = self.position("2026-01")

        self.assertEqual(report["re_statement"]["net_profit"], "-60")
        self.assertEqual(report["re_statement"]["adjustment_inventory"], "0")
        ledger = {
            block["block"]: [row["amount"] for row in block["in"] + block["out"]]
            for block in report["ledger_blocks"]
        }
        self.assertEqual(ledger["Equipment"], ["300"])
        self.assertEqual(ledger["Sales Receivable"], ["40"])
        self.assertEqual(ledger["Inventory"], [])
        self.assertEqual(ledger["Upcoming Inventory"], [])
        self.assertEqual(sorted(ledger["Cash"]), ["-100", "-300", "-50", "1000", "2000"])

    def test_more_open_months_take_no_more_queries(self) -> None:
        self.december()

        def queries(period: str, scope: str) -> int:
            with CaptureQueriesContext(connection) as captured:
                self.position(period, scope)
            return len(captured)

        for scope in (f"entity:{self.a.pk}", "company"):
            self.position("2026-01", scope)
            # One open month before January, four before April.
            self.assertEqual(queries("2026-04", scope), queries("2026-01", scope), scope)
