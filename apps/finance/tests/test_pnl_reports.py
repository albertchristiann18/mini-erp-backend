from datetime import datetime
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.test import APITestCase

from apps.finance.models import RecapCategory
from apps.finance.tests.factories import (
    CashAccountFactory,
    HistoricalOrderFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
    ShopeeIncomeEntryFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.tests.factories import (
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

WIB = ZoneInfo("Asia/Jakarta")


class PnlReportsTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity
        )
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)

    def report(self, name, scope=None):
        return self.client.get(
            f"/finance/reports/{name}/",
            {
                "scope": scope or f"entity:{self.entity.id}",
                "period": "2026-09",
            },
        )

    def test_a_switched_off_entitys_report_can_still_be_read(self) -> None:
        self.entity.is_active = False
        self.entity.save()

        response = self.report("income-statement")

        self.assertEqual(response.status_code, 200, response.data)

    def test_historical_opening_preserves_unknown_values_for_entity_and_company(self):
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=True,
            snapshot={
                "retroloaded": True,
                "income_statement": {
                    "lines": [
                        {"key": "gross", "label": "Gross Revenue", "amount": None},
                        {"key": "net", "label": "Net Revenue", "amount": "100"},
                        {"key": "cogs", "label": "COGS"},
                        {"key": "legacy_tax", "label": "Legacy Tax", "amount": "5"},
                    ]
                },
                "sales_expenses": {
                    "channels": [
                        {
                            "entity": str(self.entity.pk),
                            "channel": str(self.channel.pk),
                            "gross": None,
                            "net": "100",
                            "marketplace_fee": None,
                        }
                    ],
                    "expenses": [{"category": "Operational", "total": None, "subcategories": []}],
                },
            },
        )
        for scope in (f"entity:{self.entity.pk}", "company"):
            income = self.report("income-statement", scope=scope)
            self.assertEqual(income.status_code, 200)
            lines = {line["key"]: line.get("amount") for line in income.data["lines"]}
            self.assertIsNone(lines["gross"])
            self.assertIsNone(lines["cogs"])
            self.assertEqual(lines["net"], "100")
            self.assertEqual(lines["legacy_tax"], "5")
            sales = self.report("sales-expenses", scope=scope)
            self.assertEqual(sales.status_code, 200)
            self.assertIsNone(sales.data["channels"][0]["gross"])
            self.assertIsNone(sales.data["channels"][0]["marketplace_fee"])
            self.assertIsNone(sales.data["expenses"][0]["total"])

    def test_report_reconciles_revenue_expenses_and_exact_rounding(self):
        moment = datetime(2026, 9, 10, 12, tzinfo=WIB)
        order = SalesOrderFactory(
            company=self.company, sales_channel=self.channel, confirmed_date=moment
        )
        SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            line_total=Decimal("100.50"),
            actual_cogs_total=Decimal("40"),
        )
        SalesReturnFactory(
            sales_order=order, status="APPROVED", refund_date=moment, refund_amount=Decimal("10")
        )
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            business_entity=self.entity,
            applied=True,
            occurred_at=moment,
            payload={
                "marketplace_fee": "-5",
                "seller_discounts": "-2",
                "tax": "-1",
                "return_cost": "-3",
                "fee_items": {"Biaya Platform": "-5"},
            },
        )
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        for amount in ("0.75", "0.75"):
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=moment,
                category=RecapCategory.OPERATIONAL,
                amount=Decimal(amount),
            )
        summary = self.report("income-statement")
        details = self.report("sales-expenses")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(details.status_code, 200)
        lines = {line["label"]: line["amount"] for line in summary.data["lines"]}
        self.assertEqual(lines["Gross Revenue"], "101")
        self.assertEqual(lines["Net Revenue"], "80")
        self.assertEqual(lines["COGS"], "40")
        self.assertEqual(lines["Operational"], "2")
        self.assertEqual(lines["Net Profit"], "38")
        self.assertEqual(details.data["channels"][0]["net"], lines["Net Revenue"])
        self.assertEqual(details.data["expenses"][0]["total"], lines["Operational"])

    def test_foreign_scope_is_not_found(self):
        foreign = BusinessEntityFactory()
        self.assertEqual(self.report("income-statement", f"entity:{foreign.id}").status_code, 404)

    def test_company_expenses_sum_exact_amounts_and_group_entities(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        for entity in (self.entity, other):
            account = CashAccountFactory(company=self.company, business_entity=entity)
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
                category=RecapCategory.OPERATIONAL,
                amount=Decimal("0.40"),
            )
        statement = self.report("income-statement", "company")
        details = self.report("sales-expenses", "company")
        self.assertEqual(statement.status_code, 200)
        line = next(row for row in statement.data["lines"] if row["label"] == "Operational")
        self.assertEqual(line["amount"], "1")
        self.assertEqual(len(line["brands"][0]["entities"]), 2)
        self.assertEqual(details.data["expenses"][0]["total"], "1")
        self.assertEqual(len(details.data["channels_by_entity"]), 2)
        self.assertEqual(len(details.data["channels_by_brand"][0]["entities"]), 2)

    def test_company_uses_closed_entity_snapshot_and_live_entity(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        transaction = RecapTransactionFactory(
            company=self.company,
            cash_account=account,
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
            category=RecapCategory.OPERATIONAL,
            amount=Decimal("10"),
        )
        statement_response = self.report("income-statement")
        details_response = self.report("sales-expenses")
        self.assertEqual(statement_response.status_code, 200)
        self.assertEqual(details_response.status_code, 200)
        statement = statement_response.data
        details = details_response.data
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={
                "income_statement": {"lines": statement["lines"]},
                "sales_expenses": {
                    "channels": details["channels"],
                    "expenses": details["expenses"],
                },
            },
        )
        transaction.amount = Decimal("90")
        transaction.save(update_fields=["amount"])
        other_account = CashAccountFactory(company=self.company, business_entity=other)
        RecapTransactionFactory(
            company=self.company,
            cash_account=other_account,
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
            category=RecapCategory.OPERATIONAL,
            amount=Decimal("5"),
        )
        summary = self.report("income-statement", "company")
        expense = self.report("sales-expenses", "company")
        self.assertEqual(summary.status_code, 200)
        self.assertEqual(expense.status_code, 200)
        line = next(row for row in summary.data["lines"] if row["label"] == "Operational")
        self.assertEqual(line["amount"], "15")
        self.assertEqual(expense.data["expenses"][0]["total"], "15")

    def test_tax_adjustment_affects_net_once(self):
        moment = datetime(2026, 9, 10, 12, tzinfo=WIB)
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        entry = ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            business_entity=self.entity,
            applied=True,
            occurred_at=moment,
            payload={"kind": "adjustment"},
        )
        RecapTransactionFactory(
            company=self.company,
            cash_account=account,
            occurred_at=moment,
            shopee_income_entry=entry,
            category=RecapCategory.TAX,
            label="tax adjustment",
            amount=Decimal("3"),
        )
        card = self.report("sales-expenses").data["channels"][0]
        self.assertEqual(card["pph22"], "3")
        self.assertEqual(card["net"], "-3")

    def test_adjustment_labels_matching_release_labels_remain_booked(self):
        moment = datetime(2026, 9, 10, 12, tzinfo=WIB)
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        for category, label, amount in (
            (RecapCategory.MARKETPLACE_FEE, "Marketplace Fee", "2"),
            (RecapCategory.TAX, "PPh 22", "3"),
            (RecapCategory.OPERATIONAL, "Return Cost", "4"),
        ):
            entry = ShopeeIncomeEntryFactory(
                company=self.company,
                channel=self.channel,
                business_entity=self.entity,
                source_key=f"adjustment:{category}",
                applied=True,
                occurred_at=moment,
                payload={"kind": "adjustment"},
            )
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=moment,
                shopee_income_entry=entry,
                category=category,
                label=label,
                amount=Decimal(amount),
            )
        report = self.report("sales-expenses").data
        self.assertEqual(report["channels"][0]["marketplace_fee"]["total"], "2")
        self.assertEqual(report["channels"][0]["pph22"], "3")
        self.assertEqual(report["channels"][0]["net"], "-5")
        self.assertEqual(report["expenses"][0]["total"], "4")

    def test_historical_sales_and_unregistered_cost_book_on_release(self):
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-08", is_opening=True
        )
        for cost in (None, Decimal("25")):
            order = SalesOrderFactory(
                company=self.company,
                sales_channel=self.channel,
                confirmed_date=datetime(2026, 8, 10, 12, tzinfo=WIB),
            )
            SalesOrderItemFactory(
                sales_order=order,
                business_entity=self.entity,
                line_total=Decimal("100"),
                actual_cogs_total=Decimal("99"),
            )
            ShopeeIncomeEntryFactory(
                company=self.company,
                channel=self.channel,
                business_entity=self.entity,
                sales_order=order,
                applied=True,
                occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
                historical_cogs=cost,
                payload={
                    "gross": "100",
                    "marketplace_fee": "0",
                    "seller_discounts": "0",
                    "tax": "0",
                    "return_cost": "0",
                },
            )
        lines = {
            line["label"]: line["amount"] for line in self.report("income-statement").data["lines"]
        }
        self.assertEqual(lines["Gross Revenue"], "200")
        self.assertEqual(lines["COGS"], "25")

    def test_refund_and_goods_return_use_separate_dates(self):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            confirmed_date=datetime(2026, 9, 1, 12, tzinfo=WIB),
        )
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            line_total=Decimal("100"),
            actual_cogs_total=Decimal("20"),
        )
        returned = SalesReturnFactory(
            sales_order=order,
            status="RECEIVED",
            refund_date=datetime(2026, 9, 5, 12, tzinfo=WIB),
            return_date=datetime(2026, 10, 5, 12, tzinfo=WIB),
            refund_amount=Decimal("50"),
        )
        SalesReturnItemFactory(
            sales_return=returned, sales_order_item=item, reversed_cogs_total=Decimal("20")
        )
        september = {
            line["label"]: line["amount"] for line in self.report("income-statement").data["lines"]
        }
        october = self.client.get(
            "/finance/reports/income-statement/",
            {"scope": f"entity:{self.entity.id}", "period": "2026-10"},
        )
        october_lines = {line["label"]: line["amount"] for line in october.data["lines"]}
        self.assertEqual(september["Net Revenue"], "50")
        self.assertEqual(september["COGS"], "40")
        self.assertEqual(october_lines["COGS"], "-20")

    def test_imported_and_legacy_fee_details_and_marketing(self):
        self.channel.cash_account = CashAccountFactory(
            company=self.company, business_entity=self.entity
        )
        self.channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-08", is_opening=True
        )
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            marketplace_order_number="FEE-ORDER",
            subtotal=Decimal("100"),
            confirmed_date=datetime(2026, 8, 10, 12, tzinfo=WIB),
            shopee_paid_date=datetime(2026, 8, 10, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=self.entity)
        HistoricalOrderFactory(
            company=self.company, business_entity=self.entity, order_id="FEE-ORDER"
        )
        book = Workbook()
        sheet = book.active
        sheet.title = "Penghasilan"
        sheet.append([None] * 9)
        sheet.append(
            [
                None,
                None,
                None,
                "Biaya Platform",
                "Biaya Gratis Ongkir XTRA",
                "Biaya Layanan",
                "Biaya Lainnya",
                "Biaya Promosi",
                None,
            ]
        )
        sheet.append(
            [
                "No. Pesanan",
                "Tanggal Dana Dilepaskan",
                "Harga Produk",
                "Biaya Administrasi",
                "XTRA",
                "Biaya Layanan",
                "Premi",
                "Biaya Komisi AMS",
                "Total Penghasilan",
            ]
        )
        sheet.append(["FEE-ORDER", "2026-09-10", 100, -1, -2, -3, -4, -5, 85])
        output = BytesIO()
        book.save(output)
        response = self.client.post(
            "/finance/uploads/shopee/penghasilan/",
            {
                "channel": str(self.channel.id),
                "file": SimpleUploadedFile("income.xlsx", output.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            business_entity=self.entity,
            applied=True,
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
            payload={
                "marketplace_fee": "-7",
                "seller_discounts": "0",
                "tax": "0",
                "return_cost": "0",
            },
        )
        report = self.report("sales-expenses").data
        fee = report["channels"][0]["marketplace_fee"]
        self.assertEqual(fee["total"], "17")
        self.assertEqual(
            {item["name"] for item in fee["items"]},
            {
                "Biaya Platform",
                "Biaya Gratis Ongkir XTRA",
                "Biaya Layanan",
                "Biaya Lainnya",
                "Marketplace Fee",
            },
        )
        marketing = next(item for item in report["expenses"] if item["category"] == "Marketing")
        self.assertEqual(marketing["total"], "5")
