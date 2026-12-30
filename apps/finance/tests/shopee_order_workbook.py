from io import BytesIO
from typing import Any

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.response import Response
from rest_framework.test import APIClient

HEADERS = [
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
]


def orders_workbook(headers: list[str], *rows: list[Any], title: str = "Sheet") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = title
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    data = BytesIO()
    workbook.save(data)
    return data.getvalue()


def post_orders(client: APIClient, channel: str, content: bytes) -> Response:
    return client.post(
        "/finance/uploads/shopee/pesanan/",
        {"channel": channel, "file": SimpleUploadedFile("orders.xlsx", content)},
        format="multipart",
    )
