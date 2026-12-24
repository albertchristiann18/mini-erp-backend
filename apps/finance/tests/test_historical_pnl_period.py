from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from openpyxl import Workbook

from apps.finance.models import PeriodClose, RecapTransaction
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import StockMovement
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.sales.models import SalesOrder


def write_workbook(path, net=100):
    book = Workbook()
    performance = book.active
    performance.title = "P&L Performance"
    for name in (
        "Sales & Expenses",
        "Income Statement",
        "Financial Position ",
        "Recap transaction",
        "COGS Endorse",
        "COGS Sales",
    ):
        book.create_sheet(name)
    for col, value in enumerate(
        ("Month", "Sales", "COGS", "Expense & Interest", "P/L", "P/L %", "Growth vs LM"), 2
    ):
        performance.cell(5, col, value)
    for col, value in enumerate(
        (
            "Month",
            "COGS Sales %",
            "COGS Endorse %",
            "Marketing %",
            "Salary %",
            "Ops %",
            "Tax %",
            "Loan %",
            "Others %",
            "P/L %",
        ),
        10,
    ):
        performance.cell(5, col, value)
    performance.cell(6, 2, datetime(2025, 5, 1))
    for col, value in enumerate((net, 40, 20, 40), 3):
        performance.cell(6, col, value)
    performance.cell(6, 10, datetime(2025, 5, 1))
    for col in range(11, 19):
        performance.cell(6, col, 0.1)
    sales = book["Sales & Expenses"]
    for cell, value in {
        "B5": "Shopee",
        "C5": net,
        "K6": "COGS Sales",
        "L6": 30,
        "K7": "COGS Endorsement",
        "L7": 10,
    }.items():
        sales[cell] = value
    statement = book["Income Statement"]
    for number, label, amount in (
        (5, "Sales", net),
        (6, "Cost of Goods Sold (COGS)", 40),
        (7, "Gross Profit", 60),
        (18, "EBIT (Earnings before Interest & Tax)", 45),
        (19, "Loan Interest Expense", 5),
        (20, "Net Income", 40),
    ):
        statement.cell(number, 2, label)
        statement.cell(number, 4, amount)
    for number, label in (
        (10, "Operational Expenses"),
        (11, "Marketing Expenses"),
        (12, "Salary Expenses"),
        (13, "Other Expenses"),
    ):
        statement.cell(number, 2, label)
        statement.cell(number, 3, 5)
    position = book["Financial Position "]
    for cell, value in {
        "B5": "01 May - 31 May 2025",
        "B7": "ASSETS",
        "E7": "LIABILITIES & EQUITY",
        "B9": "Cash",
        "D9": 100,
        "B20": "TOTAL ASSETS",
        "D20": 100,
        "E22": "TOTAL LIABILITIES & EQUITY",
        "G22": 101,
    }.items():
        position[cell] = value
    recap = book["Recap transaction"]
    recap.append(["month", "date", "detail", "final group", "group 1", "value", "remarks"])
    recap.append(["202505", datetime(2025, 5, 3), "Ads", "Out", "Out (Marketing)", 5, "Done"])
    endorse = book["COGS Endorse"]
    endorse.append(["Month", "To", "Item", "COGS"])
    endorse.append([datetime(2025, 5, 1), "Creator", "Dress", 10])
    cogs = book["COGS Sales"]
    cogs.append(["SKU", "Order ID", "COGS", "Qty", "Marketplace", "COGS x Qty"])
    cogs.append(["SKU-1", "ORDER-1", 15, 2, "Shopee", 30])
    book.save(path)
    book.close()


