from datetime import (
    datetime,
    timezone as utc_timezone,
)
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.finance.models import IntercompanyFifoPosting
from apps.finance.services.period_close_service import reopen_period
from apps.finance.services.period_service import period_for
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import StockValueEntry
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.sales.services.sales_service import SalesOrderService
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class IntercompanyFifoTest(APITestCase):
    def test_sale_posts_fifo_cost_to_both_entities(self):
        company = CompanyFactory()
        seller = BusinessEntityFactory(company=company)
        owner = BusinessEntityFactory(company=company)
        user = UserFactory()
        UserProfileFactory(user=user, company=company, role="finance")
        self.client.force_authenticate(user=user)
        order = SalesOrderFactory(company=company)
        item = SalesOrderItemFactory(sales_order=order, business_entity=seller, quantity=2)
        item.product_variant.product.company = company
        item.product_variant.product.business_entity = seller
        item.product_variant.product.save(update_fields=["company", "business_entity"])
        item.product_variant.company = company
        item.product_variant.total_available_qty = 2
        item.product_variant.save(update_fields=["company", "total_available_qty"])
        ProductVariantWarehouseFactory(
            company=company,
            warehouse=order.warehouse,
            product_variant=item.product_variant,
            physical_qty=2,
        )
        ProductCogsFactory(
            company=company,
            warehouse=order.warehouse,
            product_variant=item.product_variant,
            buying_entity=owner,
            original_qty=2,
            remaining_qty=2,
            original_cost=Decimal("25"),
            remaining_cost=Decimal("25"),
        )
        moment = datetime(2026, 9, 5, tzinfo=utc_timezone.utc)
        SalesOrderService().confirm_order(order, moment)
        period = period_for(company, moment)
        for entity, section, key in (
            (owner, "assets", "other_receivable"),
            (seller, "liabilities_equity", "other_payable"),
        ):
            response = self.client.get(
                "/finance/reports/financial-position/",
                {"scope": f"entity:{entity.pk}", "period": period},
            )
            self.assertEqual(response.status_code, 200)
            row = next(row for row in response.data[section] if row["key"] == key)
            self.assertEqual(Decimal(row["amount"]), Decimal("25"))
        for entity, cogs, gross in ((seller, "25", "200000"), (owner, "0", "0")):
            response = self.client.get(
                "/finance/reports/income-statement/",
                {"scope": f"entity:{entity.pk}", "period": period},
            )
            self.assertEqual(response.status_code, 200)
            lines = {line["label"]: line["amount"] for line in response.data["lines"]}
            self.assertEqual(Decimal(lines["COGS"]), Decimal(cogs))
            self.assertEqual(Decimal(lines["Gross Revenue"]), Decimal(gross))
        SalesOrderService().cancel_order(order, moment)
        for entity, section, key in (
            (owner, "assets", "other_receivable"),
            (seller, "liabilities_equity", "other_payable"),
        ):
            response = self.client.get(
                "/finance/reports/financial-position/",
                {"scope": f"entity:{entity.pk}", "period": period},
            )
            row = next(row for row in response.data[section] if row["key"] == key)
            self.assertEqual(Decimal(row["amount"]), Decimal("0"))

    def test_closed_owner_period_books_forward_and_carries_balance(self):
        self._sell_in_closed_owner_period_then_cancel(sold_before_stock_rows=False)

    def test_cancelling_a_sale_without_stock_rows_lands_with_its_debt_row(self):
        self._sell_in_closed_owner_period_then_cancel(sold_before_stock_rows=True)

    def _sell_in_closed_owner_period_then_cancel(self, *, sold_before_stock_rows: bool) -> None:
        company = CompanyFactory()
        seller = BusinessEntityFactory(company=company)
        owner = BusinessEntityFactory(company=company)
        user = UserFactory()
        UserProfileFactory(user=user, company=company, role="finance")
        self.client.force_authenticate(user=user)
        moment = datetime(2026, 9, 5, tzinfo=utc_timezone.utc)
        period = period_for(company, moment)
        position = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"entity:{owner.pk}", "period": period},
        ).data
        PeriodCloseFactory(
            company=company,
            business_entity=owner,
            period=period,
            is_opening=False,
            snapshot={"financial_position": position},
        )
        order = SalesOrderFactory(company=company)
        item = SalesOrderItemFactory(sales_order=order, business_entity=seller, quantity=2)
        item.product_variant.product.company = company
        item.product_variant.product.business_entity = seller
        item.product_variant.product.save(update_fields=["company", "business_entity"])
        item.product_variant.company = company
        item.product_variant.total_available_qty = 2
        item.product_variant.save(update_fields=["company", "total_available_qty"])
        ProductVariantWarehouseFactory(
            company=company,
            warehouse=order.warehouse,
            product_variant=item.product_variant,
            physical_qty=2,
        )
        ProductCogsFactory(
            company=company,
            warehouse=order.warehouse,
            product_variant=item.product_variant,
            buying_entity=owner,
            original_qty=2,
            remaining_qty=2,
            original_cost=Decimal("25"),
            remaining_cost=Decimal("25"),
        )
        SalesOrderService().confirm_order(order, moment)
        year, month = map(int, period.split("-"))
        for offset, expected in ((0, "0"), (1, "25"), (2, "25")):
            index = year * 12 + month - 1 + offset
            target = f"{index // 12:04d}-{index % 12 + 1:02d}"
            response = self.client.get(
                "/finance/reports/financial-position/",
                {"scope": f"entity:{owner.pk}", "period": target},
            )
            self.assertEqual(response.status_code, 200)
            row = next(row for row in response.data["assets"] if row["key"] == "other_receivable")
            self.assertEqual(Decimal(row["amount"]), Decimal(expected))

        sale_period = IntercompanyFifoPosting.objects.get().owner_period
        self.assertGreater(sale_period, period)
        self.assertEqual(StockValueEntry.objects.get().owner_period, sale_period)
        if sold_before_stock_rows:
            StockValueEntry.objects.all().delete()

        reopen_period(owner, period, user, "Cancel the sale")
        SalesOrderService().cancel_order(order, moment)
        self.assertEqual(
            StockValueEntry.objects.get(cause="cancel").owner_period,
            IntercompanyFifoPosting.objects.get(amount__lt=0).owner_period,
        )
        self.assertEqual(StockValueEntry.objects.get(cause="cancel").owner_period, sale_period)
        for offset in (0, 1):
            index = year * 12 + month - 1 + offset
            target = f"{index // 12:04d}-{index % 12 + 1:02d}"
            response = self.client.get(
                "/finance/reports/financial-position/",
                {"scope": f"entity:{owner.pk}", "period": target},
            )
            self.assertEqual(response.status_code, 200)
            row = next(row for row in response.data["assets"] if row["key"] == "other_receivable")
            self.assertEqual(Decimal(row["amount"]), Decimal("0"))
