import io
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import serializers
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.inventory.models import Warehouse
from apps.inventory.tests.factories import ProductCogsFactory, WarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import PurchaseOrder
from apps.purchasing.tests.factories import (
    ProductSupplierFactory,
    PurchaseOrderDetailFactory,
    PurchaseOrderFactory,
    SupplierFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory
from core.serializers import CompanyPrimaryKeyRelatedField
from core.services.migrate_service import (
    _parse_po_tracker,
    step_attach_files,
    step_enrich_po_tracker,
    step_product_links,
    step_reconciliation,
    step_split_deliveries,
)
from core.services.user_service import create_user as run
from core.test_helpers import local_media_api
from core.utils import round_money_to_int
from core.views import CompanyViewSet

User = get_user_model()


def _make_tracker_wb(rows_by_no: dict) -> MagicMock:
    """Build a mock PO tracker workbook.

    rows_by_no maps tracker "no" integer to a list of raw row tuples.
    All rows are assembled in the order: 7 header rows then the data rows.
    """
    header_rows = [None] * 8  # rows[0..7] are header/ignored
    data_rows: list = []
    for no, rows in rows_by_no.items():
        for row in rows:
            # Ensure col 0 = no
            full_row = list(row)
            full_row[0] = no
            data_rows.append(tuple(full_row))

    all_rows = header_rows + data_rows

    ws = MagicMock()
    ws.iter_rows.side_effect = lambda **_: iter(all_rows)

    wb = MagicMock()
    wb.__getitem__ = MagicMock(return_value=ws)
    return wb


def _make_split_detail_wb(sheet_name: str, detail_rows: list) -> MagicMock:
    """Build a mock PO detail workbook for split-delivery tests."""
    # rows[0..1] are header; data starts at [2]
    header_rows = [None, None]
    all_rows = header_rows + detail_rows

    ws = MagicMock()
    ws.iter_rows.return_value = iter(all_rows)

    # Also need "Master DATA All Item" sheet (not used in split test)
    empty_ws = MagicMock()
    empty_ws.iter_rows.return_value = iter([])

    def _getitem(key: str) -> MagicMock:
        if key == sheet_name:
            return ws
        return empty_ws

    wb = MagicMock()
    wb.__getitem__ = MagicMock(side_effect=_getitem)
    return wb


class CreateUserScriptTest(TestCase):
    def test_create_user_new_user_creates_company_and_profile(self):
        run(username="newuser")
        user = User.objects.get(username="newuser")
        self.assertTrue(user.has_usable_password())
        self.assertTrue(user.is_staff)
        self.assertEqual(user.profile.role, "admin")
        self.assertEqual(user.profile.company.name, "Newuser")

    def test_create_user_explicit_role_sets_is_staff_false(self):
        run(username="csuser", role="cs")
        user = User.objects.get(username="csuser")
        self.assertFalse(user.is_staff)
        self.assertEqual(user.profile.role, "cs")

    def test_create_user_explicit_password_is_used(self):
        run(username="pwuser", password="MySecretPw123")
        user = User.objects.get(username="pwuser")
        self.assertTrue(user.check_password("MySecretPw123"))

    def test_create_user_explicit_company_name(self):
        run(username="anyuser", company="Acme Corp")
        user = User.objects.get(username="anyuser")
        self.assertEqual(user.profile.company.name, "Acme Corp")

    def test_create_user_existing_username_is_idempotent(self):
        user = User.objects.create_user(username="existinguser", password="original_pw")
        UserProfileFactory(user=user, role="admin")
        run(username="existinguser")
        self.assertEqual(User.objects.filter(username="existinguser").count(), 1)
        self.assertEqual(User.objects.get(username="existinguser").profile.role, "admin")
        self.assertTrue(User.objects.get(username="existinguser").check_password("original_pw"))

    def test_create_user_existing_user_company_mismatch_gets_synced(self):
        old_company = CompanyFactory(name="OldCo")
        profile = UserProfileFactory(user__username="mismatcheduser", company=old_company)
        run(username="mismatcheduser", company="NewCo")
        profile.refresh_from_db()
        self.assertEqual(profile.company.name, "NewCo")

    def test_create_user_default_company_name_is_capitalized_username(self):
        run(username="teststaff")
        user = User.objects.get(username="teststaff")
        self.assertEqual(user.profile.company.name, "Teststaff")

    def test_create_user_existing_user_role_change_is_ignored_and_noted(self):
        profile = UserProfileFactory(user__username="rolechangeuser", role="admin")
        run(username="rolechangeuser", role="finance")
        profile.refresh_from_db()
        self.assertEqual(profile.role, "admin")


class MigrateServiceTest(TestCase):
    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------
    def _create_po_with_number(self, po_number: str, **kwargs: object) -> PurchaseOrder:
        """Create a PO with a fixed purchase_order_number, bypassing the DB trigger."""
        from django.db import connection, transaction

        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET LOCAL session_replication_role = 'replica'")
            return PurchaseOrderFactory(purchase_order_number=po_number, **kwargs)

    def _make_link_wb(self, rows: list) -> MagicMock:
        """Return a mock workbook whose 'Master DATA All Item' sheet yields rows[2:]."""
        all_rows = [None, None] + rows  # two header rows
        ws = MagicMock()
        ws.iter_rows.return_value = iter(all_rows)
        wb = MagicMock()
        wb.__getitem__ = MagicMock(return_value=ws)
        return wb

    def test_product_links_updates_supplier_link_for_matching_sku(self) -> None:
        company = CompanyFactory()
        product = ProductFactory(company=company, sku_code="DRS-008")
        ProductSupplierFactory(product=product, company=company, supplier_link=None)

        # col indices: 0-based; col 9 = variant SKU, col 1 = link
        row: list = [None] * 15
        row[9] = "DRS-008-100-BLU"
        row[1] = "https://1688.com/product/1"
        wb = self._make_link_wb([tuple(row)])

        step_product_links(company, wb, io.StringIO())

        from apps.purchasing.models import ProductSupplier

        ps = ProductSupplier.objects.get(product=product)
        self.assertEqual(ps.supplier_link, "https://1688.com/product/1")

    def test_product_links_skips_non_http_links(self) -> None:
        company = CompanyFactory()
        product = ProductFactory(company=company, sku_code="DRS-009")
        ProductSupplierFactory(product=product, company=company, supplier_link=None)

        row: list = [None] * 15
        row[9] = "DRS-009-100-BLU"
        row[1] = "not-a-url"
        wb = self._make_link_wb([tuple(row)])

        step_product_links(company, wb, io.StringIO())

        from apps.purchasing.models import ProductSupplier

        ps = ProductSupplier.objects.get(product=product)
        self.assertIsNone(ps.supplier_link)

    def test_product_links_skips_rows_without_sku_or_link(self) -> None:
        company = CompanyFactory()
        product = ProductFactory(company=company, sku_code="DRS-010")
        ProductSupplierFactory(
            product=product, company=company, supplier_link="https://original.com"
        )

        row: list = [None] * 15  # both sku and link are None
        wb = self._make_link_wb([tuple(row)])

        step_product_links(company, wb, io.StringIO())

        from apps.purchasing.models import ProductSupplier

        ps = ProductSupplier.objects.get(product=product)
        # Not changed because row had no sku/link
        self.assertEqual(ps.supplier_link, "https://original.com")

    # -----------------------------------------------------------------------
    # _parse_po_tracker
    # -----------------------------------------------------------------------
    def _build_tracker_row(self, no: int, overrides: dict | None = None) -> tuple:
        """Build a 35-element tracker row with safe defaults for all relevant columns."""
        from datetime import date

        row: list = [None] * 35
        row[0] = no  # no
        row[1] = date(2025, 1, 10)  # created_date
        row[2] = "INV-001"  # invoice_number
        row[3] = date(2025, 1, 15)  # invoice_date
        row[4] = "RESI-GZ3-001.pdf"  # DO/RESI file
        row[5] = date(2025, 2, 1)  # delivery_date
        row[9] = "ForwarderX"  # forwarder_name
        row[10] = "ShopX"  # shop_services
        row[11] = 0.05  # commission_fee_pct (5%)
        row[12] = "invoice.pdf"  # po_invoice_file
        row[16] = 500_000  # shipping_fee (IDR)
        row[19] = "INVOICE/BRG/81524.pdf"  # do_invoice_file
        row[20] = 0.5  # cbm
        row[23] = 12.0  # weight
        row[30] = 100.0  # delivery_fee_rmb
        if overrides:
            for k, v in overrides.items():
                row[k] = v
        return tuple(row)

    def test_parse_po_tracker_returns_decimal_delivery_fee(self) -> None:
        row = self._build_tracker_row(1)
        wb = _make_tracker_wb({1: [row]})
        result = _parse_po_tracker(wb)
        self.assertIn("PO-2025-001", result)
        fee = result["PO-2025-001"]["delivery_fee_rmb"]
        self.assertIsInstance(fee, Decimal)
        self.assertEqual(fee, Decimal("100.000"))

    def test_parse_po_tracker_maps_tracker_no_to_po_number(self) -> None:
        rows_by_no = {
            1: [self._build_tracker_row(1)],
            8: [self._build_tracker_row(8)],
        }
        wb = _make_tracker_wb(rows_by_no)
        result = _parse_po_tracker(wb)
        self.assertIn("PO-2025-001", result)
        self.assertIn("PO-2026-001", result)

    def test_parse_po_tracker_commission_fee_pct_rounded_integer(self) -> None:
        # 0.05 * 100 = 5
        row = self._build_tracker_row(1, {11: 0.05})
        wb = _make_tracker_wb({1: [row]})
        result = _parse_po_tracker(wb)
        self.assertEqual(result["PO-2025-001"]["commission_fee_pct"], 5)

    # -----------------------------------------------------------------------
    # step_enrich_po_tracker
    # -----------------------------------------------------------------------
    def test_enrich_po_tracker_updates_po_fields(self) -> None:
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        po = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            total_item_amount=10_000_000,
            exchange_rate=Decimal("2200.000"),
        )

        row = self._build_tracker_row(1, {30: 100.0, 16: 500_000, 11: 0.05})
        wb = _make_tracker_wb({1: [row]})

        step_enrich_po_tracker(company, wb, io.StringIO())

        po.refresh_from_db()
        self.assertEqual(po.invoice_number, "INV-001")
        self.assertEqual(po.delivery_fee, Decimal("100.000"))
        self.assertEqual(po.commission_fee_pct, 5)
        self.assertEqual(po.shipping_fee, 500_000)

    def test_enrich_po_tracker_uses_decimal_not_float(self) -> None:
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            total_item_amount=10_000_000,
            exchange_rate=Decimal("2200.000"),
        )

        # delivery_fee_rmb = 100.001 RMB, exchange_rate = 2200
        # delivery_fee_idr_calc must be Decimal-accurate: int(100.001 * 2200) = 220002
        row = self._build_tracker_row(1, {30: 100.001, 11: 0.0, 16: 0})
        wb = _make_tracker_wb({1: [row]})

        step_enrich_po_tracker(company, wb, io.StringIO())

        from apps.purchasing.models import PurchaseOrder

        po = PurchaseOrder.objects.get(purchase_order_number="PO-2025-001", company=company)
        # total_amount = 10_000_000 + 0 + 0 + 220002 = 10_220_002
        self.assertEqual(po.total_amount, 10_220_002)

    def test_enrich_po_tracker_sets_draft_status_for_late_pos(self) -> None:
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        self._create_po_with_number(
            "PO-2026-006",
            company=company,
            warehouse=warehouse,
            status="COMPLETED",
        )
        self._create_po_with_number(
            "PO-2026-007",
            company=company,
            warehouse=warehouse,
            status="COMPLETED",
        )

        wb = _make_tracker_wb({})  # no data rows; DRAFT update still runs

        step_enrich_po_tracker(company, wb, io.StringIO())

        from apps.purchasing.models import PurchaseOrder

        for po_num in ("PO-2026-006", "PO-2026-007"):
            po = PurchaseOrder.objects.get(purchase_order_number=po_num, company=company)
            self.assertEqual(po.status, "DRAFT")

    # -----------------------------------------------------------------------
    # step_split_deliveries
    # -----------------------------------------------------------------------
    def test_split_deliveries_creates_split_po_with_moved_details(self) -> None:
        from datetime import date

        from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        supplier = SupplierFactory(company=company)

        # Parent PO "PO-2025-001"
        parent_po = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            status="COMPLETED",
            exchange_rate=Decimal("2200.000"),
            total_item_amount=5_000_000,
            total_ordered_qty=50,
        )

        # A variant whose SKU will appear in the split sheet
        split_variant = ProductVariantFactory(company=company, sku_variant_code="DRS-001-100-BLU")
        # A detail on the parent PO for this variant
        PurchaseOrderDetailFactory(
            company=company,
            purchase_order=parent_po,
            product_variant=split_variant,
            ordered_qty=20,
            total_price_base=2_000_000,
        )

        # Tracker workbook: 2 rows for tracker_no=1 (second row = split)
        split_tracker_row: list = [None] * 35
        split_tracker_row[0] = 1
        split_tracker_row[4] = "RESI-SPLIT.pdf"
        split_tracker_row[5] = date(2025, 5, 15)
        split_tracker_row[16] = 200_000
        split_tracker_row[30] = 50.0
        tracker_row1 = tuple([1] + [None] * 34)

        tracker_wb = _make_tracker_wb({1: [tracker_row1, tuple(split_tracker_row)]})

        # Detail workbook: sheet "PO Recap 2 April 2025", sku_col=8, date_col=16, split_date=2025-05-15
        detail_row: list = [None] * 20
        detail_row[8] = "DRS-001-100-BLU"
        detail_row[16] = date(2025, 5, 15)
        detail_wb = _make_split_detail_wb("PO Recap 2 April 2025", [tuple(detail_row)])

        step_split_deliveries(company, tracker_wb, detail_wb, io.StringIO())

        # Split PO must have been created
        split_po = PurchaseOrder.objects.get(purchase_order_number="PO-2025-001B", company=company)
        self.assertEqual(split_po.status, "COMPLETED")
        self.assertEqual(split_po.supplier_name, "Ancorelala")

        # The detail must have moved to the split PO
        self.assertTrue(
            PurchaseOrderDetail.objects.filter(
                purchase_order=split_po, product_variant=split_variant
            ).exists()
        )
        # Parent PO detail list must be empty (all moved)
        self.assertFalse(
            PurchaseOrderDetail.objects.filter(
                purchase_order=parent_po, product_variant=split_variant
            ).exists()
        )

    def test_split_deliveries_reports_a_code_held_by_two_entities(self) -> None:
        from datetime import date

        company = CompanyFactory()
        for _ in range(2):
            ProductVariantFactory(
                product=ProductFactory(
                    company=company, business_entity=BusinessEntityFactory(company=company)
                ),
                sku_variant_code="DUP-1",
            )
        self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=WarehouseFactory(company=company),
            supplier=SupplierFactory(company=company),
            status="COMPLETED",
        )
        split_tracker_row: list = [None] * 35
        split_tracker_row[0] = 1
        split_tracker_row[5] = date(2025, 5, 15)
        tracker_wb = _make_tracker_wb({1: [tuple([1] + [None] * 34), tuple(split_tracker_row)]})
        detail_row: list = [None] * 20
        detail_row[8] = "DUP-1"
        detail_row[16] = date(2025, 5, 15)
        detail_wb = _make_split_detail_wb("PO Recap 2 April 2025", [tuple(detail_row)])
        output = io.StringIO()

        step_split_deliveries(company, tracker_wb, detail_wb, output)

        self.assertIn("more than one business entity", output.getvalue())
        self.assertNotIn("not in DB", output.getvalue())

    def test_split_deliveries_updates_fifo_reference_number(self) -> None:
        from datetime import date

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        supplier = SupplierFactory(company=company)

        parent_po = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            status="COMPLETED",
            exchange_rate=Decimal("2200.000"),
        )
        split_variant = ProductVariantFactory(company=company, sku_variant_code="DRS-002-100-RED")
        PurchaseOrderDetailFactory(
            company=company,
            purchase_order=parent_po,
            product_variant=split_variant,
            ordered_qty=10,
            total_price_base=1_000_000,
        )
        # FIFO record pointing at parent PO
        ProductCogsFactory(
            company=company,
            product_variant=split_variant,
            warehouse=warehouse,
            reference_number="PO-2025-001",
        )

        split_tracker_row: list = [None] * 35
        split_tracker_row[0] = 1
        split_tracker_row[4] = "RESI-X.pdf"
        split_tracker_row[5] = date(2025, 5, 15)
        split_tracker_row[16] = 0
        split_tracker_row[30] = 0.0
        tracker_row1 = tuple([1] + [None] * 34)

        tracker_wb = _make_tracker_wb({1: [tracker_row1, tuple(split_tracker_row)]})

        detail_row: list = [None] * 20
        detail_row[8] = "DRS-002-100-RED"
        detail_row[16] = date(2025, 5, 15)
        detail_wb = _make_split_detail_wb("PO Recap 2 April 2025", [tuple(detail_row)])

        step_split_deliveries(company, tracker_wb, detail_wb, io.StringIO())

        from apps.inventory.models import ProductCogs

        cogs = ProductCogs.objects.get(product_variant=split_variant)
        self.assertEqual(cogs.reference_number, "PO-2025-001B")

    def test_split_deliveries_uses_decimal_for_delivery_fee(self) -> None:
        from datetime import date

        from apps.purchasing.models import PurchaseOrder

        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        supplier = SupplierFactory(company=company)

        parent_po = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            supplier=supplier,
            status="COMPLETED",
            exchange_rate=Decimal("2200.000"),
        )
        split_variant = ProductVariantFactory(company=company, sku_variant_code="DRS-003-100-GRN")
        PurchaseOrderDetailFactory(
            company=company,
            purchase_order=parent_po,
            product_variant=split_variant,
            ordered_qty=5,
            total_price_base=500_000,
        )

        # delivery_fee_rmb = 123.456 (float in sheet, must land as Decimal on PO)
        split_tracker_row: list = [None] * 35
        split_tracker_row[0] = 1
        split_tracker_row[4] = "RESI-Y.pdf"
        split_tracker_row[5] = date(2025, 5, 15)
        split_tracker_row[16] = 0
        split_tracker_row[30] = 123.456
        tracker_row1 = tuple([1] + [None] * 34)

        tracker_wb = _make_tracker_wb({1: [tracker_row1, tuple(split_tracker_row)]})

        detail_row: list = [None] * 20
        detail_row[8] = "DRS-003-100-GRN"
        detail_row[16] = date(2025, 5, 15)
        detail_wb = _make_split_detail_wb("PO Recap 2 April 2025", [tuple(detail_row)])

        step_split_deliveries(company, tracker_wb, detail_wb, io.StringIO())

        split_po = PurchaseOrder.objects.get(purchase_order_number="PO-2025-001B", company=company)
        self.assertIsInstance(split_po.delivery_fee, Decimal)
        self.assertEqual(split_po.delivery_fee, Decimal("123.456"))

    # -----------------------------------------------------------------------
    # step_attach_files
    # -----------------------------------------------------------------------
    def test_attach_files_skip_keeps_existing_attachment(self) -> None:
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        order = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            purchase_order_invoice_file="po/invoices/existing.pdf",
        )
        output = io.StringIO()

        step_attach_files(company, _make_tracker_wb({}), None, skip=True, stdout=output)

        order.refresh_from_db()
        self.assertEqual(order.purchase_order_invoice_file.name, "po/invoices/existing.pdf")
        self.assertIn("[SKIP] --skip-files flag set", output.getvalue())

    def test_attach_files_clears_invoice_references_when_files_cannot_be_attached(self) -> None:
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        missing_po = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            purchase_order_invoice_file="po/invoices/old-missing.pdf",
        )
        failed_po = self._create_po_with_number(
            "PO-2025-002",
            company=company,
            warehouse=warehouse,
            purchase_order_invoice_file="po/invoices/old-failed.pdf",
        )
        tracker = _make_tracker_wb(
            {
                1: [self._build_tracker_row(1, {4: None, 12: "missing.pdf", 19: None})],
                2: [self._build_tracker_row(2, {4: None, 12: "invoice.pdf", 19: None})],
            }
        )
        output = io.StringIO()
        source_root = Path(self.enterContext(TemporaryDirectory()))
        invoice_dir = source_root / "opex docs" / "purchase order invoice"
        invoice_dir.mkdir(parents=True)
        (invoice_dir / "invoice.pdf").write_bytes(b"invoice")
        storage = self.enterContext(patch("django.core.files.storage.default_storage"))
        storage.exists.return_value = False
        storage.save.side_effect = OSError("storage unavailable")

        step_attach_files(
            company, tracker, None, skip=False, stdout=output, mirako_data_path=source_root
        )

        storage.save.assert_called_once()
        with self.subTest("missing source invoice"):
            missing_po.refresh_from_db()
            self.assertFalse(missing_po.purchase_order_invoice_file)
            self.assertIn(
                "PO-2025-001.purchase_order_invoice_file: file not found", output.getvalue()
            )
        with self.subTest("failed storage save"):
            failed_po.refresh_from_db()
            self.assertFalse(failed_po.purchase_order_invoice_file)
            self.assertIn(
                "PO-2025-002.purchase_order_invoice_file: storage unavailable", output.getvalue()
            )

    def test_attach_files_retry_restores_parent_and_split_delivery_documents(self) -> None:
        company = CompanyFactory()
        warehouse = WarehouseFactory(company=company)
        parent = self._create_po_with_number(
            "PO-2025-001",
            company=company,
            warehouse=warehouse,
            delivery_order_invoice_file="po/do_invoices/old-parent.pdf",
        )
        split = self._create_po_with_number(
            "PO-2025-001B",
            company=company,
            warehouse=warehouse,
            delivery_order_invoice_file="po/do_invoices/old-split.pdf",
        )
        tracker = _make_tracker_wb(
            {
                1: [
                    self._build_tracker_row(1, {4: "parent.pdf (WZ)", 19: "parent/invoice.pdf"}),
                    self._build_tracker_row(
                        1, {4: "split.pdf (WZ)", 12: None, 19: "split/invoice.pdf"}
                    ),
                ]
            }
        )
        source_root = Path(self.enterContext(TemporaryDirectory()))
        invoice = source_root / "opex docs" / "purchase order invoice" / "invoice.pdf"
        invoice.parent.mkdir(parents=True)
        invoice.write_bytes(b"purchase invoice")
        self.enterContext(
            self.settings(
                STORAGES={"default": {"BACKEND": "django.core.files.storage.InMemoryStorage"}}
            )
        )
        first_output = io.StringIO()

        step_attach_files(
            company, tracker, None, skip=False, stdout=first_output, mirako_data_path=source_root
        )

        parent.refresh_from_db()
        split.refresh_from_db()
        self.assertEqual(parent.purchase_order_invoice_file.name, "po/invoices/invoice.pdf")
        self.assertFalse(parent.delivery_order_file)
        self.assertFalse(parent.delivery_order_invoice_file)
        self.assertFalse(split.delivery_order_file)
        self.assertFalse(split.delivery_order_invoice_file)
        self.assertIn("PO-2025-001B.delivery_order_file: file not found", first_output.getvalue())

        delivery_dir = source_root / "opex docs" / "resi"
        delivery_dir.mkdir()
        (delivery_dir / "parent.pdf").write_bytes(b"parent delivery")
        (delivery_dir / "split.pdf").write_bytes(b"split delivery")
        delivery_invoice_dir = source_root / "opex docs" / "invoice delivery file"
        delivery_invoice_dir.mkdir()
        (delivery_invoice_dir / "parent_invoice.pdf").write_bytes(b"parent delivery invoice")
        (delivery_invoice_dir / "split_invoice.pdf").write_bytes(b"split delivery invoice")
        retry_output = io.StringIO()
        step_attach_files(
            company, tracker, None, skip=False, stdout=retry_output, mirako_data_path=source_root
        )

        parent.refresh_from_db()
        split.refresh_from_db()
        self.assertEqual(parent.purchase_order_invoice_file.name, "po/invoices/invoice.pdf")
        self.assertEqual(parent.delivery_order_file.name, "po/delivery_orders/parent.pdf")
        self.assertEqual(
            parent.delivery_order_invoice_file.name, "po/do_invoices/parent_invoice.pdf"
        )
        self.assertEqual(split.delivery_order_file.name, "po/delivery_orders/split.pdf")
        self.assertEqual(split.delivery_order_invoice_file.name, "po/do_invoices/split_invoice.pdf")
        with split.delivery_order_file.open() as attached:
            self.assertEqual(attached.read(), b"split delivery")
        self.assertIn("Attached: 1 PO invoices, 2 resi, 2 DO invoices", retry_output.getvalue())

    # -----------------------------------------------------------------------
    # step_reconciliation
    # -----------------------------------------------------------------------
    def test_reconciliation_warns_for_negative_fifo(self) -> None:
        ProductCogsFactory(remaining_qty=-1)
        out = io.StringIO()
        step_reconciliation(out)
        self.assertIn("[WARN]", out.getvalue())
        self.assertIn("Negative FIFO qty", out.getvalue())

    def test_reconciliation_all_ok_with_no_negatives(self) -> None:
        out = io.StringIO()
        step_reconciliation(out)
        self.assertIn("All checks passed", out.getvalue())


