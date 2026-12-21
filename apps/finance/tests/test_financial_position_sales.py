from datetime import datetime, timezone
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone as django_timezone
from rest_framework.exceptions import ValidationError

from apps.finance.financial_position_sales import financial_position_sales
from apps.finance.models import AccountsReceivable
from apps.finance.tests.factories import ShopeeIncomeEntryFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.services.manual_payment_service import record_manual_payment
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory, SalesReturnFactory
from core.factories import CompanyFactory


class FinancialPositionSalesTest(TestCase):
    def test_manual_payment_rejects_missing_or_wrong_entity_lines(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        other = BusinessEntityFactory(company=company)
        channel = MarketplaceConnectionFactory(
            company=company, business_entity=entity, platform="MANUAL"
        )
        order = SalesOrderFactory(
            company=company,
            sales_channel=channel,
            status="DELIVERED",
            confirmed_date=django_timezone.now(),
        )
        with self.assertRaises(ValidationError):
            record_manual_payment(order, "unused", django_timezone.now())
        SalesOrderItemFactory(sales_order=order, business_entity=entity)
        SalesOrderItemFactory(sales_order=order, business_entity=other)
        with self.assertRaises(ValidationError):
            record_manual_payment(order, "unused", django_timezone.now())
        self.assertFalse(AccountsReceivable.objects.filter(sales_order=order).exists())

    def test_manual_payment_releases_remaining_pending_balance(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        channel = MarketplaceConnectionFactory(
            company=company, business_entity=entity, platform="MANUAL"
        )
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        paid = datetime(2026, 9, 4, tzinfo=timezone.utc)
        end = datetime(2026, 10, 1, tzinfo=timezone.utc)
        order = SalesOrderFactory(
            company=company,
            sales_channel=channel,
            source_platform="MANUAL",
            status="COMPLETED",
            confirmed_date=datetime(2026, 9, 2, tzinfo=timezone.utc),
            completed_date=paid,
        )
        SalesOrderItemFactory(sales_order=order, business_entity=entity, line_total=Decimal("100"))
        SalesReturnFactory(
            sales_order=order,
            status="APPROVED",
            refund_amount=Decimal("20"),
            refund_date=datetime(2026, 9, 3, tzinfo=timezone.utc),
        )
        SalesReturnFactory(
            sales_order=order,
            status="APPROVED",
            refund_amount=Decimal("5"),
            refund_date=datetime(2026, 9, 5, tzinfo=timezone.utc),
        )
        AccountsReceivable.objects.create(
            company=company,
            sales_order=order,
            expected_amount=80,
            settled_amount=80,
            status="SETTLED",
        )
        before = financial_position_sales(
            company, entity, start, datetime(2026, 9, 3, 12, tzinfo=timezone.utc)
        )
        after = financial_position_sales(company, entity, start, end)
        self.assertEqual(sum((row["amount"] for row in before), Decimal("0")), Decimal("80"))
        self.assertEqual(sum((row["amount"] for row in after), Decimal("0")), Decimal("0"))

    def test_pre_release_refund_and_release_settle_receivable_once(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        channel = MarketplaceConnectionFactory(company=company, business_entity=entity)
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        end = datetime(2026, 10, 1, tzinfo=timezone.utc)
        order = SalesOrderFactory(
            company=company,
            sales_channel=channel,
            confirmed_date=datetime(2026, 9, 2, tzinfo=timezone.utc),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=entity, line_total=Decimal("100"))
        SalesReturnFactory(
            sales_order=order,
            status="APPROVED",
            refund_amount=Decimal("20"),
            refund_date=datetime(2026, 9, 3, tzinfo=timezone.utc),
        )
        ShopeeIncomeEntryFactory(
            company=company,
            channel=channel,
            sales_order=order,
            applied=True,
            occurred_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
            payload={"gross": "100", "refund": "-20", "marketplace_fee": "0"},
        )
        SalesReturnFactory(
            sales_order=order,
            status="APPROVED",
            refund_amount=Decimal("5"),
            refund_date=datetime(2026, 9, 5, tzinfo=timezone.utc),
        )
        rows = financial_position_sales(company, entity, start, end)
        self.assertCountEqual(
            [row["amount"] for row in rows], [Decimal("100"), Decimal("-20"), Decimal("-80")]
        )
        self.assertEqual(sum((row["amount"] for row in rows), Decimal("0")), Decimal("0"))
