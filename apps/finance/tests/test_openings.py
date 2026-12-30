from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.test import APITestCase

from apps.finance.models import PeriodClose
from apps.finance.services.openings_service import require_openings, save_openings
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
)
from apps.inventory.services.opening_fifo_service import opening_fifo_reference
from apps.inventory.tests.factories import ProductCogsFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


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
        body = {"entity": str(self.entity.id), "period": "2026-09", "fresh_start": True}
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

    def test_openings_can_still_be_saved_for_a_switched_off_entity(self) -> None:
        self.entity.is_active = False
        self.entity.save()

        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_opening_period_must_match_previously_imported_fifo(self) -> None:
        ProductCogsFactory(
            company=self.company,
            buying_entity=self.entity,
            reference_number=opening_fifo_reference(self.entity),
            transaction_date="2026-09-25",
        )
        self.assertEqual(self._post(period="2026-08").status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._post(period="2026-09").status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._post(period="2026-08").status_code, status.HTTP_400_BAD_REQUEST)

    def test_openings_post_rejects_manual_balances_and_requires_fresh_start(self) -> None:
        for overrides in (
            {},
            {"fresh_start": False},
            {"fresh_start": True, "accounts": [{"account": str(self.bank.id), "amount": "1.00"}]},
            {"fresh_start": True, "lines": {"equipment": "1.00"}},
        ):
            with self.subTest(overrides=overrides):
                response = self.client.post(
                    "/finance/openings/",
                    {"entity": str(self.entity.id), "period": "2026-09", **overrides},
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        read = self.client.get(f"/finance/openings/?entity={self.entity.id}")
        self.assertFalse(read.data["has_openings"])

    def test_fresh_start_saves_every_active_account_and_line_at_zero(self) -> None:
        archived = CashAccountFactory(
            company=self.company, business_entity=self.entity, is_active=False
        )

        response = self._post()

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

    def test_latest_imported_period_can_be_opening_without_losing_frozen_reports(self) -> None:
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-08",
            is_opening=False,
            snapshot={"retroloaded": True},
        )
        close = PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={"retroloaded": True, "financial_position": {"value": "10"}},
        )
        self.assertEqual(self._post(period="2026-08").status_code, status.HTTP_400_BAD_REQUEST)
        response = self._post()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("financial_position", response.data["lines"])
        close.refresh_from_db()
        self.assertTrue(close.is_opening)
        self.assertEqual(close.snapshot["financial_position"], {"value": "10"})
        self.assertEqual(self._post().status_code, status.HTTP_200_OK)
        self.assertEqual(self._post(period="2026-10").status_code, status.HTTP_400_BAD_REQUEST)
        close.refresh_from_db()
        self.assertEqual(close.snapshot["financial_position"], {"value": "10"})

    def test_imported_wallet_sale_protects_opening_cutoff_and_balance(self) -> None:
        self._post()
        channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, cash_account=self.wallet
        )
        RecapTransactionFactory(
            company=self.company, cash_account=self.wallet, go_live_sales_channel=channel
        )
        self.assertEqual(self._post().status_code, status.HTTP_200_OK)
        with self.assertRaises(ValidationError):
            save_openings(self.entity, "2026-08", True, [], {}, self.admin)
        with self.assertRaises(ValidationError):
            save_openings(
                self.entity,
                "2026-09",
                False,
                [{"account": str(self.wallet.pk), "amount": Decimal("1.00")}],
                {},
                self.admin,
            )
        self.wallet.is_active = False
        self.wallet.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            save_openings(self.entity, "2026-09", True, [], {}, self.admin)
        result, created = save_openings(
            self.entity,
            "2026-09",
            False,
            [{"account": str(self.wallet.pk), "amount": Decimal("0.00")}],
            {"equipment": Decimal("5.00")},
            self.admin,
        )
        self.assertFalse(created)
        self.assertEqual(result["lines"]["equipment"], "5.00")

    def test_fresh_start_rejects_periods_without_representable_cutoffs(self) -> None:
        for period in ("0000-12", "0001-01"):
            with self.subTest(period=period):
                response = self._post(period=period)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("period", response.data)

        read = self.client.get(f"/finance/openings/?entity={self.entity.id}")
        self.assertFalse(read.data["has_openings"])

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
