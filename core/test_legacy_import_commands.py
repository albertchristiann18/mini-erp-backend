from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from openpyxl import Workbook

from apps.catalog.models import Product, ProductVariant
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.inventory.models import ProductCogs, ProductVariantWarehouse, Warehouse
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail
from apps.purchasing.tests.factories import SupplierFactory
from apps.sales.models import SalesOrder, SalesOrderItem
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, WarehouseFactory

pytestmark = pytest.mark.django_db

LEGACY_IMPORTS = ("import_master_data", "import_purchase_orders", "import_sales")


def _extra_options(command: str) -> dict[str, str]:
    return {"channel": "unused"} if command == "import_sales" else {}


def _write_workbook(path: Path, sheets: dict[str, list[list[str | int]]]) -> None:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    workbook.save(path)


def _write_master_data(path: Path, *, cogs: str = "50000") -> None:
    workbook = Workbook()
    master = workbook.active
    master.title = "Master SKU"
    master["A1"] = "Header"
    master["E2"] = "Import Supplier"
    master["F2"] = "SEG"
    master["H2"] = "SEG-001"
    master["J2"] = "Test Shirt"
    variants = workbook.create_sheet("Master SKU Variant")
    variants["A1"] = "Header"
    variants["C2"] = "blk"
    variants["F2"] = "SEG-001"
    variants["G2"] = "SEG-001-12-BLK"
    variants["H2"] = "Test Shirt"
    variants["I2"] = "Import Supplier"
    variants["J2"] = "Black"
    variants["M2"] = 12
    variants["N2"] = cogs
    variants["T2"] = 100000
    variants["AB2"] = 0
    workbook.save(path)


@pytest.mark.parametrize("command", LEGACY_IMPORTS)
def test_legacy_import_reports_unknown_company(command: str, tmp_path: Path) -> None:
    with pytest.raises(CommandError, match="Company 'Missing Company' not found"):
        call_command(
            command,
            file=str(tmp_path / "unused.xlsx"),
            company="Missing Company",
            **_extra_options(command),
        )


@pytest.mark.parametrize("command", LEGACY_IMPORTS)
def test_legacy_import_reports_unreadable_workbook(command: str, tmp_path: Path) -> None:
    company = CompanyFactory()
    path = tmp_path / "invalid.xlsx"
    path.write_text("not a workbook")

    with pytest.raises(CommandError, match="Cannot open workbook"):
        call_command(
            command,
            file=str(path),
            company=company.name,
            stdout=StringIO(),
            **_extra_options(command),
        )


def test_master_import_requires_both_sheets(tmp_path: Path) -> None:
    company = CompanyFactory()
    path = tmp_path / "master.xlsx"
    _write_workbook(path, {"Master SKU": [["Header"]]})

    with pytest.raises(CommandError, match="Sheet not found in workbook:.*Master SKU Variant"):
        call_command("import_master_data", file=str(path), company=company.name, stdout=StringIO())

    assert not Warehouse.objects.filter(company=company).exists()


def test_master_import_accepts_corrected_workbook_after_parse_failure(tmp_path: Path) -> None:
    company = CompanyFactory()
    path = tmp_path / "master.xlsx"
    _write_master_data(path, cogs="invalid cost")

    with pytest.raises(CommandError, match="Parse error: Cannot parse 'cogs'"):
        call_command("import_master_data", file=str(path), company=company.name, stdout=StringIO())

    assert not Product.objects.filter(company=company).exists()
    assert not Warehouse.objects.filter(company=company).exists()

    _write_master_data(path)
    output = StringIO()
    call_command("import_master_data", file=str(path), company=company.name, stdout=output)

    variant = ProductVariant.objects.get(company=company, sku_variant_code="SEG-001-12-BLK")
    assert variant.product.sku_code == "SEG-001"
    assert ProductVariantWarehouse.objects.filter(
        product_variant=variant, warehouse__name="Master Warehouse"
    ).exists()
    assert "Import complete:" in output.getvalue()


