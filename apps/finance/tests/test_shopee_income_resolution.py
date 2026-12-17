from datetime import datetime, timezone
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.finance.models import RecapTransaction
from apps.finance.tests.factories import (
    AccountsReceivableFactory,
    CashAccountFactory,
    HistoricalOrderFactory,
    PeriodCloseFactory,
    ShopeeIncomeEntryFactory,
)
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import UserProfileFactory


class ShopeeIncomeResolutionTest(APITestCase):
    def setUp(self) -> None:
        self.profile = UserProfileFactory(role="admin")
        self.client.force_authenticate(user=self.profile.user)
        self.channel = MarketplaceConnectionFactory(company=self.profile.company)
        self.channel.cash_account = CashAccountFactory(
            company=self.profile.company, business_entity=self.channel.business_entity
        )
        self.channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        self.order = SalesOrderFactory(company=self.profile.company, sales_channel=self.channel)
        SalesOrderItemFactory(sales_order=self.order, business_entity=self.channel.business_entity)

    def test_admin_resolves_unknown_adjustment(self) -> None:
        entry = ShopeeIncomeEntryFactory(
            company=self.profile.company,
            channel=self.channel,
            business_entity=self.channel.business_entity,
            sales_order=self.order,
            source_key="adjustment:synthetic",
            order_number="synthetic",
            occurred_at=datetime(2026, 4, 3, tzinfo=timezone.utc),
            payload={},
            hold_details=[{"type": "unknown_adjustment", "amount": "-12.00"}],
        )
        response = self.client.post(
            f"/finance/uploads/shopee/penghasilan/holds/{entry.pk}/resolve/",
            {"reason": "reviewed", "category": "MARKETING"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        entry.refresh_from_db()
        self.assertTrue(entry.applied)
        self.assertEqual(entry.resolution_reason, "reviewed")
        row = RecapTransaction.objects.get(shopee_income_entry=entry)
        self.assertEqual(row.category, "MARKETING")
        self.assertEqual(row.amount, Decimal("12.00"))

    def test_unknown_order_remains_blocked(self) -> None:
        entry = ShopeeIncomeEntryFactory(
            company=self.profile.company,
            channel=self.channel,
            business_entity=self.channel.business_entity,
            source_key="order:unknown",
            order_number="unknown",
            occurred_at=datetime(2026, 4, 3, tzinfo=timezone.utc),
            payload={},
            hold_details=[{"type": "unknown_order"}],
        )
        response = self.client.post(
            f"/finance/uploads/shopee/penghasilan/holds/{entry.pk}/resolve/",
            {"reason": "reviewed"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        entry.refresh_from_db()
        self.assertFalse(entry.applied)

    def test_historical_resolution_requires_scoped_register_even_with_receivable(self) -> None:
        paid = datetime(2025, 11, 2, tzinfo=timezone.utc)
        self.order.confirmed_date = paid
        self.order.shopee_paid_date = paid
        self.order.marketplace_order_number = "HIST"
        self.order.save(
            update_fields=["confirmed_date", "shopee_paid_date", "marketplace_order_number"]
        )
        AccountsReceivableFactory(company=self.profile.company, sales_order=self.order)
        entry = ShopeeIncomeEntryFactory(
            company=self.profile.company,
            channel=self.channel,
            business_entity=self.channel.business_entity,
            sales_order=self.order,
            source_key="order:HIST",
            order_number="HIST",
            occurred_at=datetime(2026, 4, 3, tzinfo=timezone.utc),
            payload={
                "order_number": "HIST",
                "released_at": "2026-04-03T00:00:00+00:00",
                "gross": "100.00",
                "net": "100.00",
                "refund": "0.00",
                "seller_discounts": "0.00",
                "marketplace_fee": "0.00",
                "marketing": "0.00",
                "tax": "0.00",
                "return_cost": "0.00",
                "unknown": {},
            },
            hold_details=[{"type": "price_mismatch", "amount": "1.00"}],
        )
        url = f"/finance/uploads/shopee/penghasilan/holds/{entry.pk}/resolve/"
        response = self.client.post(url, {"reason": "reviewed"}, format="json")
        self.assertEqual(response.status_code, 400)
        HistoricalOrderFactory(
            company=self.profile.company,
            business_entity=self.channel.business_entity,
            order_id="HIST",
        )
        response = self.client.post(url, {"reason": "reviewed"}, format="json")
        self.assertEqual(response.status_code, 200)
        entry.refresh_from_db()
        self.assertTrue(entry.applied)
        self.assertIsNone(entry.historical_cogs)
