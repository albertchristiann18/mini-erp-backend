import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import chain
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from django.core.files.uploadedfile import UploadedFile
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.exceptions import ValidationError

from apps.finance.services.openings_upload_service import (
    MAX_EXPANDED_BYTES,
    MAX_UPLOAD_BYTES,
    ZIP_ENCRYPTION_FLAG,
)
from core.parsers.shopee_order_export import order_time


@dataclass(frozen=True)
class IncomeRow:
    order_number: str
    released_at: datetime
    gross: Decimal
    net: Decimal
    refund: Decimal
    seller_discounts: Decimal
    marketplace_fee: Decimal
    marketing: Decimal
    tax: Decimal
    return_cost: Decimal
    unknown: dict[str, Decimal]
    fee_items: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class AdjustmentRow:
    order_number: str
    occurred_at: datetime
    kind: str
    amount: Decimal


def _amount(value: object) -> Decimal:
    if value is None or value == "":
        return Decimal(0)
    try:
        if isinstance(value, str):
            if not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:\.\d{3})+)(?:,\d{1,2})?", value):
                raise ValueError
            value = value.replace(".", "").replace(",", ".")
        result = Decimal(str(value))
        exponent = result.as_tuple().exponent
        if (
            not result.is_finite()
            or abs(result) >= Decimal("10000000000000000")
            or not isinstance(exponent, int)
            or exponent < -2
        ):
            raise ValueError
        return result
    except (InvalidOperation, ValueError) as error:
        raise ValidationError({"file": "Invalid income amount."}) from error


def _required(value: object) -> str:
    if value is None or not str(value).strip():
        raise ValidationError({"file": "Missing required income value."})
    return str(value).strip()


def _identifier(value: object) -> str:
    result = _required(value)
    if len(result) > 255:
        raise ValidationError({"file": "Invalid income identifier."})
    return result


def _headers(rows: list[tuple], required: set[str]) -> tuple[int, dict[str, int]]:
    for index, row in enumerate(rows):
        if required.issubset(row):
            names = [value for value in row if isinstance(value, str) and value]
            if (
                any(
                    names.count(name) > 1
                    for name in required | {"Harga Produk", "Harga Asli Produk"}
                )
                or sum(name in names for name in ("Harga Produk", "Harga Asli Produk")) > 1
            ):
                break
            return index, {name: i for i, name in enumerate(row) if isinstance(name, str) and name}
    raise ValidationError({"file": "Missing or duplicate income headers."})


