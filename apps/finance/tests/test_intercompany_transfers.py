from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from threading import Thread
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from apps.finance.models import PeriodClose, RecapTransaction
from apps.finance.period_snapshots import build_period_snapshot
from apps.finance.tests.factories import (
    CashAccountFactory,
    IntercompanyFifoPostingFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
    SubcategoryFactory,
)
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BrandFactory, BusinessEntityFactory
from apps.sales.services.sales_service import SalesOrderService
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

URL = "/finance/recap/"
BALANCE_URL = "/finance/intercompany/balance/"
POSITION_URL = "/finance/reports/financial-position/"
PAY_BACK = "PAY_BACK_STOCK"
LOAN = "LOAN"


def at(day: int, month: int = 9) -> datetime:
    return datetime(2026, month, day, 12, tzinfo=ZoneInfo("Asia/Jakarta"))


class TwoEntities:
    """Entities A and B of one brand, one bank account each, openings at 2026-08."""

    def make_world(self) -> None:
        self.company = CompanyFactory()
        self.brand = BrandFactory(company=self.company)
        self.a, self.b = (
            BusinessEntityFactory(company=self.company, brand=self.brand, name=name)
            for name in ("Entity A", "Entity B")
        )
        self.accounts = {}
        for entity in (self.a, self.b):
            account = CashAccountFactory(company=self.company, business_entity=entity)
            opening = PeriodCloseFactory(
                company=self.company,
                business_entity=entity,
                period="2026-08",
                is_opening=True,
                closed_at=timezone.now(),
            )
            PeriodCloseBalanceFactory(
                company=self.company,
                period_close=opening,
                cash_account=account,
                amount=Decimal("10000.00"),
            )
            self.accounts[entity.pk] = account
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="finance")

    def owe(
        self,
        debtor: Any,
        creditor: Any,
        amount: str,
        moment: datetime,
        period: str = "2026-09",
        owner_period: str | None = None,
    ) -> None:
        IntercompanyFifoPostingFactory(
            company=self.company,
            seller=debtor,
            owner=creditor,
            occurred_at=moment,
            owner_period=owner_period or period,
            seller_period=period,
            amount=Decimal(amount),
        )

    def body(
        self,
        source: Any,
        target: Any,
        amount: str,
        purpose: str | None,
        moment: datetime,
    ) -> dict[str, Any]:
        body = {
            "cash_account": str(self.accounts[source.pk].id),
            "to_account": str(self.accounts[target.pk].id),
            "occurred_at": moment.isoformat(),
            "category": "TRANSFER",
            "amount": amount,
        }
        if purpose:
            body["purpose"] = purpose
        return body