class RoundMoneyToIntTest(TestCase):
    """Pins the report-side half of the money serialization contract: report
    output rounds full-precision money to whole-rupiah integers at the
    serialization boundary. If this rounding is ever removed or reversed
    (e.g. money starts round-tripping unrounded through a report), these tests
    fail.
    """

    def test_rounds_decimal_fraction_half_up(self) -> None:
        self.assertEqual(round_money_to_int(Decimal("100.50")), 101)
        self.assertEqual(round_money_to_int(Decimal("100.49")), 100)
        self.assertEqual(round_money_to_int(Decimal("100.51")), 101)

    def test_returns_int_type_not_decimal_or_float(self) -> None:
        result = round_money_to_int(Decimal("42.10"))
        self.assertIsInstance(result, int)
        self.assertNotIsInstance(result, Decimal)

    def test_none_rounds_to_zero(self) -> None:
        self.assertEqual(round_money_to_int(None), 0)

    def test_plain_integer_passes_through_unchanged(self) -> None:
        self.assertEqual(round_money_to_int(302), 302)

    def test_totals_rule_rounds_the_exact_total_not_the_sum_of_rounded_lines(self) -> None:
        """Three lines of 100.50 sum to an exact total of 301.50, which rounds to
        302. Rounding each line first (101 + 101 + 101 = 303) is the wrong answer
        this mechanism must never produce.
        """
        lines = [Decimal("100.50"), Decimal("100.50"), Decimal("100.50")]
        exact_total = sum(lines, Decimal("0"))

        rounded_exact_total = round_money_to_int(exact_total)
        sum_of_rounded_lines = sum(round_money_to_int(line) for line in lines)

        self.assertEqual(rounded_exact_total, 302)
        self.assertEqual(sum_of_rounded_lines, 303)
        self.assertNotEqual(rounded_exact_total, sum_of_rounded_lines)


