from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.finance.financial_position_stock import (
    financial_position_stock,
    financial_position_stock_rows,
)
from apps.finance.models import PurchaseOrderUpcomingEntry
from apps.finance.tests.test_financial_position import UpcomingFactory
from apps.inventory.tests.factories import ProductCogsFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.tests.factories import PurchaseOrderDetailFactory, PurchaseOrderFactory
from core.factories import CompanyFactory


class FinancialPositionStockTest(TestCase):
    def test_paid_and_received_rows_are_scoped_and_signed(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        other = BusinessEntityFactory(company=company)
        po = PurchaseOrderFactory(company=company, buying_entity=entity)
        other_po = PurchaseOrderFactory(company=company, buying_entity=other)
        detail = PurchaseOrderDetailFactory(company=company, purchase_order=po)
        now = timezone.now()
        UpcomingFactory(
            company=company,
            purchase_order=po,
            occurred_at=now,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("100"),
        )
        UpcomingFactory(
            company=company,
            purchase_order=other_po,
            occurred_at=now,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("500"),
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            purchase_order_detail=detail,
            original_cost=Decimal("30"),
            transaction_date=date.today(),
        )
        rows = financial_position_stock_rows(
            company,
            entity,
            now - timedelta(days=1),
            timezone.now() + timedelta(seconds=1),
            include_receipts=True,
        )
        self.assertCountEqual(
            [row["amount"] for row in rows["Upcoming Inventory"]], [Decimal("100"), Decimal("-30")]
        )
        self.assertEqual([row["amount"] for row in rows["Inventory"]], [Decimal("30")])

    def test_owned_stock_uses_exact_and_legacy_costs(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        other = BusinessEntityFactory(company=company)
        ProductCogsFactory(
            company=company, buying_entity=entity, remaining_qty=2, remaining_cost=Decimal("15.25")
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            remaining_qty=3,
            remaining_cost=None,
            cogs_amount=Decimal("10"),
        )
        ProductCogsFactory(
            company=company, buying_entity=other, remaining_qty=1, remaining_cost=Decimal("100")
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            remaining_qty=1,
            remaining_cost=Decimal("50"),
            is_active=False,
        )
        self.assertEqual(financial_position_stock(company, entity)["inventory"], Decimal("45.25"))

    def test_upcoming_deducts_received_stock_once_per_purchase_order(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        po = PurchaseOrderFactory(company=company, buying_entity=entity)
        detail = PurchaseOrderDetailFactory(company=company, purchase_order=po)
        UpcomingFactory(
            company=company,
            purchase_order=po,
            occurred_at=timezone.now(),
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("100"),
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            purchase_order_detail=detail,
            transaction_date=date.today(),
            original_qty=3,
            original_cost=Decimal("30"),
            remaining_qty=2,
            remaining_cost=Decimal("20"),
            is_active=False,
        )
        self.assertEqual(
            financial_position_stock(company, entity)["upcoming_inventory"], Decimal("70")
        )
