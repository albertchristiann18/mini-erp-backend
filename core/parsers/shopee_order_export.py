import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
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
from apps.finance.services.period_service import COMPANY_TZ


def read_orders(file: UploadedFile) -> list[dict]:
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
            sheet = workbook.active
            if sheet is None or (sheet.max_row or 0) > 100000 or (sheet.max_column or 0) > 256:
                raise ValidationError({"file": "Unsupported workbook dimensions."})
            rows = sheet.iter_rows(max_row=100001, max_col=256, values_only=True)
            headers = next(rows, ())
            required = (
                "No. Pesanan",
                "Status Pesanan",
                "Waktu Pesanan Dibuat",
                "Waktu Pembayaran Dilakukan",
                "Waktu Pesanan Selesai",
                "SKU Induk",
                "Nomor Referensi SKU",
                "Jumlah",
                "Subtotal Pesanan",
                "Harga Setelah Diskon",
            )
            if any(headers.count(name) != 1 for name in required):
                raise ValidationError({"file": "Missing or duplicate order headers."})
            selected = {
                index: name
                for index, name in enumerate(headers)
                if name in required
                or name in ("Status Pembatalan/ Pengembalian", "Returned quantity")
            }
            result = []
            for row_number, row in enumerate(rows, start=2):
                if not any(value is not None for value in row):
                    continue
                if row_number > 100000:
                    raise ValidationError({"file": "Unsupported workbook dimensions."})
                result.append({name: row[index] for index, name in selected.items()})
            return result
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError, ValueError) as error:
        raise ValidationError({"file": "Provide a valid .xlsx workbook."}) from error


def money(value: object) -> Decimal:
    try:
        if isinstance(value, str):
            if not re.fullmatch(r"(?:\d+|\d{1,3}(?:\.\d{3})+)(?:,\d{1,2})?", value):
                raise ValueError
            value = value.replace(".", "").replace(",", ".")
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount >= Decimal("10000000000000000"):
            raise ValueError
        return amount
    except (InvalidOperation, ValueError) as error:
        raise ValidationError({"file": "Invalid order amount."}) from error


def order_time(value: object) -> datetime:
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        return moment.replace(tzinfo=COMPANY_TZ) if moment.tzinfo is None else moment
    except ValueError as error:
        raise ValidationError({"file": "Invalid order date."}) from error