class Base(TwoEntities, APITestCase):
    def setUp(self) -> None:
        self.make_world()
        self.client.force_authenticate(user=self.user)

    def send(
        self,
        source: Any,
        target: Any,
        amount: str,
        purpose: str | None = PAY_BACK,
        moment: datetime | None = None,
    ) -> Any:
        body = self.body(source, target, amount, purpose, moment or at(10))
        return self.client.post(URL, body, format="json")

    def sent(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        """A transfer that must succeed; (OUT row id, IN row id)."""
        response = self.send(*args, **kwargs)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"], response.data["transfer_pair"]

    def patch_row(self, row_id: str, **body: Any) -> Any:
        return self.client.patch(f"{URL}{row_id}/", body, format="json")

    def delete_row(self, row_id: str) -> Any:
        return self.client.delete(f"{URL}{row_id}/")

    def balance(self, debtor: Any, creditor: Any, as_of: datetime | None = None) -> dict[str, str]:
        response = self.client.get(
            BALANCE_URL,
            {
                "from_entity": str(debtor.id),
                "to_entity": str(creditor.id),
                "as_of": (as_of or at(20)).isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.json()

    def position(self, scope: str, period: str = "2026-09") -> dict[str, Any]:
        response = self.client.get(POSITION_URL, {"scope": scope, "period": period})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def lines(self, entity: Any, period: str = "2026-09") -> dict[str, Any]:
        report = self.position(f"entity:{entity.pk}", period)
        return {row["key"]: row for row in report["assets"] + report["liabilities_equity"]}

    def assert_debts(
        self, entity: Any, payable: str, receivable: str, period: str = "2026-09"
    ) -> None:
        lines = self.lines(entity, period)
        self.assertEqual(Decimal(lines["other_payable"]["amount"]), Decimal(payable))
        self.assertEqual(Decimal(lines["other_receivable"]["amount"]), Decimal(receivable))

    def assert_loans(
        self, entity: Any, given: str, taken: dict[str, str], period: str = "2026-09"
    ) -> None:
        lines = self.lines(entity, period)
        self.assertEqual(Decimal(lines["loans_given"]["amount"]), Decimal(given))
        self.assertEqual(
            {row["label"]: Decimal(row["amount"]) for row in lines["loans"]["rows"]},
            {name: Decimal(amount) for name, amount in taken.items()},
        )

    def assert_exceeds(self, response: Any, owed: str) -> None:
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.json(), {"code": "exceeds_stock_owed", "owed": owed})


class PurposeTest(Base):
    def expense_body(self) -> dict[str, Any]:
        return {
            "cash_account": str(self.accounts[self.a.pk].id),
            "occurred_at": at(10).isoformat(),
            "category": "OPERATIONAL",
            "subcategory": str(SubcategoryFactory(company=self.company).id),
            "direction": "OUT",
            "amount": "10.00",
        }

    def test_transfer_between_entities_needs_a_purpose(self) -> None:
        missing = self.send(self.a, self.b, "10.00", purpose=None)
        null = self.client.post(
            URL,
            {**self.body(self.a, self.b, "10.00", None, at(10)), "purpose": None},
            format="json",
        )

        self.assertEqual((missing.status_code, null.status_code), (400, 400))
        self.assertIn("purpose", missing.data)
        self.assertFalse(RecapTransaction.objects.exists())

    def test_purpose_is_refused_off_a_transfer_between_entities(self) -> None:
        second = CashAccountFactory(company=self.company, business_entity=self.a)
        same_entity = self.body(self.a, self.a, "10.00", LOAN, at(10))
        same_entity["to_account"] = str(second.id)
        expense = {**self.expense_body(), "purpose": LOAN}

        for body in (same_entity, expense):
            response = self.client.post(URL, body, format="json")
            self.assertEqual(response.status_code, 400)
            self.assertIn("purpose", response.data)
        self.assertFalse(RecapTransaction.objects.exists())

    def test_purpose_cannot_be_changed_on_any_row(self) -> None:
        out, into = self.sent(self.a, self.b, "10.00", LOAN)
        expense = self.client.post(URL, self.expense_body(), format="json").data["id"]

        for row_id in (out, into, expense):
            for purpose in (PAY_BACK, None):
                response = self.patch_row(row_id, purpose=purpose)
                self.assertEqual(response.status_code, 400)
                self.assertIn("purpose", response.data)

    def test_rows_show_purpose_and_the_other_entity(self) -> None:
        second = CashAccountFactory(company=self.company, business_entity=self.a)
        created = self.send(self.a, self.b, "10.00", LOAN)
        same_entity = self.body(self.a, self.a, "5.00", None, at(10))
        same_entity["to_account"] = str(second.id)
        self.assertEqual(self.client.post(URL, same_entity, format="json").status_code, 201)

        rows = self.client.get(URL, {"scope": "company", "period": "2026-09"}).data["results"]

        self.assertEqual(
            (created.data["purpose"], created.data["counterparty_entity"]), (LOAN, str(self.b.id))
        )
        self.assertCountEqual(
            [(row["amount"], row["purpose"], row["counterparty_entity"]) for row in rows],
            [
                ("10.00", LOAN, str(self.b.id)),
                ("10.00", LOAN, str(self.a.id)),
                ("5.00", None, None),
                ("5.00", None, None),
            ],
        )

    def test_listing_more_transfers_takes_no_more_queries(self) -> None:
        def count() -> int:
            with CaptureQueriesContext(connection) as queries:
                self.client.get(URL, {"scope": "company", "period": "2026-09"})
            return len(queries)

        self.sent(self.a, self.b, "1.00", LOAN)
        one = count()
        self.sent(self.a, self.b, "2.00", LOAN)
        self.sent(self.b, self.a, "3.00", LOAN)

        self.assertEqual(count(), one)

    def test_months_frozen_before_purposes_show_null_for_both(self) -> None:
        row = {
            "id": "old",
            "occurred_at": at(10).isoformat(),
            "cash_account": None,
            "category": "TRANSFER",
            "subcategory": None,
            "direction": "IN",
            "amount": "10",
        }
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.a,
            period="2026-09",
            is_opening=False,
            snapshot={"recap": {"openings": {}, "rows": [row]}},
        )

        response = self.client.get(URL, {"scope": f"entity:{self.a.id}", "period": "2026-09"})

        [shown] = response.data["results"]
        self.assertIsNone(shown["purpose"])
        self.assertIsNone(shown["counterparty_entity"])


class PayBackTest(Base):
    def sell(self, seller: Any, owner: Any, cost: str, moment: datetime) -> Any:
        """A sale by `seller` of two units `owner` bought."""
        order = SalesOrderFactory(company=self.company)
        item = SalesOrderItemFactory(sales_order=order, business_entity=seller, quantity=2)
        item.product_variant.product.company = self.company
        item.product_variant.product.business_entity = seller
        item.product_variant.product.save(update_fields=["company", "business_entity"])
        item.product_variant.company = self.company
        item.product_variant.total_available_qty = 2
        item.product_variant.save(update_fields=["company", "total_available_qty"])
        ProductVariantWarehouseFactory(
            company=self.company,
            warehouse=order.warehouse,
            product_variant=item.product_variant,
            physical_qty=2,
        )
        ProductCogsFactory(
            company=self.company,
            warehouse=order.warehouse,
            product_variant=item.product_variant,
            buying_entity=owner,
            original_qty=2,
            remaining_qty=2,
            original_cost=Decimal(cost),
            remaining_cost=Decimal(cost),
        )
        SalesOrderService().confirm_order(order, moment)
        return order

    def transfer_before_a_later_pay_back(self) -> str:
        """B's transfer to A that A's later pay back depends on; its OUT row id."""
        self.owe(self.a, self.b, "20", at(1))
        self.owe(self.b, self.a, "50", at(1))
        reverse, _ = self.sent(self.b, self.a, "30.00", moment=at(5))
        self.owe(self.a, self.b, "40", at(8))
        self.sent(self.a, self.b, "40.00", moment=at(15))
        return reverse

    def test_sale_pay_back_return_and_owner_paying_back_settle_to_zero(self) -> None:
        order = self.sell(self.a, self.b, "25", at(5))
        self.assert_debts(self.a, "25", "0")
        self.assert_debts(self.b, "0", "25")

        self.sent(self.a, self.b, "10.00")
        self.assert_debts(self.a, "15", "0")
        self.assert_debts(self.b, "0", "15")
        self.assert_exceeds(self.send(self.a, self.b, "15.01"), "15.00")

        SalesOrderService().cancel_order(order, at(12))
        self.assert_debts(self.a, "0", "10")
        self.assert_debts(self.b, "10", "0")

        self.sent(self.b, self.a, "10.00", moment=at(15))
        self.assert_debts(self.a, "0", "0")
        self.assert_debts(self.b, "0", "0")
        self.assertEqual(self.balance(self.a, self.b), {"stock_owed": "0", "loan_owed": "0"})

    def test_stock_owed_both_ways_is_one_net_figure(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        self.owe(self.b, self.a, "30", at(2))

        self.assertEqual(self.balance(self.a, self.b)["stock_owed"], "70.00")
        self.assertEqual(self.balance(self.b, self.a)["stock_owed"], "0")
        self.assert_debts(self.a, "70", "0")
        self.assert_debts(self.b, "0", "70")
        self.assert_exceeds(self.send(self.a, self.b, "70.01"), "70.00")
        self.assert_exceeds(self.send(self.b, self.a, "0.01"), "0")
        self.sent(self.a, self.b, "70.00")

    def test_pay_back_dated_before_the_sale_is_refused(self) -> None:
        self.owe(self.a, self.b, "100", at(10))

        self.assert_exceeds(self.send(self.a, self.b, "1.00", moment=at(9)), "0")

    def test_adding_an_earlier_pay_back_cannot_overdraw_a_later_one(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        self.sent(self.a, self.b, "60.00", moment=at(15))

        self.assert_exceeds(self.send(self.a, self.b, "50.00", moment=at(10)), "50.00")

    def test_editing_an_earlier_pay_back_cannot_overdraw_a_later_one(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        _, into = self.sent(self.a, self.b, "20.00", moment=at(10))
        later, _ = self.sent(self.a, self.b, "60.00", moment=at(15))

        self.assert_exceeds(self.patch_row(into, amount="50.00"), "50.00")
        self.assertEqual(self.delete_row(later).status_code, 204)
        self.assertEqual(self.patch_row(into, amount="50.00").status_code, 200)

    def test_deleting_an_earlier_transfer_cannot_overdraw_a_later_pay_back(self) -> None:
        reverse = self.transfer_before_a_later_pay_back()

        self.assert_exceeds(self.delete_row(reverse), "10.00")

    def test_an_already_broken_pay_back_can_still_be_relabelled_and_improved(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        earlier, _ = self.sent(self.a, self.b, "30.00", moment=at(5))
        broken, _ = self.sent(self.a, self.b, "60.00", moment=at(15))
        self.owe(self.a, self.b, "-80", at(12))  # backdated return

        relabelled = self.patch_row(broken, label="Note", amount="60.00")
        reduced = self.patch_row(earlier, amount="10.00")
        deleted = self.delete_row(earlier)

        self.assertEqual(
            (relabelled.status_code, reduced.status_code, deleted.status_code), (200, 200, 204)
        )

    def test_moving_a_pay_back_rechecks_it_at_the_new_date(self) -> None:
        self.owe(self.a, self.b, "100", at(10))
        out, _ = self.sent(self.a, self.b, "60.00", moment=at(12))

        self.assert_exceeds(self.patch_row(out, occurred_at=at(9).isoformat()), "0")
        self.assertEqual(self.patch_row(out, occurred_at=at(14).isoformat()).status_code, 200)

    def test_moving_an_earlier_transfer_cannot_overdraw_a_later_pay_back(self) -> None:
        reverse = self.transfer_before_a_later_pay_back()

        self.assert_exceeds(self.patch_row(reverse, occurred_at=at(20).isoformat()), "10.00")

    def test_editing_the_in_side_answers_with_the_in_row(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        out, into = self.sent(self.a, self.b, "10.00")

        response = self.patch_row(into, amount="20.00")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            (response.data["id"], response.data["direction"], response.data["amount"]),
            (into, "IN", "20.00"),
        )
        self.assertEqual(RecapTransaction.objects.get(pk=out).amount, Decimal("20.00"))

    def test_a_posting_at_the_pay_backs_time_counts_as_owed(self) -> None:
        self.owe(self.a, self.b, "50", at(10))
        self.sent(self.a, self.b, "50.00", moment=at(10))
        self.owe(self.a, self.b, "50", at(1))

        self.sent(self.a, self.b, "50.00", moment=at(5))  # rechecks the one at the same time

    def test_a_return_after_a_pay_back_is_used_up_by_the_next_sale(self) -> None:
        order = self.sell(self.a, self.b, "25", at(5))
        self.sent(self.a, self.b, "25.00")
        SalesOrderService().cancel_order(order, at(12))
        self.assertEqual(self.balance(self.b, self.a)["stock_owed"], "25.00")

        self.sell(self.a, self.b, "10", at(15))

        self.assertEqual(self.balance(self.b, self.a)["stock_owed"], "15.00")
        self.assertEqual(self.balance(self.a, self.b)["stock_owed"], "0")


class LoanTest(Base):
    def test_money_sent_back_as_a_loan_first_lowers_the_loan_the_other_way(self) -> None:
        self.owe(self.a, self.b, "40", at(1))
        self.sent(self.a, self.b, "100.00", LOAN)
        self.assertEqual(self.balance(self.b, self.a)["loan_owed"], "100.00")
        self.assert_loans(self.a, "100", {})
        self.assert_loans(self.b, "0", {"Entity A": "100"})

        self.sent(self.b, self.a, "150.00", LOAN, moment=at(12))

        self.assertEqual(
            self.balance(self.a, self.b), {"stock_owed": "40.00", "loan_owed": "50.00"}
        )
        self.assertEqual(self.balance(self.b, self.a), {"stock_owed": "0", "loan_owed": "0"})
        self.assert_loans(self.a, "0", {"Entity B": "50"})
        self.assert_loans(self.b, "50", {})

    def test_neither_purpose_changes_profit_stock_or_difference(self) -> None:
        self.owe(self.a, self.b, "100", at(1))

        def figures(entity: Any) -> tuple[Any, ...]:
            report = self.position(f"entity:{entity.pk}")
            lines = {row["key"]: row["amount"] for row in report["liabilities_equity"]}
            self.assertIsNotNone(lines["difference"])
            inventory = [row for row in report["ledger_blocks"] if row["block"] == "Inventory"]
            return (
                lines["difference"],
                lines["retained_earnings"],
                report["re_statement"]["net_profit"],
                inventory,
            )

        with patch("django.utils.timezone.now", return_value=at(20)):
            before = figures(self.a), figures(self.b)
            self.sent(self.a, self.b, "40.00")
            self.sent(self.a, self.b, "500.00", LOAN)
            after = figures(self.a), figures(self.b)

        self.assertEqual(after, before)

    def test_debts_carry_over_a_closed_month_and_scopes_are_plain_sums(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        self.sent(self.a, self.b, "40.00")
        self.sent(self.a, self.b, "500.00", LOAN)
        for entity in (self.a, self.b):
            PeriodCloseFactory(
                company=self.company,
                business_entity=entity,
                period="2026-09",
                is_opening=False,
                closed_at=timezone.now(),
                snapshot=build_period_snapshot(self.company, entity, "2026-09"),
            )
        self.owe(self.b, self.a, "90", at(5, month=10), period="2026-10")
        self.sent(self.b, self.a, "600.00", LOAN, moment=at(6, month=10))

        self.assert_debts(self.a, "0", "30", "2026-10")
        self.assert_debts(self.b, "30", "0", "2026-10")
        self.assert_loans(self.a, "0", {"Entity B": "100"}, "2026-10")
        self.assert_loans(self.b, "100", {"Entity A": "0"}, "2026-10")
        for scope in (f"brand:{self.brand.pk}", "company"):
            report = self.position(scope, "2026-10")
            totals = {
                row["key"]: Decimal(row["amount"])
                for row in report["assets"] + report["liabilities_equity"]
                if row["key"] in ("loans_given", "loans", "other_payable", "other_receivable")
            }
            self.assertEqual(
                totals,
                {
                    "loans_given": Decimal("100"),
                    "loans": Decimal("100"),
                    "other_payable": Decimal("30"),
                    "other_receivable": Decimal("30"),
                },
            )


class BaselineTest(Base):
    def test_each_entity_counts_from_its_own_closed_month(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        self.sent(self.a, self.b, "40.00")
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.a,
            period="2026-09",
            is_opening=False,
            closed_at=timezone.now(),
            snapshot=build_period_snapshot(self.company, self.a, "2026-09"),
        )

        report = self.position("company", "2026-10")

        lines = {row["key"]: row for row in report["assets"] + report["liabilities_equity"]}
        for key, expected in (("other_payable", ("60", "0")), ("other_receivable", ("0", "60"))):
            amounts = {row["entity"]: Decimal(row["amount"]) for row in lines[key]["entities"]}
            self.assertEqual(
                (amounts[str(self.a.pk)], amounts[str(self.b.pk)]),
                tuple(Decimal(value) for value in expected),
                key,
            )

    def test_stock_debts_carry_over_a_month_that_was_never_closed(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        self.sent(self.a, self.b, "40.00")

        self.assert_debts(self.a, "60", "0", "2026-10")
        self.assert_debts(self.b, "0", "60", "2026-10")

    def test_each_entity_reports_a_posting_in_its_own_period(self) -> None:
        self.owe(self.a, self.b, "100", at(1), period="2026-10", owner_period="2026-09")

        self.assert_debts(self.a, "0", "0")
        self.assert_debts(self.b, "0", "100")
        self.assert_debts(self.a, "100", "0", "2026-10")
        self.assert_debts(self.b, "0", "100", "2026-10")


class GateTest(Base):
    def close(self, entity: Any) -> PeriodClose:
        return PeriodCloseFactory(
            company=self.company, business_entity=entity, period="2026-09", is_opening=False
        )

    def assert_closed(self, response: Any) -> None:
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "period_closed")

    def test_a_month_closed_for_the_other_entity_blocks_every_write(self) -> None:
        self.owe(self.a, self.b, "100", at(1))
        for purpose in (LOAN, PAY_BACK):
            out, into = self.sent(self.a, self.b, "10.00", purpose)
            later_out, later_into = self.sent(
                self.a, self.b, "10.00", purpose, moment=at(5, month=10)
            )

            for closed, row_id, later_id in ((self.b, out, later_out), (self.a, into, later_into)):
                close = self.close(closed)
                other = self.a if closed == self.b else self.b
                self.assert_closed(self.send(other, closed, "1.00", purpose))
                self.assert_closed(self.send(closed, other, "1.00", purpose))
                self.assert_closed(self.patch_row(row_id, amount="2.00"))
                self.assert_closed(self.patch_row(row_id, occurred_at=at(6, month=10).isoformat()))
                self.assert_closed(self.patch_row(later_id, occurred_at=at(10).isoformat()))
                self.assert_closed(self.delete_row(row_id))
                close.delete()

    def test_foreign_ids_are_not_found(self) -> None:
        foreign = BusinessEntityFactory()
        account = CashAccountFactory(company=foreign.company, business_entity=foreign)
        for field in ("cash_account", "to_account"):
            body = {**self.body(self.a, self.b, "1.00", LOAN, at(10)), field: str(account.id)}
            self.assertEqual(self.client.post(URL, body, format="json").status_code, 404)
        for field in ("from_entity", "to_entity"):
            query = {
                "from_entity": str(self.a.id),
                "to_entity": str(self.b.id),
                "as_of": at(20).isoformat(),
                field: str(foreign.id),
            }
            self.assertEqual(self.client.get(BALANCE_URL, query).status_code, 404)

    def test_balance_needs_two_entities_and_a_time(self) -> None:
        same = self.client.get(
            BALANCE_URL,
            {
                "from_entity": str(self.a.id),
                "to_entity": str(self.a.id),
                "as_of": at(20).isoformat(),
            },
        )
        date_only = self.client.get(
            BALANCE_URL,
            {"from_entity": str(self.a.id), "to_entity": str(self.b.id), "as_of": "2026-09-20"},
        )

        self.assertEqual((same.status_code, date_only.status_code), (400, 400))
        self.assertEqual(self.balance(self.a, self.b), {"stock_owed": "0", "loan_owed": "0"})


class ConcurrentPayBackTest(TwoEntities, TransactionTestCase):
    """This thread holds both entity locks while another one writes a pay back."""

    def setUp(self) -> None:
        self.make_world()
        self.owe(self.a, self.b, "100", at(1))
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def competing_pay_back(self, amount: str) -> None:
        source, destination = (
            RecapTransactionFactory.build(
                company=self.company,
                cash_account=self.accounts[entity.pk],
                occurred_at=at(5),
                category="TRANSFER",
                subcategory=None,
                direction=direction,
                amount=Decimal(amount),
                purpose=PAY_BACK,
            )
            for entity, direction in ((self.a, "OUT"), (self.b, "IN"))
        )
        source.transfer_pair = destination
        destination.transfer_pair = source
        RecapTransaction.objects.bulk_create([source, destination])

    def while_locked(self, request: Callable[[], Any]) -> tuple[int, Any]:
        """(status, body) of `request`, which must wait for a competing pay back of 50."""
        self.client.get(BALANCE_URL)  # first-request imports must not pass for a lock wait
        results: list[tuple[int, Any]] = []
        errors: list[Exception] = []

        def run() -> None:
            try:
                response = request()
                results.append((response.status_code, response.json()))
            except Exception as error:
                errors.append(error)
            finally:
                connections.close_all()

        thread = Thread(target=run)
        try:
            with transaction.atomic():
                list(
                    BusinessEntity.objects.select_for_update()
                    .filter(pk__in=[self.a.pk, self.b.pk])
                    .order_by("pk")
                )
                thread.start()
                thread.join(timeout=2)
                self.assertTrue(thread.is_alive(), f"did not wait: {results} {errors}")
                self.competing_pay_back("50.00")
        finally:
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        return results[0]

    def test_a_new_pay_back_waits_and_sees_the_competing_one(self) -> None:
        body = self.body(self.a, self.b, "100.00", PAY_BACK, at(10))

        result = self.while_locked(lambda: self.client.post(URL, body, format="json"))

        self.assertEqual(result, (400, {"code": "exceeds_stock_owed", "owed": "50.00"}))
        self.assertEqual(RecapTransaction.objects.count(), 2)

    def test_raising_a_pay_back_waits_and_sees_the_competing_one(self) -> None:
        body = self.body(self.a, self.b, "40.00", PAY_BACK, at(10))
        row_id = self.client.post(URL, body, format="json").data["id"]

        result = self.while_locked(
            lambda: self.client.patch(f"{URL}{row_id}/", {"amount": "100.00"}, format="json")
        )

        self.assertEqual(result, (400, {"code": "exceeds_stock_owed", "owed": "50.00"}))
        self.assertEqual(RecapTransaction.objects.get(pk=row_id).amount, Decimal("40.00"))
