from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.finance.models import RecapCategory, RecapTransaction
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
    SubcategoryFactory,
)
from apps.marketplace.tests.factories import (
    BrandFactory,
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

WIB = ZoneInfo("Asia/Jakarta")
URL = "/finance/recap/"
IN = RecapTransaction.Direction.IN
OUT = RecapTransaction.Direction.OUT


def at(day: int, hour: int = 12, month: int = 9, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, tzinfo=WIB)


class RecapBase(APITestCase):
    """Company with one entity, two accounts, openings closed at period 2026-08 (bank 1,000,000)."""

    def setUp(self) -> None:
        self.company = CompanyFactory()  # cutoff: 25th 22:00 WIB
        self.entity = BusinessEntityFactory(company=self.company)
        self.bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.wallet = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.opening = PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-08",
            is_opening=True,
            closed_at=timezone.now(),
        )
        PeriodCloseBalanceFactory(
            company=self.company,
            period_close=self.opening,
            cash_account=self.bank,
            amount=Decimal("1000000.00"),
        )
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="finance")
        self.client.force_authenticate(user=self.user)
        self.ops = SubcategoryFactory(company=self.company, category=RecapCategory.OPERATIONAL)

    def row(self, **kwargs: Any) -> RecapTransaction:
        kwargs.setdefault("cash_account", self.bank)
        return RecapTransactionFactory(company=self.company, **kwargs)

    def payload(self, **overrides: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "cash_account": str(self.bank.id),
            "occurred_at": at(10).isoformat(),
            "category": "OPERATIONAL",
            "subcategory": str(self.ops.id),
            "label": "Office rent",
            "direction": "OUT",
            "amount": "250000.00",
        }
        body.update(overrides)
        return {k: v for k, v in body.items() if v is not None}  # None = leave the key out

    def list_url(self, **params: str) -> str:
        query = {"scope": f"entity:{self.entity.id}", "period": "2026-09", **params}
        return URL + "?" + "&".join(f"{k}={v}" for k, v in query.items())