@pytest.mark.parametrize(
    ("command", "title", "error", "model"),
    [
        (
            "import_purchase_orders",
            "PO Recap 2 April 2025",
            "No sheets could be parsed",
            PurchaseOrder,
        ),
        ("import_sales", "Sales May 2025", "No orders could be parsed", SalesOrder),
    ],
)
def test_import_stops_when_all_sheets_are_unusable(
    command: str,
    title: str,
    error: str,
    model: type[PurchaseOrder] | type[SalesOrder],
    tmp_path: Path,
) -> None:
    company = CompanyFactory()
    WarehouseFactory(company=company)
    SupplierFactory(company=company)
    path = tmp_path / "malformed.xlsx"
    _write_workbook(path, {title: [["Unexpected header"]]})
    output = StringIO()

    with pytest.raises(CommandError, match=error):
        call_command(
            command,
            file=str(path),
            company=company.name,
            stdout=output,
            **_extra_options(command),
        )

    assert f"[SKIP] Could not parse sheet: {title!r}" in output.getvalue()
    assert not model.objects.filter(company=company).exists()


@pytest.mark.parametrize("has_other_entity", [False, True])
def test_sales_import_refuses_another_entitys_sku_and_deletes_nothing(
    has_other_entity: bool, tmp_path: Path
) -> None:
    # The command finds the company by name; sub-factories make more with the default one.
    company = CompanyFactory(name="Sales Refusal Co")
    WarehouseFactory(company=company)
    channel = MarketplaceConnectionFactory(company=company)
    entity = BusinessEntityFactory(company=company) if has_other_entity else None
    ProductVariantFactory(
        product=ProductFactory(company=company, business_entity=entity),
        sku_variant_code="SEG-001-12-BLK",
    )
    item = SalesOrderItemFactory(sales_order=SalesOrderFactory(company=company), company=company)
    path = tmp_path / "sales.xlsx"
    _write_workbook(
        path,
        {
            "Sales May 2025": [
                [
                    "Nomor Paket",
                    "Status Pesanan",
                    "Tanggal Pesanan Dibuat",
                    "SKU Master",
                    "Jumlah",
                    "Harga Dibayar",
                    "Subtotal Pesanan",
                    "Nama Pembeli",
                ],
                ["P-1", "Completed", "2025-05-01", "SEG-001-12-BLK", 2, 100, 200, "Test"],
            ]
        },
    )

    with pytest.raises(CommandError, match="SEG-001-12-BLK.*Assign"):
        call_command(
            "import_sales",
            file=str(path),
            company=company.name,
            channel=str(channel.id),
            stdout=StringIO(),
        )

    assert SalesOrderItem.objects.filter(pk=item.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_migration_resumes_after_master_import_when_po_workbook_is_repaired(tmp_path: Path) -> None:
    company = CompanyFactory()
    channel = MarketplaceConnectionFactory(company=company)
    master = tmp_path / "master.xlsx"
    po_detail = tmp_path / "po.xlsx"
    po_tracker = tmp_path / "tracker.xlsx"
    sales = tmp_path / "sales.xlsx"
    _write_master_data(master)
    po_detail.write_text("not a workbook")
    _write_workbook(po_tracker, {"Master Tracker Purchase Order": [["Header"]]})
    _write_workbook(
        sales,
        {
            "Sales May 2025": [
                [
                    "Nomor Paket",
                    "Status Pesanan",
                    "Tanggal Pesanan Dibuat",
                    "SKU Master",
                    "Jumlah",
                    "Harga Dibayar",
                    "Subtotal Pesanan",
                    "Nama Pembeli",
                ],
                [
                    "PACKAGE-001",
                    "Completed",
                    "2025-05-01",
                    "SEG-001-12-BLK",
                    2,
                    100000,
                    200000,
                    "Test",
                ],
            ],
            "Sales June 2025": [["Unexpected header"], ["Invalid row"]],
        },
    )
    arguments = [
        "--finops-file",
        str(master),
        "--po-detail-file",
        str(po_detail),
        "--po-tracker-file",
        str(po_tracker),
        "--sales-file",
        str(sales),
        "--company",
        company.name,
        "--skip-reset",
        "--skip-seed",
        "--skip-files",
        "--channel",
        str(channel.id),
    ]
    first_output = StringIO()

    with pytest.raises(CommandError, match="Cannot open PO workbooks"):
        call_command("migrate_all_mirako", *arguments, stdout=first_output)

    product = Product.objects.get(company=company, sku_code="SEG-001")
    assert product.weight == 200
    assert not PurchaseOrder.objects.filter(company=company).exists()
    assert not SalesOrder.objects.filter(company=company).exists()
    assert "Migration complete." not in first_output.getvalue()

    # The sales step refuses a company SKU outside the channel's entity, so assign it first.
    Product.objects.filter(company=company).update(business_entity=channel.business_entity)
    _write_workbook(
        po_detail,
        {
            "Master DATA All Item": [["Header"]],
            "PO Recap 2 April 2025": [
                ["RMB", 2000],
                ["SKU", "Order", "Price"],
                ["SEG-001-12-BLK", 5, 25],
            ],
            "PO Recap 2 Juni 2025": [["Unexpected header"]],
        },
    )
    retry_output = StringIO()
    call_command("migrate_all_mirako", *arguments, "--skip-master", stdout=retry_output)

    assert Product.objects.get(company=company, sku_code="SEG-001").pk == product.pk
    purchase = PurchaseOrder.objects.get(company=company, purchase_order_number="PO-2025-001")
    detail = PurchaseOrderDetail.objects.get(purchase_order=purchase)
    assert detail.ordered_qty == 5
    sale = SalesOrder.objects.get(company=company, order_number="PACKAGE-001")
    assert sale.sales_channel == channel
    item = SalesOrderItem.objects.get(sales_order=sale)
    assert item.product_variant_id == detail.product_variant_id
    assert item.quantity == 2
    layer = ProductCogs.objects.get(
        company=company, reference_number=purchase.purchase_order_number
    )
    assert layer.remaining_qty == 3
    output = retry_output.getvalue()
    assert "Step 3: Master data" not in output
    assert "[SKIP] Could not parse sheet: 'PO Recap 2 Juni 2025'" in output
    assert "[SKIP] Could not parse sheet: 'Sales June 2025'" in output
    assert "All checks passed" in output
    assert "Migration complete." in output


@pytest.mark.parametrize("channel", [[], ["--channel", "not-a-channel"]])
def test_migration_checks_the_sales_channel_before_the_reset(
    channel: list[str], tmp_path: Path
) -> None:
    company = CompanyFactory()
    existing = SalesOrderFactory(company=company)
    path = tmp_path / "input.xlsx"
    path.write_text("unused")
    arguments = ["--company", company.name, *channel]
    for name in ("--finops-file", "--po-detail-file", "--po-tracker-file", "--sales-file"):
        arguments += [name, str(path)]
    output = StringIO()

    with pytest.raises(CommandError, match="sales channel|--channel"):
        call_command("migrate_all_mirako", *arguments, stdout=output)

    assert output.getvalue() == ""
    assert SalesOrder.objects.filter(pk=existing.pk).exists()


def test_migration_reports_missing_input_before_running_steps(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing.xlsx")
    output = StringIO()

    with pytest.raises(CommandError, match="--finops-file: file not found"):
        call_command(
            "migrate_all_mirako",
            finops_file=missing,
            po_detail_file=missing,
            po_tracker_file=missing,
            sales_file=missing,
            stdout=output,
        )

    assert output.getvalue() == ""


def test_master_data_import_prints_ambiguous_sku_codes(tmp_path: Path) -> None:
    company = CompanyFactory(name="Ambiguous Codes Co")
    for _ in range(2):
        product = ProductFactory(
            company=company,
            business_entity=BusinessEntityFactory(company=company),
            sku_code="SEG-001",
        )
        ProductVariantFactory(product=product, sku_variant_code="SEG-001-12-BLK")
    path = tmp_path / "master.xlsx"
    _write_master_data(path)
    output = StringIO()

    call_command("import_master_data", file=str(path), company=company.name, stdout=output)

    assert "product SKU codes in more than one business entity: SEG-001" in output.getvalue()
    assert "variant SKU codes in more than one business entity: SEG-001-12-BLK" in output.getvalue()