class HistoricalPeriodTest(TestCase):
    def test_command_persists_seven_screens_and_retry_is_idempotent(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "period.xlsx"
            write_workbook(path)
            options = {
                "company": str(entity.company_id),
                "entity": str(entity.pk),
                "period": "2025-05",
                "file": str(path),
            }
            call_command("import_historical_pnl_period", **options)
            call_command("import_historical_pnl_period", **options)
            close = PeriodClose.objects.get(business_entity=entity, period="2025-05")
            snapshot = close.snapshot
            self.assertTrue(snapshot["retroloaded"])
            self.assertEqual(snapshot["pnl_performance"]["net"], "100")
            self.assertEqual(snapshot["pnl_performance"]["cogs_sales"], "30")
            self.assertEqual(snapshot["income_statement"]["lines"][0]["amount"], None)
            self.assertEqual(snapshot["sales_expenses"]["channels"][0]["net"], "100")
            self.assertEqual(
                snapshot["financial_position"]["liabilities_equity"][0]["amount"], "101"
            )
            self.assertEqual(snapshot["recap"]["rows"][0]["category"], "MARKETING")
            self.assertEqual(snapshot["cogs_sales"]["rows"][0]["cogs"], "30")
            self.assertEqual(snapshot["cogs_endorse"]["rows"][0]["cogs"], "10")
            self.assertEqual(PeriodClose.objects.filter(business_entity=entity).count(), 1)
            self.assertFalse(RecapTransaction.objects.exists())
            self.assertFalse(StockMovement.objects.exists())
            self.assertFalse(SalesOrder.objects.exists())
            write_workbook(path, net=101)
            with self.assertRaises(CommandError):
                call_command("import_historical_pnl_period", **options)

    def test_wrong_month_is_rejected(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "period.xlsx"
            write_workbook(path)
            options = {
                "company": str(entity.company_id),
                "entity": str(entity.pk),
                "period": "2025-06",
                "file": str(path),
            }
            with self.assertRaises(CommandError):
                call_command("import_historical_pnl_period", **options)
            self.assertFalse(PeriodClose.objects.filter(business_entity=entity).exists())

    def test_library_error_does_not_expose_workbook_contents(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "period.xlsx"
            write_workbook(path)
            with patch(
                "apps.finance.services.historical_period_service.load_workbook",
                side_effect=ValueError("private cell"),
            ):
                with self.assertRaises(CommandError) as error:
                    call_command(
                        "import_historical_pnl_period",
                        company=str(entity.company_id),
                        entity=str(entity.pk),
                        period="2025-05",
                        file=str(path),
                    )
            self.assertNotIn("private cell", str(error.exception))

    def test_ledger_entries_are_not_repeated_across_headers(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "period.xlsx"
            write_workbook(path)
            from openpyxl import load_workbook

            book = load_workbook(path)
            sheet = book["Financial Position "]
            for cell, value in {
                "B26": "Cash",
                "B29": "Date",
                "C29": "Desc",
                "D29": "Amt",
                "C30": "First",
                "D30": 10,
                "B33": "Inventory",
                "B36": "Date",
                "C36": "Desc",
                "D36": "Amt",
                "C37": "Second",
                "D37": 20,
            }.items():
                sheet[cell] = value
            book.save(path)
            book.close()
            call_command(
                "import_historical_pnl_period",
                company=str(entity.company_id),
                entity=str(entity.pk),
                period="2025-05",
                file=str(path),
            )
            blocks = PeriodClose.objects.get(business_entity=entity).snapshot["financial_position"][
                "ledger_blocks"
            ]
            self.assertEqual([len(block["in"]) for block in blocks], [1, 1])

    def test_historical_snapshot_merges_with_opening(self):
        entity = BusinessEntityFactory()
        opening = PeriodCloseFactory(
            company=entity.company,
            business_entity=entity,
            period="2025-05",
            is_opening=True,
            snapshot={"cash": "123"},
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "period.xlsx"
            write_workbook(path)
            options = {
                "company": str(entity.company_id),
                "entity": str(entity.pk),
                "period": "2025-05",
                "file": str(path),
            }
            call_command("import_historical_pnl_period", **options)
            opening.refresh_from_db()
            self.assertEqual(opening.snapshot["cash"], "123")
            self.assertTrue(opening.snapshot["retroloaded"])
            self.assertTrue(opening.is_opening)

    def test_real_close_is_not_overwritten(self):
        entity = BusinessEntityFactory()
        PeriodCloseFactory(
            company=entity.company,
            business_entity=entity,
            period="2025-05",
            is_opening=False,
            snapshot={"existing": "data"},
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "period.xlsx"
            write_workbook(path)
            with self.assertRaises(CommandError):
                call_command(
                    "import_historical_pnl_period",
                    company=str(entity.company_id),
                    entity=str(entity.pk),
                    period="2025-05",
                    file=str(path),
                )
        self.assertEqual(
            PeriodClose.objects.get(business_entity=entity).snapshot, {"existing": "data"}
        )
