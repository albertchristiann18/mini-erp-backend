from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from openpyxl import Workbook, load_workbook

from apps.finance.models import (
    HistoricalCogsCost,
    HistoricalCogsCoverage,
    HistoricalCogsOrder,
    RecapTransaction,
)
from apps.finance.services.historical_cogs_service import (
    import_historical_cogs,
    lookup_shopee_historical_cogs,
    read_flat_costs,
)
from apps.inventory.models import StockMovement
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.sales.models import SalesOrderCogsDetail


def write_book(path, title, rows):
    book = Workbook()
    sheet = book.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    book.save(path)
    book.close()


class HistoricalCogsTest(TestCase):
    def test_workbook_readers_use_the_same_validated_bytes(self):
        with TemporaryDirectory() as directory:
            costs = Path(directory) / "costs.xlsx"
            write_book(
                costs,
                "Master SKU Variant",
                [
                    [None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"],
                    [None] * 6 + ["SKU-1"] + [None] * 6 + [10],
                ],
            )

            def replace_path(source, **kwargs):
                costs.write_bytes(b"changed after validation")
                return load_workbook(source, **kwargs)

            with patch(
                "apps.finance.services.historical_cogs_service.load_workbook",
                side_effect=replace_path,
            ):
                self.assertEqual(read_flat_costs(str(costs)), {"SKU-1": Decimal("10")})

    def test_workbook_size_and_row_limits_reject_before_import(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            costs = Path(directory) / "costs.xlsx"
            write_book(
                costs,
                "Master SKU Variant",
                [
                    [None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"],
                    [None] * 6 + ["SKU-1"] + [None] * 6 + [10],
                    [None] * 6 + ["SKU-2"] + [None] * 6 + [10],
                ],
            )
            with patch("apps.finance.services.historical_cogs_service.MAX_UPLOAD_BYTES", 1):
                with self.assertRaises(ValueError):
                    read_flat_costs(str(costs))
            with patch("apps.finance.services.historical_cogs_service.MAX_EXPANDED_BYTES", 1):
                with self.assertRaises(ValueError):
                    read_flat_costs(str(costs))
            with patch("apps.finance.services.historical_cogs_service.MAX_WORKBOOK_ROWS", 1):
                with self.assertRaises(ValueError):
                    read_flat_costs(str(costs))
        self.assertFalse(HistoricalCogsCost.objects.filter(business_entity=entity).exists())

    def test_rejected_rows_and_conflicting_costs_leave_import_unchanged(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            register = Path(directory) / "register.xlsx"
            costs = Path(directory) / "costs.xlsx"

            def write_register(row):
                write_book(
                    register, "COGS Sales", [["SKU", "Order ID", "COGS", "Qty", "Marketplace"], row]
                )

            def write_cost(amount):
                write_book(
                    costs,
                    "Master SKU Variant",
                    [
                        [None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"],
                        [None] * 6 + ["SKU-1"] + [None] * 6 + [amount],
                    ],
                )

            write_register(["SKU-1", "ORDER-1", None, None, "Shopee"])
            write_cost("10.00")
            import_historical_cogs(entity.company, entity, str(register), str(costs), None, None)
            write_register(["SKU-1", "ORDER-2", None, None, "Shopee"])
            write_cost("11.00")
            with self.assertRaises(ValueError):
                import_historical_cogs(
                    entity.company, entity, str(register), str(costs), None, None
                )
            self.assertEqual(HistoricalCogsOrder.objects.count(), 1)
            write_cost("10.001")
            with self.assertRaises(ValueError):
                import_historical_cogs(
                    entity.company, entity, str(register), str(costs), None, None
                )
            write_cost("10.00")
            write_register(["SKU-1", None, None, None, "Shopee"])
            with self.assertRaises(ValueError):
                import_historical_cogs(
                    entity.company, entity, str(register), str(costs), None, None
                )
            write_register(["SKU-1", "#REF!", None, None, "Shopee"])
            with self.assertRaisesRegex(ValueError, "COGS Sales row 2"):
                import_historical_cogs(
                    entity.company, entity, str(register), str(costs), None, None
                )
            with self.assertRaisesRegex(CommandError, "COGS Sales row 2"):
                call_command(
                    "import_historical_cogs",
                    company=str(entity.company_id),
                    entity=str(entity.pk),
                    register=str(register),
                    costs=str(costs),
                )
            write_book(register, "COGS Sales", [["wrong header"]])
            with self.assertRaisesRegex(ValueError, "COGS Sales sheet header"):
                import_historical_cogs(
                    entity.company, entity, str(register), str(costs), None, None
                )
            register.write_bytes(b"invalid workbook")
            with self.assertRaises(ValueError):
                import_historical_cogs(
                    entity.company, entity, str(register), str(costs), None, None
                )

    def test_uncached_membership_formulas_do_not_record_coverage(self):
        entity = BusinessEntityFactory()
        with TemporaryDirectory() as directory:
            register = Path(directory) / "register.xlsx"
            costs = Path(directory) / "costs.xlsx"
            write_book(
                register,
                "COGS Sales",
                [
                    ["SKU", "Order ID", "COGS", "Qty", "Marketplace"],
                    ['="SKU"', '="ORDER"', None, None, '="Shopee"'],
                ],
            )
            write_book(
                costs,
                "Master SKU Variant",
                [[None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"]],
            )
            with self.assertRaisesRegex(ValueError, "COGS Sales row 2"):
                import_historical_cogs(
                    entity.company,
                    entity,
                    str(register),
                    str(costs),
                    datetime(2025, 1, 1, tzinfo=timezone.utc),
                    datetime(2025, 2, 1, tzinfo=timezone.utc),
                )
        self.assertFalse(HistoricalCogsCoverage.objects.exists())

    def test_import_and_lookup(self):
        entity = BusinessEntityFactory()
        posting_counts = (
            RecapTransaction.objects.count(),
            StockMovement.objects.count(),
            SalesOrderCogsDetail.objects.count(),
        )
        with TemporaryDirectory() as directory:
            register = Path(directory) / "register.xlsx"
            costs = Path(directory) / "costs.xlsx"
            write_book(
                register,
                "COGS Sales",
                [
                    ["SKU", "Order ID", "COGS", "Qty", "Marketplace"],
                    ["SKU-1", "ORDER-1", 10, 1, "Shopee"],
                    ["SKU-1", "ORDER-1", 10, 1, "shopee"],
                    [None, None, None, None, "TikTok"],
                    [None, None, "formula filler", "formula filler", None],
                    ["SKU-1", 12345678901234, None, None, "Shopee"],
                ],
            )
            write_book(
                costs,
                "Master SKU Variant",
                [
                    [None] * 6 + ["SKU VARIANT CODE"] + [None] * 6 + ["COGS"],
                    [None] * 6 + ["SKU-1"] + [None] * 6 + [10],
                    [None] * 6 + ["ZERO"] + [None] * 6 + [0],
                    [None] * 6 + ["#SKU"] + [None] * 6 + [5],
                ],
            )
            for _ in range(2):
                call_command(
                    "import_historical_cogs",
                    company=str(entity.company_id),
                    entity=str(entity.pk),
                    register=str(register),
                    costs=str(costs),
                    verified_start="2025-01-01T00:00:00+00:00",
                    verified_end="2025-02-01T00:00:00+00:00",
                )
            call_command(
                "import_historical_cogs",
                company=str(entity.company_id),
                entity=str(entity.pk),
                register=str(register),
                costs=str(costs),
                verified_start="2025-03-01T00:00:00+00:00",
                verified_end="2025-04-01T00:00:00+00:00",
            )
        self.assertEqual(HistoricalCogsOrder.objects.count(), 2)
        self.assertEqual(HistoricalCogsCost.objects.count(), 3)
        self.assertEqual(HistoricalCogsCoverage.objects.count(), 2)
        result = lookup_shopee_historical_cogs(
            entity.company, entity, "  ORDER-1  ", None, ["SKU-1", "ZERO", "#SKU", "missing"]
        )
        self.assertEqual(result.status, "found")
        with self.assertRaises(ValueError):
            lookup_shopee_historical_cogs(entity.company, entity, "  ", None, [])
        self.assertEqual(
            lookup_shopee_historical_cogs(
                entity.company, entity, "12345678901234", None, []
            ).status,
            "found",
        )
        self.assertEqual(
            result.costs,
            {"SKU-1": Decimal("10.00"), "ZERO": Decimal("0.00"), "#SKU": Decimal("5.00")},
        )
        self.assertEqual(result.missing_skus, {"missing"})
        result = lookup_shopee_historical_cogs(
            entity.company, entity, "OTHER", datetime(2025, 1, 1, tzinfo=timezone.utc), []
        )
        self.assertEqual(result.status, "absent")
        result = lookup_shopee_historical_cogs(
            entity.company, entity, "OTHER", datetime(2025, 2, 1, tzinfo=timezone.utc), []
        )
        self.assertEqual(result.status, "unverified")
        self.assertEqual(
            lookup_shopee_historical_cogs(
                entity.company, entity, "OTHER", datetime(2025, 2, 15, tzinfo=timezone.utc), []
            ).status,
            "unverified",
        )
        self.assertEqual(
            posting_counts,
            (
                RecapTransaction.objects.count(),
                StockMovement.objects.count(),
                SalesOrderCogsDetail.objects.count(),
            ),
        )
        result = lookup_shopee_historical_cogs(
            entity.company, entity, "OTHER", datetime(2025, 1, 1), []
        )
        self.assertEqual(result.status, "unverified")
        sibling = BusinessEntityFactory(company=entity.company)
        other = BusinessEntityFactory()
        self.assertEqual(
            lookup_shopee_historical_cogs(
                entity.company, sibling, "ORDER-1", None, ["SKU-1"]
            ).status,
            "unverified",
        )
        self.assertEqual(
            lookup_shopee_historical_cogs(
                other.company, other, "ORDER-1", None, ["SKU-1"]
            ).missing_skus,
            {"SKU-1"},
        )
        with self.assertRaises(ValueError):
            lookup_shopee_historical_cogs(other.company, entity, "ORDER-1", None, [])
