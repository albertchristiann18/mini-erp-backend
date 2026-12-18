from decimal import Decimal
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError

from core.parsers.shopee_income_export import read_income


def workbook(rows):
    book = Workbook()
    sheet = book.active
    sheet.title = "Penghasilan"
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    book.save(output)
    return SimpleUploadedFile("income.xlsx", output.getvalue())


def test_income_groups_and_duplicate_sku():
    file = workbook(
        [
            [
                "Informasi Pesanan",
                None,
                None,
                None,
                "Rincian Jumlah Pelepasan Dana",
                None,
                None,
                None,
                None,
                "Buyer Info",
            ],
            [
                None,
                None,
                None,
                None,
                "Total Penghasilan",
                "Subtotal Pesanan",
                "Subtotal Ongkos Kirim",
                "Biaya Platform",
                "Biaya Promosi",
            ],
            [
                "Lihat berdasarkan",
                "No. Pesanan",
                "Tanggal Dana Dilepaskan",
                "No. Pengajuan",
                "Total Penghasilan",
                "Harga Produk",
                "Ongkos Kirim Pengembalian Barang",
                "Biaya Administrasi",
                "Biaya Komisi AMS",
            ],
            ["Order", "ABC", "2026-01-01", None, 80, 100, -3, -10, -7],
            ["Sku", "ABC", "2026-01-01", None, 80, 100, -3, -10, -7],
        ]
    )
    rows, adjustments = read_income(file)
    assert len(rows) == 1
    assert rows[0].marketplace_fee == Decimal(-10)
    assert rows[0].fee_items == {"Biaya Platform": Decimal(-10)}
    assert rows[0].marketing == Decimal(-7)
    assert rows[0].return_cost == 0
    assert adjustments == []


def test_flat_fee_columns_preserve_groups():
    file = workbook(
        [
            [
                "No. Pesanan",
                "Tanggal Dana Dilepaskan",
                "Harga Produk",
                "Biaya Administrasi",
                "Biaya Proses Pesanan",
                "Biaya Layanan",
                "Biaya Transaksi",
                "Premi",
                "Biaya Program Hemat Biaya Kirim",
                "Total Penghasilan",
            ],
            ["ABC", "2026-01-01", 100, -1, -2, -3, -4, -5, -6, 79],
        ]
    )
    rows, _ = read_income(file)
    assert rows[0].fee_items == {
        "Biaya Platform": Decimal(-3),
        "Biaya Layanan": Decimal(-7),
        "Biaya Lainnya": Decimal(-11),
    }
    assert rows[0].marketplace_fee == Decimal(-21)


def test_named_tax_and_ams_override_other_fees_group():
    file = workbook(
        [
            [None, None, None, None, None, None],
            [None, None, None, "Biaya Lainnya", None, None],
            [
                "No. Pesanan",
                "Tanggal Dana Dilepaskan",
                "Harga Produk",
                "PPh 22",
                "Biaya Komisi AMS",
                "Total Penghasilan",
            ],
            ["ABC", "2026-01-01", 100, -5, -10, 85],
        ]
    )
    rows, _ = read_income(file)
    assert rows[0].tax == Decimal("-5")
    assert rows[0].marketing == Decimal("-10")
    assert rows[0].marketplace_fee == Decimal("0")


def test_conflicting_duplicate_rejected():
    file = workbook(
        [
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Asli Produk", "Total Penghasilan"],
            ["ABC", "2026-01-01", 100, 90],
            ["ABC", "2026-01-01", 100, 80],
        ]
    )
    with pytest.raises(ValidationError):
        read_income(file)


@pytest.mark.parametrize("amount", ["1.23", "1,234", 1.234])
def test_invalid_amount_rejected(amount):
    file = workbook(
        [
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"],
            ["ABC", "2026-01-01", amount, 1],
        ]
    )
    with pytest.raises(ValidationError):
        read_income(file)


def test_long_order_number_rejected():
    file = workbook(
        [
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"],
            ["A" * 256, "2026-01-01", 1, 1],
        ]
    )
    with pytest.raises(ValidationError):
        read_income(file)


def test_row_limit_applies_across_sheets():
    book = Workbook()
    income = book.active
    income.title = "Penghasilan"
    income.append(["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"])
    income.cell(row=99999, column=1, value="")
    adjustment = book.create_sheet("Adjustment")
    adjustment.append(
        [
            "Tanggal Penyesuaian Dibuat",
            "Tipe Penyesuaian | Deskripsi",
            "Biaya Penyesuaian",
            "No. Pesanan Terhubung",
        ]
    )
    adjustment.append(["2026-01-01", "fee", -1, "ABC"])
    output = BytesIO()
    book.save(output)
    with pytest.raises(ValidationError):
        read_income(SimpleUploadedFile("income.xlsx", output.getvalue()))