class CompanyPrimaryKeyRelatedFieldTest(TestCase):
    def test_no_request_or_no_profile_offers_no_rows(self) -> None:
        WarehouseFactory()
        without_profile = {"request": SimpleNamespace(user=UserFactory())}

        for context in ({}, without_profile):
            with self.subTest(context=context):
                field = CompanyPrimaryKeyRelatedField(queryset=Warehouse.objects.all())
                field.bind("warehouse", serializers.Serializer(context=context))

                self.assertFalse(field.get_queryset().exists())


class CompanyApiScopeTest(APITestCase):
    def setUp(self) -> None:
        # conftest.py switches staff permission off; this restores the real one.
        self.enterContext(local_media_api(CompanyViewSet))
        self.own = CompanyFactory(name="Own")
        self.other = CompanyFactory(name="Other")
        self.url = f"/company/{self.own.pk}/"

    def _sign_in(self, *, is_staff: bool) -> None:
        profile = UserProfileFactory(company=self.own, user__is_staff=is_staff)
        self.client.force_authenticate(user=profile.user)

    def test_only_the_own_company_is_listed_and_readable(self) -> None:
        self._sign_in(is_staff=False)

        rows = self.client.get("/company/").data["results"]

        self.assertEqual([row["name"] for row in rows], ["Own"])
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_another_company_is_not_found(self) -> None:
        self._sign_in(is_staff=True)
        url = f"/company/{self.other.pk}/"

        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.patch(url, {"name": "X"}).status_code, 404)

    def test_user_without_a_profile_sees_no_company(self) -> None:
        self.client.force_authenticate(user=UserFactory())

        self.assertEqual(self.client.get("/company/").data["results"], [])

    def test_non_staff_cannot_write(self) -> None:
        self._sign_in(is_staff=False)

        self.assertEqual(self.client.patch(self.url, {"name": "X"}).status_code, 403)
        self.assertEqual(self.client.post("/company/", {"name": "X"}).status_code, 403)
        self.assertEqual(self.client.delete(self.url).status_code, 403)

    def test_staff_edits_but_cannot_create_or_delete(self) -> None:
        self._sign_in(is_staff=True)

        self.assertEqual(self.client.patch(self.url, {"name": "Renamed"}).status_code, 200)
        self.assertEqual(self.client.post("/company/", {"name": "X"}).status_code, 405)
        self.assertEqual(self.client.delete(self.url).status_code, 405)
        self.own.refresh_from_db()
        self.assertEqual(self.own.name, "Renamed")