class RecapWriteTest(RecapBase):
    def test_frozen_undated_recap_is_visible_without_date_filter(self):
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={
                "recap": {
                    "openings": {},
                    "rows": [
                        {
                            "id": "historical",
                            "occurred_at": None,
                            "cash_account": None,
                            "category": "SALES",
                            "subcategory": None,
                            "direction": "IN",
                            "amount": "10",
                        }
                    ],
                }
            },
        )
        for scope in (f"entity:{self.entity.id}", "company"):
            response = self.client.get(self.list_url(scope=scope))
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.data["results"][0]["occurred_at"])
            self.assertIsNone(response.data["results"][0]["cash_account"])
            filtered = self.client.get(self.list_url(scope=scope, date_from="2026-09-01"))
            self.assertEqual(filtered.data["count"], 0)

    def test_company_entity_filter_returns_owned_rows_and_rejects_outside_scope(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        account = CashAccountFactory(company=self.company, business_entity=other)
        self.row(occurred_at=at(10))
        selected = self.row(cash_account=account, occurred_at=at(11))
        response = self.client.get(self.list_url(scope="company", entity=str(other.id)))
        self.assertEqual(response.data["scope"], "company")
        self.assertEqual([row["id"] for row in response.data["results"]], [str(selected.id)])
        self.assertEqual(response.data["results"][0]["entity"], str(other.id))
        self.assertEqual(self.client.get(self.list_url(entity=str(other.id))).status_code, 404)
        foreign = BusinessEntityFactory()
        self.assertEqual(
            self.client.get(self.list_url(scope="company", entity=str(foreign.id))).status_code, 404
        )

    def test_finance_user_adds_a_typed_row(self) -> None:
        response = self.client.post(URL, self.payload(), format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.data
        self.assertEqual(data["cash_account"], str(self.bank.id))
        self.assertEqual(data["category"], "OPERATIONAL")
        self.assertEqual(data["report_line"], "OPERATIONAL_EXPENSE")
        self.assertEqual(data["subcategory"], str(self.ops.id))
        self.assertEqual(data["subcategory_name"], self.ops.name)
        self.assertEqual(data["direction"], "OUT")
        self.assertEqual(Decimal(data["amount"]), Decimal("250000.00"))
        self.assertFalse(data["is_system"])
        self.assertIsNone(data["transfer_pair"])
        self.assertEqual(RecapTransaction.objects.get().company_id, self.company.id)

    def test_system_only_category_cannot_be_typed(self) -> None:
        for category, direction in (("SALES", "IN"), ("ORDER", "OUT"), ("SHIPPING", "OUT")):
            sub = SubcategoryFactory(company=self.company, category=category)
            response = self.client.post(
                URL,
                self.payload(category=category, direction=direction, subcategory=str(sub.id)),
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, category)

    def test_direction_must_fit_the_category(self) -> None:
        response = self.client.post(URL, self.payload(direction="IN"), format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_loan_and_others_accept_both_directions(self) -> None:
        for category in ("LOAN", "OTHERS"):
            sub = SubcategoryFactory(company=self.company, category=category)
            for direction in ("IN", "OUT"):
                response = self.client.post(
                    URL,
                    self.payload(category=category, direction=direction, subcategory=str(sub.id)),
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_equity_is_money_in_only(self) -> None:
        sub = SubcategoryFactory(company=self.company, category=RecapCategory.EQUITY)

        response = self.client.post(
            URL,
            self.payload(category="EQUITY", direction="OUT", subcategory=str(sub.id)),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_subcategory_is_required_and_must_match_category_be_active_and_same_company(
        self,
    ) -> None:
        other_category = SubcategoryFactory(company=self.company, category=RecapCategory.SALARY)
        inactive = SubcategoryFactory(
            company=self.company, category=RecapCategory.OPERATIONAL, is_active=False
        )
        foreign = SubcategoryFactory(category=RecapCategory.OPERATIONAL)
        bodies = [
            self.payload(subcategory=None),
            self.payload(subcategory=str(other_category.id)),
            self.payload(subcategory=str(inactive.id)),
            self.payload(subcategory=str(foreign.id)),
            self.payload(subcategory="garbage"),
        ]
        no_subcategory = self.payload()
        del no_subcategory["subcategory"]
        bodies.append(no_subcategory)

        for body in bodies:
            response = self.client.post(URL, body, format="json")

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, body)
        self.assertFalse(RecapTransaction.objects.exists())

    def test_amount_must_be_positive(self) -> None:
        for amount in ("0", "-5.00"):
            response = self.client.post(URL, self.payload(amount=amount), format="json")

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_amount_keeps_exact_cents(self) -> None:
        response = self.client.post(URL, self.payload(amount="123456.78"), format="json")

        self.assertEqual(response.data["amount"], "123456.78")

    def test_only_admin_and_finance_write_others_read(self) -> None:
        row = self.row()
        viewer = UserFactory()
        UserProfileFactory(user=viewer, company=self.company, role="warehouse")
        self.client.force_authenticate(user=viewer)

        read = self.client.get(self.list_url())
        create = self.client.post(URL, self.payload(), format="json")
        patch = self.client.patch(f"{URL}{row.id}/", {"label": "x"}, format="json")
        delete = self.client.delete(f"{URL}{row.id}/")

        self.assertEqual(read.status_code, status.HTTP_200_OK)
        self.assertEqual(create.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(patch.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(delete.status_code, status.HTTP_403_FORBIDDEN)

    def test_edit_changes_fields_and_revalidates(self) -> None:
        row = self.row(occurred_at=at(10), category=RecapCategory.OPERATIONAL, subcategory=self.ops)
        other = SubcategoryFactory(company=self.company, category=RecapCategory.OPERATIONAL)

        ok = self.client.patch(
            f"{URL}{row.id}/",
            {"amount": "99.50", "label": "Fixed", "subcategory": str(other.id)},
            format="json",
        )
        bad = self.client.patch(f"{URL}{row.id}/", {"direction": "IN"}, format="json")

        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        self.assertEqual(ok.data["amount"], "99.50")
        self.assertEqual(ok.data["subcategory"], str(other.id))
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)
        row.refresh_from_db()
        self.assertEqual(row.label, "Fixed")
        self.assertEqual(row.direction, OUT)

    def test_row_keeps_working_after_its_subcategory_is_deactivated(self) -> None:
        row = self.row(occurred_at=at(10), subcategory=self.ops)
        self.ops.is_active = False
        self.ops.save()

        keep = self.client.patch(f"{URL}{row.id}/", {"amount": "5.00"}, format="json")
        switch = self.client.patch(
            f"{URL}{row.id}/", {"subcategory": str(self.ops.id), "label": "x"}, format="json"
        )
        fresh = SubcategoryFactory(
            company=self.company, category=RecapCategory.OPERATIONAL, is_active=False
        )
        to_inactive = self.client.patch(
            f"{URL}{row.id}/", {"subcategory": str(fresh.id)}, format="json"
        )

        self.assertEqual(keep.status_code, status.HTTP_200_OK)
        self.assertEqual(switch.status_code, status.HTTP_200_OK)
        self.assertEqual(to_inactive.status_code, status.HTTP_400_BAD_REQUEST)

    def test_edit_cannot_turn_a_row_into_a_transfer(self) -> None:
        row = self.row(occurred_at=at(10))

        response = self.client.patch(f"{URL}{row.id}/", {"category": "TRANSFER"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delete_removes_the_row(self) -> None:
        row = self.row(occurred_at=at(10))

        response = self.client.delete(f"{URL}{row.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(RecapTransaction.objects.exists())

    def test_system_rows_cannot_be_edited_or_deleted(self) -> None:
        row = self.row(occurred_at=at(10), is_system=True)

        patch = self.client.patch(f"{URL}{row.id}/", {"label": "x"}, format="json")
        delete = self.client.delete(f"{URL}{row.id}/")

        self.assertEqual(patch.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(delete.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(RecapTransaction.objects.filter(id=row.id).exists())


class RecapTransferTest(RecapBase):
    def transfer(self, **overrides: Any) -> Any:
        body = {
            "cash_account": str(self.bank.id),
            "to_account": str(self.wallet.id),
            "occurred_at": at(10).isoformat(),
            "category": "TRANSFER",
            "label": "Move to wallet",
            "amount": "400000.00",
        }
        body.update(overrides)
        body = {k: v for k, v in body.items() if v is not None}  # None = leave the key out
        return self.client.post(URL, body, format="json")

    def test_transfer_makes_two_linked_rows(self) -> None:
        response = self.transfer()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        out = RecapTransaction.objects.get(cash_account=self.bank)
        into = RecapTransaction.objects.get(cash_account=self.wallet)
        self.assertEqual((out.direction, into.direction), (OUT, IN))
        self.assertEqual(out.amount, Decimal("400000.00"))
        self.assertEqual(into.amount, Decimal("400000.00"))
        self.assertEqual(out.transfer_pair_id, into.id)
        self.assertEqual(into.transfer_pair_id, out.id)
        self.assertIsNone(out.subcategory_id)
        self.assertEqual(response.data["id"], str(out.id))
        self.assertIsNone(response.data["report_line"])

    def test_shopee_withdrawal_warns_without_rejecting(self) -> None:
        MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, cash_account=self.wallet
        )
        response = self.transfer(
            cash_account=str(self.wallet.id), to_account=str(self.bank.id), amount="10.00"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["warnings"][0]["code"], "shopee_withdrawal_exceeds_expected")

    def test_bank_transfer_has_no_warning(self) -> None:
        response = self.transfer(amount="2000000.00")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("warnings", response.data)

    def test_shopee_withdrawal_within_balance_has_no_warning(self) -> None:
        MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, cash_account=self.wallet
        )
        PeriodCloseBalanceFactory(
            company=self.company,
            period_close=self.opening,
            cash_account=self.wallet,
            amount=Decimal("100.00"),
        )
        response = self.transfer(
            cash_account=str(self.wallet.id), to_account=str(self.bank.id), amount="50.00"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("warnings", response.data)

    def test_transfer_needs_a_different_destination_account(self) -> None:
        to_itself = self.transfer(to_account=str(self.bank.id))
        no_target = self.transfer(to_account=None)

        self.assertEqual(to_itself.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(no_target.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(RecapTransaction.objects.exists())

    def test_transfer_takes_no_subcategory(self) -> None:
        response = self.transfer(subcategory=str(self.ops.id))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_editing_either_side_updates_both(self) -> None:
        self.transfer()
        into = RecapTransaction.objects.get(cash_account=self.wallet)

        response = self.client.patch(
            f"{URL}{into.id}/",
            {"amount": "10.00", "label": "Fixed", "occurred_at": at(12).isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for row in RecapTransaction.objects.all():
            self.assertEqual(row.amount, Decimal("10.00"))
            self.assertEqual(row.label, "Fixed")
            self.assertEqual(row.occurred_at, at(12))

    def test_transfer_sides_cannot_change_category_account_or_direction(self) -> None:
        self.transfer()
        out = RecapTransaction.objects.get(cash_account=self.bank)

        response = self.client.patch(f"{URL}{out.id}/", {"direction": "IN"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deleting_either_side_deletes_both(self) -> None:
        self.transfer()
        out = RecapTransaction.objects.get(cash_account=self.bank)

        response = self.client.delete(f"{URL}{out.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(RecapTransaction.objects.exists())

    def test_transfer_nets_to_zero_across_the_entity_but_moves_each_account(self) -> None:
        self.transfer()

        both = self.client.get(self.list_url())
        bank = self.client.get(self.list_url(account=str(self.bank.id)))
        wallet = self.client.get(self.list_url(account=str(self.wallet.id)))

        self.assertEqual(Decimal(both.data["totals"]["in"]), Decimal("400000.00"))
        self.assertEqual(Decimal(both.data["totals"]["out"]), Decimal("400000.00"))
        self.assertEqual(Decimal(bank.data["closing"]), Decimal("600000.00"))
        self.assertEqual(Decimal(wallet.data["closing"]), Decimal("400000.00"))


class RecapSwitchedOffEntityTest(RecapBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity.is_active = False
        self.entity.save()

    def test_a_row_can_still_be_added_and_read(self) -> None:
        created = self.client.post(URL, self.payload(), format="json")
        listed = self.client.get(self.list_url())

        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        self.assertEqual([row["id"] for row in listed.data["results"]], [created.data["id"]])

    def test_money_can_still_be_transferred(self) -> None:
        response = self.client.post(
            URL,
            self.payload(
                category="TRANSFER",
                subcategory=None,
                direction=None,
                to_account=str(self.wallet.id),
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(RecapTransaction.objects.count(), 2)


class RecapGateTest(RecapBase):
    def test_write_on_an_entity_without_openings_is_409(self) -> None:
        account = CashAccountFactory(company=self.company)

        response = self.client.post(URL, self.payload(cash_account=str(account.id)), format="json")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "openings_required")

    def test_single_account_view_of_an_entity_without_openings_is_409(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        account = CashAccountFactory(company=self.company, business_entity=entity)

        response = self.client.get(
            f"{URL}?scope=entity:{entity.id}&period=2026-09&account={account.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "openings_required")

    def test_scope_view_without_account_filter_still_lists_when_entity_has_no_openings(
        self,
    ) -> None:
        entity = BusinessEntityFactory(company=self.company)

        response = self.client.get(f"{URL}?scope=entity:{entity.id}&period=2026-09")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [])

    def test_row_dated_into_the_openings_period_or_before_is_rejected(self) -> None:
        for moment in (at(10, month=8), at(10, month=3)):
            response = self.client.post(
                URL, self.payload(occurred_at=moment.isoformat()), format="json"
            )

            self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
            self.assertEqual(response.data["code"], "period_closed")

    def test_first_moment_after_the_openings_cutoff_is_open(self) -> None:
        moment = datetime(2026, 8, 25, 22, 0, 1, tzinfo=WIB)

        response = self.client.post(
            URL, self.payload(occurred_at=moment.isoformat()), format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_row_dated_into_a_closed_period_is_rejected(self) -> None:
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-09", is_opening=False
        )

        response = self.client.post(
            URL, self.payload(occurred_at=at(10).isoformat()), format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "period_closed")

    def test_period_closed_for_another_entity_does_not_block(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        PeriodCloseFactory(
            company=self.company, business_entity=other, period="2026-09", is_opening=False
        )

        response = self.client.post(URL, self.payload(), format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_edit_checks_both_the_old_and_the_new_date(self) -> None:
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-10", is_opening=False
        )
        open_row = self.row(occurred_at=at(10))
        closed_row = self.row(occurred_at=at(10, month=10))
        closed_row_id = closed_row.id

        into_closed = self.client.patch(
            f"{URL}{open_row.id}/", {"occurred_at": at(10, month=10).isoformat()}, format="json"
        )
        out_of_closed = self.client.patch(
            f"{URL}{closed_row_id}/", {"occurred_at": at(11).isoformat()}, format="json"
        )

        self.assertEqual(into_closed.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(out_of_closed.status_code, status.HTTP_409_CONFLICT)

    def test_delete_checks_the_rows_date(self) -> None:
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-10", is_opening=False
        )
        row = self.row(occurred_at=at(10, month=10))

        response = self.client.delete(f"{URL}{row.id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(RecapTransaction.objects.filter(id=row.id).exists())


class RecapListTest(RecapBase):
    def test_scope_and_period_are_required_and_validated(self) -> None:
        for query in (
            "",
            "?scope=company",
            "?period=2026-09",
            "?scope=company&period=2026-13",
            "?scope=nonsense&period=2026-09",
        ):
            response = self.client.get(URL + query)

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, query)

    def test_header_block_has_scope_period_bounds_and_statuses(self) -> None:
        closed_at = timezone.now()
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            closed_at=closed_at,
        )
        open_entity = BusinessEntityFactory(company=self.company)

        response = self.client.get(f"{URL}?scope=company&period=2026-09")

        self.assertEqual(response.data["scope"], "company")
        self.assertEqual(
            response.data["period"],
            {"start": at(25, 22, month=8).isoformat(), "end": at(25, 22).isoformat()},
        )
        statuses = {s["entity"]: s for s in response.data["statuses"]}
        groups = {group["brand"]: group["statuses"] for group in response.data["statuses_by_brand"]}
        self.assertIn(statuses[str(self.entity.id)], groups[str(self.entity.brand_id)])
        self.assertEqual(statuses[str(self.entity.id)]["status"], "CLOSED")
        self.assertEqual(statuses[str(self.entity.id)]["closed_at"], closed_at)
        self.assertEqual(statuses[str(open_entity.id)]["status"], "OPEN")
        self.assertIsNone(statuses[str(open_entity.id)]["closed_at"])

    def test_periods_at_or_before_the_openings_period_show_closed(self) -> None:
        for period in ("2026-08", "2026-07"):
            response = self.client.get(f"{URL}?scope=company&period={period}")

            self.assertEqual(response.data["statuses"][0]["status"], "CLOSED", period)
        later = self.client.get(f"{URL}?scope=company&period=2026-09")
        self.assertEqual(later.data["statuses"][0]["status"], "OPEN")

    def test_period_is_previous_cutoff_exclusive_to_this_cutoff_inclusive(self) -> None:
        self.row(occurred_at=at(25, 22, month=8), label="at previous cutoff")
        first = self.row(occurred_at=datetime(2026, 8, 25, 22, 0, 1, tzinfo=WIB))
        last = self.row(occurred_at=at(25, 22))
        self.row(occurred_at=datetime(2026, 9, 25, 22, 0, 1, tzinfo=WIB), label="next period")

        response = self.client.get(self.list_url())

        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {str(first.id), str(last.id)})

    def test_newest_first_with_totals_over_the_filtered_set(self) -> None:
        old = self.row(occurred_at=at(5), direction=OUT, amount=Decimal("100.10"))
        new = self.row(occurred_at=at(20), direction=OUT, amount=Decimal("200.20"))
        income = self.row(
            occurred_at=at(10),
            direction=IN,
            amount=Decimal("1000.05"),
            category=RecapCategory.EQUITY,
        )

        response = self.client.get(self.list_url())

        self.assertEqual(
            [r["id"] for r in response.data["results"]],
            [str(new.id), str(income.id), str(old.id)],
        )
        self.assertEqual(response.data["totals"], {"in": "1000.05", "out": "300.30"})
        self.assertEqual(response.data["count"], 3)
        self.assertNotIn("balance", response.data["results"][0])
        self.assertIsNone(response.data["opening"])
        self.assertIsNone(response.data["closing"])

    def test_empty_period_has_zero_totals(self) -> None:
        response = self.client.get(self.list_url())

        self.assertEqual(response.data["totals"], {"in": "0.00", "out": "0.00"})

    def test_filters_by_account_category_subcategory_and_direction(self) -> None:
        marketing = SubcategoryFactory(company=self.company, category=RecapCategory.MARKETING)
        on_bank = self.row(occurred_at=at(5), subcategory=self.ops)
        on_wallet = self.row(occurred_at=at(6), cash_account=self.wallet, subcategory=self.ops)
        ads = self.row(occurred_at=at(7), category=RecapCategory.MARKETING, subcategory=marketing)
        salary_in = self.row(
            occurred_at=at(8),
            category=RecapCategory.EQUITY,
            direction=IN,
            subcategory=SubcategoryFactory(company=self.company, category=RecapCategory.EQUITY),
        )

        def ids(**params: str) -> set[str]:
            response = self.client.get(self.list_url(**params))
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return {r["id"] for r in response.data["results"]}

        self.assertEqual(ids(account=str(self.wallet.id)), {str(on_wallet.id)})
        self.assertEqual(ids(category="MARKETING"), {str(ads.id)})
        self.assertEqual(ids(subcategory=str(marketing.id)), {str(ads.id)})
        self.assertEqual(ids(direction="IN"), {str(salary_in.id)})
        self.assertEqual(
            ids(category="OPERATIONAL", direction="OUT", account=str(self.bank.id)),
            {str(on_bank.id)},
        )

    def test_dates_are_whole_days_inclusive_in_company_timezone(self) -> None:
        before = self.row(occurred_at=datetime(2026, 9, 9, 23, 59, 59, tzinfo=WIB))
        first = self.row(occurred_at=datetime(2026, 9, 10, 0, 0, 0, tzinfo=WIB))
        last = self.row(occurred_at=datetime(2026, 9, 12, 23, 59, 59, tzinfo=WIB))
        after = self.row(occurred_at=datetime(2026, 9, 13, 0, 0, 0, tzinfo=WIB))

        response = self.client.get(self.list_url(date_from="2026-09-10", date_to="2026-09-12"))

        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {str(first.id), str(last.id)})
        self.assertNotIn(str(before.id), ids)
        self.assertNotIn(str(after.id), ids)

    def test_dates_are_clipped_to_the_period(self) -> None:
        inside = self.row(occurred_at=at(1))
        self.row(occurred_at=at(24, 12, month=8))

        response = self.client.get(self.list_url(date_from="2026-08-20", date_to="2026-09-02"))

        self.assertEqual([r["id"] for r in response.data["results"]], [str(inside.id)])

    def test_scope_entity_brand_and_company(self) -> None:
        sibling = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        sibling_account = CashAccountFactory(company=self.company, business_entity=sibling)
        stranger = BusinessEntityFactory(company=self.company)
        stranger_account = CashAccountFactory(company=self.company, business_entity=stranger)
        mine = self.row(occurred_at=at(5))
        sibling_row = self.row(occurred_at=at(6), cash_account=sibling_account)
        stranger_row = self.row(occurred_at=at(7), cash_account=stranger_account)

        def ids(scope: str) -> set[str]:
            response = self.client.get(f"{URL}?scope={scope}&period=2026-09")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return {r["id"] for r in response.data["results"]}

        self.assertEqual(ids(f"entity:{self.entity.id}"), {str(mine.id)})
        self.assertEqual(ids(f"brand:{self.entity.brand_id}"), {str(mine.id), str(sibling_row.id)})
        self.assertEqual(ids("company"), {str(mine.id), str(sibling_row.id), str(stranger_row.id)})

    def test_list_is_paginated_with_the_project_pagination(self) -> None:
        for i in range(25):
            self.row(occurred_at=at(10) + timedelta(minutes=i))

        first = self.client.get(self.list_url())
        second = self.client.get(self.list_url(page="2"))

        self.assertEqual(first.data["count"], 25)
        self.assertEqual(len(first.data["results"]), 20)
        self.assertEqual(len(second.data["results"]), 5)
        self.assertEqual(Decimal(second.data["totals"]["out"]), Decimal("25000.00"))


class RecapBalanceTest(RecapBase):
    def balance_url(self, **params: str) -> str:
        return self.list_url(account=str(self.bank.id), **params)

    def test_one_account_returns_opening_per_row_balance_and_closing(self) -> None:
        self.row(occurred_at=at(5), direction=OUT, amount=Decimal("100000.00"))
        self.row(
            occurred_at=at(6),
            direction=IN,
            amount=Decimal("50000.50"),
            category=RecapCategory.EQUITY,
        )
        self.row(occurred_at=at(7), direction=OUT, amount=Decimal("0.25"))

        response = self.client.get(self.balance_url())

        self.assertEqual(response.data["opening"], "1000000.00")
        self.assertEqual(
            [r["balance"] for r in response.data["results"]],
            ["900000.00", "950000.50", "950000.25"],
        )
        self.assertEqual(response.data["closing"], "950000.25")
        self.assertEqual(response.data["totals"], {"in": "50000.50", "out": "100000.25"})

    def test_balance_view_is_oldest_first_with_created_order_breaking_ties(self) -> None:
        first = self.row(occurred_at=at(5), direction=OUT, amount=Decimal("10.00"))
        second = self.row(occurred_at=at(5), direction=OUT, amount=Decimal("20.00"))

        response = self.client.get(self.balance_url())

        self.assertEqual(
            [r["id"] for r in response.data["results"]], [str(first.id), str(second.id)]
        )
        self.assertEqual(response.data["results"][1]["balance"], "999970.00")

    def test_system_rows_count_toward_the_balance(self) -> None:
        self.row(occurred_at=at(5), is_system=True, amount=Decimal("5.00"))

        response = self.client.get(self.balance_url())

        self.assertEqual(response.data["closing"], "999995.00")

    def test_balance_is_correct_across_pages(self) -> None:
        for i in range(25):
            self.row(occurred_at=at(10) + timedelta(minutes=i), amount=Decimal("1000.00"))

        second = self.client.get(self.balance_url(page="2"))

        self.assertEqual(second.data["opening"], "1000000.00")
        self.assertEqual(second.data["results"][0]["balance"], "979000.00")
        self.assertEqual(second.data["results"][-1]["balance"], "975000.00")
        self.assertEqual(second.data["closing"], "975000.00")

    def test_opening_starts_from_the_latest_earlier_close_balance(self) -> None:
        sept = PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-09", is_opening=False
        )
        PeriodCloseBalanceFactory(
            company=self.company,
            period_close=sept,
            cash_account=self.bank,
            amount=Decimal("1200000.00"),
        )
        self.row(occurred_at=at(1, month=10), amount=Decimal("700.00"))

        whole = self.client.get(self.list_url(period="2026-10", account=str(self.bank.id)))
        later = self.client.get(
            self.list_url(period="2026-10", account=str(self.bank.id), date_from="2026-10-05")
        )

        self.assertEqual(whole.data["opening"], "1200000.00")
        self.assertEqual(whole.data["results"][0]["balance"], "1199300.00")
        self.assertEqual(later.data["opening"], "1199300.00")
        self.assertEqual(later.data["closing"], "1199300.00")

    def test_opening_with_a_date_range_includes_earlier_rows_of_the_period(self) -> None:
        self.row(occurred_at=at(5), direction=OUT, amount=Decimal("100.00"))
        self.row(
            occurred_at=at(9, 23),
            direction=IN,
            amount=Decimal("30.00"),
            category=RecapCategory.EQUITY,
        )
        self.row(occurred_at=at(10, 0), direction=OUT, amount=Decimal("1.00"))
        self.row(occurred_at=at(20), direction=OUT, amount=Decimal("5.00"))

        response = self.client.get(self.balance_url(date_from="2026-09-10", date_to="2026-09-10"))

        self.assertEqual(response.data["opening"], "999930.00")
        self.assertEqual([r["balance"] for r in response.data["results"]], ["999929.00"])
        self.assertEqual(response.data["closing"], "999929.00")

    def test_opening_ignores_other_accounts(self) -> None:
        self.row(occurred_at=at(5), cash_account=self.wallet, amount=Decimal("999.00"))

        response = self.client.get(self.balance_url())

        self.assertEqual(response.data["opening"], "1000000.00")

    def test_account_added_after_the_openings_starts_from_zero(self) -> None:
        late = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.row(
            occurred_at=at(5),
            cash_account=late,
            direction=IN,
            amount=Decimal("40.00"),
            category=RecapCategory.EQUITY,
        )

        response = self.client.get(self.list_url(account=str(late.id)))

        self.assertEqual(response.data["opening"], "0.00")
        self.assertEqual(response.data["closing"], "40.00")

    def test_account_outside_the_requested_scope_is_rejected(self) -> None:
        other = BusinessEntityFactory(company=self.company)

        response = self.client.get(
            f"{URL}?scope=entity:{other.id}&period=2026-09&account={self.bank.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_other_filters_turn_balance_mode_off(self) -> None:
        self.row(occurred_at=at(5), subcategory=self.ops)

        for extra in (
            {"category": "OPERATIONAL"},
            {"direction": "OUT"},
            {"subcategory": str(self.ops.id)},
        ):
            response = self.client.get(self.balance_url(**extra))

            self.assertIsNone(response.data["opening"])
            self.assertIsNone(response.data["closing"])
            self.assertNotIn("balance", response.data["results"][0])


class RecapCrossCompanyTest(RecapBase):
    def test_foreign_ids_are_404_on_every_endpoint(self) -> None:
        foreign_entity = BusinessEntityFactory()
        foreign_account = CashAccountFactory()
        foreign_row = RecapTransactionFactory()
        foreign_sub = SubcategoryFactory()
        foreign_brand = BrandFactory()

        responses = [
            self.client.get(f"{URL}?scope=entity:{foreign_entity.id}&period=2026-09"),
            self.client.get(f"{URL}?scope=brand:{foreign_brand.id}&period=2026-09"),
            self.client.get(self.list_url(account=str(foreign_account.id))),
            self.client.get(self.list_url(subcategory=str(foreign_sub.id))),
            self.client.get(f"{URL}?scope=entity:garbage&period=2026-09"),
            self.client.post(
                URL, self.payload(cash_account=str(foreign_account.id)), format="json"
            ),
            self.client.post(
                URL,
                self.payload(
                    category="TRANSFER",
                    subcategory=None,
                    direction=None,
                    to_account=str(foreign_account.id),
                ),
                format="json",
            ),
            self.client.patch(f"{URL}{foreign_row.id}/", {"label": "x"}, format="json"),
            self.client.delete(f"{URL}{foreign_row.id}/"),
        ]

        for response in responses:
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(RecapTransaction.objects.count(), 1)

    def test_listing_never_includes_another_companys_rows(self) -> None:
        RecapTransactionFactory()
        mine = self.row(occurred_at=at(5))

        response = self.client.get(f"{URL}?scope=company&period=2026-09")

        self.assertEqual([r["id"] for r in response.data["results"]], [str(mine.id)])
