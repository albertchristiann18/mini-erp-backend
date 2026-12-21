from datetime import datetime, timezone
from decimal import Decimal

from django.test import TestCase

from apps.finance.financial_position_sales import financial_position_sales
from apps.finance.tests.factories import ShopeeIncomeEntryFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory, SalesReturnFactory
from core.factories import CompanyFactory


class FinancialPositionSalesTest(TestCase):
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
