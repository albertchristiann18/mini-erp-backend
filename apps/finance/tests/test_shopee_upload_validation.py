from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.models import AccountsReceivable
from apps.finance.tests.factories import PeriodCloseFactory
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


class ShopeeUploadValidationTest(APITestCase):
    def setUp(self) -> None:
        self.admin = UserProfileFactory(role="admin")
        self.warehouse = WarehouseFactory(company=self.admin.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.admin.company, default_warehouse=self.warehouse
        )
        product = ProductFactory(
            company=self.admin.company,
            category__company=self.admin.company,
            business_entity=self.channel.business_entity,
        )
        self.variant = ProductVariantFactory(product=product, company=self.admin.company)
        self.client.force_authenticate(user=self.admin.user)

    def workbook(self, headers: list, row: list | None = None) -> bytes:
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet.append(headers)
        if row:
            sheet.append(row)
        data = BytesIO()
        workbook.save(data)
        return data.getvalue()

    def upload(self, content: bytes) -> int:
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {"channel": str(self.channel.id), "file": SimpleUploadedFile("orders.xlsx", content)},
            format="multipart",
        )
        return response.status_code

    def test_rejects_corrupt_and_invalid_headers(self) -> None:
        PeriodCloseFactory(
            company=self.admin.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
        )
        for content in (
            b"not a zip",
            self.workbook(HEADERS[:-1]),
            self.workbook(HEADERS + [HEADERS[0]]),
        ):
            with self.subTest(content=content[:10]):
                self.assertEqual(self.upload(content), 400)

    def test_requires_active_warehouse_and_openings(self) -> None:
        self.assertEqual(self.upload(b"bad"), 409)
        self.channel.default_warehouse = None
        self.channel.save(update_fields=["default_warehouse"])
        self.assertEqual(self.upload(b"bad"), 400)
        self.channel.default_warehouse = self.warehouse
        self.channel.save(update_fields=["default_warehouse"])
        self.warehouse.is_active = False
        self.warehouse.save(update_fields=["is_active"])
        self.assertEqual(self.upload(b"bad"), 400)

    def test_rejects_closed_period_without_booking(self) -> None:
        PeriodCloseFactory(
            company=self.admin.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
        )
        PeriodCloseFactory(
            company=self.admin.company,
            business_entity=self.channel.business_entity,
            period="2026-04",
            is_opening=False,
        )
        row = [
            "SYNTHETIC",
            "Selesai",
            "2026-04-02 10:00",
            "2026-04-02 11:00",
            "",
            "",
            self.variant.sku_variant_code,
            "1",
            "100",
            "100",
        ]
        self.assertEqual(self.upload(self.workbook(HEADERS, row)), 409)
        self.assertEqual(SalesOrder.objects.count(), 0)
        self.assertEqual(AccountsReceivable.objects.count(), 0)

    def test_rejects_invalid_quantities_and_amounts(self) -> None:
        PeriodCloseFactory(
            company=self.admin.company,
            business_entity=self.channel.business_entity,
            period="2025-12",
        )
        for quantity, subtotal, price in (
            ("0", "100", "100"),
            ("-1", "100", "100"),
            ("1.5", "100", "100"),
            ("1", "-1", "100"),
            ("1", "100", "abc"),
            ("1", "99", "100"),
        ):
            with self.subTest(quantity=quantity, subtotal=subtotal, price=price):
                row = [
                    "SYNTHETIC",
                    "Selesai",
                    "2026-04-02 10:00",
                    "2026-04-02 11:00",
                    "",
                    "",
                    self.variant.sku_variant_code,
                    quantity,
                    subtotal,
                    price,
                ]
                self.assertEqual(self.upload(self.workbook(HEADERS, row)), 400)
        self.assertEqual(SalesOrder.objects.count(), 0)
