from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory, create_mirror_of
from apps.finance.tests.factories import PeriodCloseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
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
        product = ProductFactory(
            company=self.admin.company,
            category__company=self.admin.company,
            business_entity=BusinessEntityFactory(company=self.admin.company),
        )
        ProductVariantFactory(product=product, sku_variant_code="SHIRT-S")
        create_mirror_of(product, self.channel.business_entity)
        PeriodCloseFactory(
            company=self.admin.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
        )
        self.client.force_authenticate(user=self.admin.user)

    def _upload(self, state: str, paid: str) -> Response:
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet.append(HEADERS)
        sheet.append(
            ["SYN-1", state, "2026-04-02 10:00", paid, "", "", "SHIRT-S", "1", "10.000", "10.000"]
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

    def test_paying_an_existing_order_on_a_mirror_refuses_the_file(self) -> None:
        first = self._upload("Belum Bayar", "-")
        self.assertEqual(first.status_code, 200, first.data)

        response = self._upload("Selesai", "2026-04-02 11:00")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("mirrored", str(response.data["file"]))
        self.assertEqual(SalesOrder.objects.get().status, SalesOrder.OrderStatus.PENDING)