def read_income(file: UploadedFile) -> tuple[list[IncomeRow], list[AdjustmentRow]]:
    if file.size is None or file.size > MAX_UPLOAD_BYTES:
        raise ValidationError({"file": "The workbook exceeds 25 MB."})
    try:
        with ZipFile(file) as archive:
            members = archive.infolist()
            if sum(member.file_size for member in members) > MAX_EXPANDED_BYTES:
                raise ValidationError({"file": "The expanded workbook exceeds 200 MB."})
            if any(member.flag_bits & ZIP_ENCRYPTION_FLAG for member in members):
                raise ValidationError({"file": "Encrypted workbooks are not supported."})
        workbook = load_workbook(file, read_only=True, data_only=True, keep_links=False)
        try:
            if "Penghasilan" not in workbook.sheetnames:
                raise ValidationError({"file": "Missing Penghasilan sheet."})
            income: dict[str, IncomeRow] = {}
            adjustments: set[AdjustmentRow] = set()
            scanned = 0

            def bounded_rows(rows: Iterator[tuple]) -> Iterator[tuple]:
                nonlocal scanned
                for row in rows:
                    scanned += 1
                    if scanned > 100000:
                        raise ValidationError({"file": "Unsupported workbook dimensions."})
                    yield row

            for sheet in workbook:
                if sheet.title not in ("Penghasilan", "Adjustment"):
                    continue
                sheet.reset_dimensions()
                rows = bounded_rows(sheet.iter_rows(max_row=100001, max_col=257, values_only=True))
                prefix = [next(rows, ()) for _ in range(40 if sheet.title == "Adjustment" else 5)]
                required = (
                    {
                        "Tanggal Penyesuaian Dibuat",
                        "Tipe Penyesuaian | Deskripsi",
                        "Biaya Penyesuaian",
                        "No. Pesanan Terhubung",
                    }
                    if sheet.title == "Adjustment"
                    else {"No. Pesanan", "Tanggal Dana Dilepaskan", "Total Penghasilan"}
                )
                header_index, headers = _headers(prefix, required)
                header = prefix[header_index]
                if sheet.title != "Adjustment" and not (
                    {"Harga Produk", "Harga Asli Produk"} & headers.keys()
                ):
                    raise ValidationError({"file": "Missing gross income header."})
                group_row = prefix[header_index - 1] if header_index >= 2 else ()
                groups = []
                group = ""
                for value in group_row:
                    if value:
                        group = value
                    groups.append(group)
                for row_number, row in enumerate(
                    chain(prefix[header_index + 1 :], rows), header_index + 2
                ):
                    if row_number > 100000 or any(value is not None for value in row[256:]):
                        raise ValidationError({"file": "Unsupported workbook dimensions."})
                    if not any(value is not None for value in row):
                        continue

                    def get(name: str) -> object:
                        return row[headers[name]] if name in headers else None

                    if sheet.title == "Adjustment":
                        if (
                            get("Tanggal Penyesuaian Dibuat") == "Total Biaya"
                            or row[0] == "Total Biaya"
                        ):
                            break
                        _required(get("Biaya Penyesuaian"))
                        adjustment = AdjustmentRow(
                            _identifier(get("No. Pesanan Terhubung")),
                            order_time(get("Tanggal Penyesuaian Dibuat")),
                            _identifier(get("Tipe Penyesuaian | Deskripsi")),
                            _amount(get("Biaya Penyesuaian")),
                        )
                        adjustments.add(adjustment)
                        continue
                    if "Lihat berdasarkan" in headers:
                        view = _required(get("Lihat berdasarkan"))
                        if view.lower() == "sku":
                            continue
                        if view.lower() != "order":
                            raise ValidationError({"file": "Invalid income row type."})
                    refund = _amount(get("Jumlah Pengembalian Dana ke Pembeli"))
                    totals = {
                        name: Decimal(0)
                        for name in (
                            "seller_discounts",
                            "marketplace_fee",
                            "marketing",
                            "tax",
                            "return_cost",
                        )
                    }
                    unknown = {}
                    fee_items: dict[str, Decimal] = {}
                    gross_name = (
                        "Harga Produk" if "Harga Produk" in headers else "Harga Asli Produk"
                    )
                    start, end = headers[gross_name], headers["Total Penghasilan"]
                    if start > end:
                        start = end + 1
                        top = prefix[header_index - 2] if header_index >= 2 else ()
                        end = next(
                            (i for i, value in enumerate(top) if value == "Buyer Info"), len(header)
                        )
                    else:
                        end += 1
                    for index in range(start, min(end, len(header))):
                        name = header[index]
                        group = groups[index] if index < len(groups) else ""
                        if not name or name in (
                            gross_name,
                            "Total Penghasilan",
                            "Jumlah Pengembalian Dana ke Pembeli",
                        ):
                            continue
                        category: str | None
                        if name in (
                            "Voucher disponsor oleh Penjual",
                            "Voucher co-fund disponsor oleh Penjual",
                            "Cashback Koin disponsori Penjual",
                            "Cashback Koin Co-fund disponsori Penjual",
                        ):
                            category = "seller_discounts"
                        elif name == "PPh 22":
                            category = "tax"
                        elif group == "Biaya Promosi" or name in (
                            "Biaya Komisi AMS",
                            "Biaya Kampanye",
                            "Biaya Isi Saldo Otomatis (dari Penghasilan)",
                        ):
                            category = "marketing"
                        elif group == "Subtotal Ongkos Kirim" or name in (
                            "Ongkir Dibayar Pembeli",
                            "Diskon Ongkir Ditanggung Jasa Kirim",
                            "Gratis Ongkir dari Shopee",
                            "Ongkir yang Diteruskan oleh Shopee ke Jasa Kirim",
                            "Ongkos Kirim Pengembalian Barang",
                            "Kembali ke Biaya Pengiriman Pengirim",
                            "Pengembalian Biaya Kirim",
                        ):
                            category = "return_cost" if refund else None
                        elif group in (
                            "Biaya Platform",
                            "Biaya Gratis Ongkir XTRA",
                            "Biaya Layanan",
                            "Biaya Lainnya",
                        ) or name in (
                            "Biaya Administrasi",
                            "Biaya Proses Pesanan",
                            "Biaya Layanan",
                            "Biaya Transaksi",
                            "Premi",
                            "Biaya Program Hemat Biaya Kirim",
                        ):
                            category = "marketplace_fee"
                        elif group in (
                            "Voucher dan Potongan Harga",
                            "Informasi Referensi",
                        ) or name in (
                            "Total Diskon Produk",
                            "Diskon Produk dari Shopee",
                            "Voucher disponsor oleh Penjual",
                            "Voucher co-fund disponsor oleh Penjual",
                            "Cashback Koin disponsori Penjual",
                            "Cashback Koin Co-fund disponsori Penjual",
                        ):
                            category = None
                        else:
                            category = "unknown"
                        if category:
                            amount = _amount(row[index])
                            if category == "unknown":
                                if amount:
                                    unknown[name] = amount
                            else:
                                totals[category] += amount
                                if category == "marketplace_fee":
                                    fee_group = (
                                        group
                                        if group
                                        in (
                                            "Biaya Platform",
                                            "Biaya Gratis Ongkir XTRA",
                                            "Biaya Layanan",
                                            "Biaya Lainnya",
                                        )
                                        else {
                                            "Biaya Administrasi": "Biaya Platform",
                                            "Biaya Proses Pesanan": "Biaya Platform",
                                            "Biaya Layanan": "Biaya Layanan",
                                            "Biaya Transaksi": "Biaya Layanan",
                                            "Premi": "Biaya Lainnya",
                                            "Biaya Program Hemat Biaya Kirim": "Biaya Lainnya",
                                        }[name]
                                    )
                                    fee_items[fee_group] = (
                                        fee_items.get(fee_group, Decimal(0)) + amount
                                    )
                    _required(get(gross_name))
                    _required(get("Total Penghasilan"))
                    item = IncomeRow(
                        _identifier(get("No. Pesanan")),
                        order_time(get("Tanggal Dana Dilepaskan")),
                        _amount(get(gross_name)),
                        _amount(get("Total Penghasilan")),
                        refund,
                        seller_discounts=totals["seller_discounts"],
                        marketplace_fee=totals["marketplace_fee"],
                        marketing=totals["marketing"],
                        tax=totals["tax"],
                        return_cost=totals["return_cost"],
                        unknown=unknown,
                        fee_items=fee_items,
                    )
                    if item.order_number in income and income[item.order_number] != item:
                        raise ValidationError({"file": "Conflicting duplicate income order."})
                    income[item.order_number] = item
            return list(income.values()), sorted(
                adjustments,
                key=lambda item: (item.order_number, item.occurred_at, item.kind, item.amount),
            )
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError, ValueError) as error:
        raise ValidationError({"file": "Provide a valid .xlsx workbook."}) from error
