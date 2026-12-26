from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.models import Product
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import ProductVariantWarehouse
from apps.inventory.tests.factories import create_mirrored_stock
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.sales.models import SalesOrder
from core.factories import UserProfileFactory, WarehouseFactory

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


class ShopeeMirroredUploadTest(APITestCase):
    def setUp(self) -> None:
        self.admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=self.admin.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.admin.company, default_warehouse=warehouse
        )
        self.stock, self.mirror = create_mirrored_stock(
            self.admin.company, warehouse, self.channel.business_entity
        )
        PeriodCloseFactory(
            company=self.admin.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
        )
        self.client.force_authenticate(user=self.admin.user)

    def _upload(self, state: str, paid: str, number: str = "SYN-1") -> Response:
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet.append(HEADERS)
        sheet.append(
            [number, state, "2026-04-02 10:00", paid, "", "", "SHIRT-S", "1", "10.000", "10.000"]
        )
        data = BytesIO()
        workbook.save(data)
        return self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {
                "channel": str(self.channel.id),
                "file": SimpleUploadedFile("orders.xlsx", data.getvalue()),
            },
            format="multipart",
        )

    def _physical_qty(self) -> int:
        return ProductVariantWarehouse.objects.get(pk=self.stock.pk).physical_qty

    def test_paying_orders_on_a_mirror_takes_the_sources_stock(self) -> None:
        first = self._upload("Belum Bayar", "-")
        self.assertEqual(first.status_code, 200, first.data)

        existing = self._upload("Selesai", "2026-04-02 11:00")
        new = self._upload("Selesai", "2026-04-02 11:00", "SYN-2")

        self.assertEqual((existing.status_code, new.status_code), (200, 200), new.data)
        self.assertEqual(
            list(SalesOrder.objects.values_list("status", flat=True)),
            [SalesOrder.OrderStatus.CONFIRMED] * 2,
        )
        self.assertEqual(self._physical_qty(), 3)

    def test_paying_an_order_on_a_stopped_mirror_refuses_the_file(self) -> None:
        self._upload("Belum Bayar", "-")
        Product.objects.filter(pk=self.mirror.pk).update(is_active=False)

        response = self._upload("Selesai", "2026-04-02 11:00")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("stopped", str(response.data["file"]))
        self.assertEqual(SalesOrder.objects.get().status, SalesOrder.OrderStatus.PENDING)
        self.assertEqual(self._physical_qty(), 5)
