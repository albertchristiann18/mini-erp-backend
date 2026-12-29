from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.models import AccountsReceivable
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.models import SalesOrder, SalesReturn
from core.factories import UserProfileFactory, WarehouseFactory


class ShopeeOrderUploadTest(APITestCase):
    def test_first_seen_cancelled_paid_order_records_dates_without_booking(self) -> None:
        admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=admin.company)
        channel = MarketplaceConnectionFactory(company=admin.company, default_warehouse=warehouse)
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=channel.business_entity,
        )
        variant = ProductVariantFactory(
            product=product, company=admin.company, total_available_qty=10
        )
        stock = ProductVariantWarehouseFactory(
            company=admin.company, warehouse=warehouse, product_variant=variant, physical_qty=10
        )
        PeriodCloseFactory(
            company=admin.company, business_entity=channel.business_entity, period="2025-12"
        )
        self.client.force_authenticate(user=admin.user)
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet.append(
            [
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
        )
        sheet.append(
            [
                "SYNTHETIC-CANCELLED",
                "Batal",
                "2026-04-02 10:00",
                "2026-04-02 11:00",
                "",
                "",
                variant.sku_variant_code,
                "2",
                "119.000",
                "59.500",
            ]
        )
        data = BytesIO()
        workbook.save(data)
        moment = datetime(2026, 5, 10, 12, tzinfo=timezone.utc)
        # The cancellation month is closed: a cancelled file row must still be accepted.
        PeriodCloseFactory(
            company=admin.company,
            business_entity=channel.business_entity,
            period="2026-05",
            is_opening=False,
        )
        for _ in range(2):
            with patch("django.utils.timezone.now", return_value=moment):
                response = self.client.post(
                    "/finance/uploads/shopee/pesanan/",
                    {
                        "channel": str(channel.id),
                        "file": SimpleUploadedFile("orders.xlsx", data.getvalue()),
                    },
                    format="multipart",
                )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["skipped"], [])
        order = SalesOrder.objects.get()
        self.assertEqual(order.shopee_paid_date, datetime(2026, 4, 2, 4, tzinfo=timezone.utc))
        self.assertEqual(order.cancelled_date, moment)
        self.assertIsNone(order.confirmed_date)
        self.assertEqual(AccountsReceivable.objects.count(), 0)
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 10)

    def test_pending_order_is_cancelled_by_upload_in_a_closed_month(self) -> None:
        admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=admin.company)
        channel = MarketplaceConnectionFactory(company=admin.company, default_warehouse=warehouse)
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=channel.business_entity,
        )
        variant = ProductVariantFactory(
            product=product, company=admin.company, total_available_qty=10
        )
        ProductVariantWarehouseFactory(
            company=admin.company, warehouse=warehouse, product_variant=variant, physical_qty=10
        )
        PeriodCloseFactory(
            company=admin.company, business_entity=channel.business_entity, period="2025-12"
        )
        self.client.force_authenticate(user=admin.user)

        def upload(order_status: str) -> SimpleUploadedFile:
            workbook = Workbook()
            sheet = workbook.active
            assert sheet is not None
            sheet.append(
                [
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
            )
            sheet.append(
                [
                    "SYNTHETIC-PENDING-CANCEL",
                    order_status,
                    "2026-04-02 10:00",
                    "-",
                    "",
                    "",
                    variant.sku_variant_code,
                    "2",
                    "119.000",
                    "59.500",
                ]
            )
            data = BytesIO()
            workbook.save(data)
            return SimpleUploadedFile("orders.xlsx", data.getvalue())

        moment = datetime(2026, 5, 10, 12, tzinfo=timezone.utc)
        for order_status, expected in (
            ("Belum Bayar", SalesOrder.OrderStatus.PENDING),
            ("Batal", SalesOrder.OrderStatus.CANCELLED),
        ):
            with patch("django.utils.timezone.now", return_value=moment):
                response = self.client.post(
                    "/finance/uploads/shopee/pesanan/",
                    {"channel": str(channel.id), "file": upload(order_status)},
                    format="multipart",
                )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["skipped"], [])
            self.assertEqual(SalesOrder.objects.get().status, expected)
            if expected == SalesOrder.OrderStatus.PENDING:
                PeriodCloseFactory(
                    company=admin.company,
                    business_entity=channel.business_entity,
                    period="2026-05",
                    is_opening=False,
                )

    def test_pending_order_is_booked_once_when_paid(self) -> None:
        admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=admin.company)
        channel = MarketplaceConnectionFactory(company=admin.company, default_warehouse=warehouse)
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=channel.business_entity,
        )
        variant = ProductVariantFactory(
            product=product, company=admin.company, total_available_qty=10
        )
        stock = ProductVariantWarehouseFactory(
            company=admin.company, warehouse=warehouse, product_variant=variant, physical_qty=10
        )
        ProductCogsFactory(
            company=admin.company,
            warehouse=warehouse,
            product_variant=variant,
            original_qty=10,
            remaining_qty=10,
            cogs_amount=50000,
        )
        PeriodCloseFactory(
            company=admin.company, business_entity=channel.business_entity, period="2025-12"
        )
        self.client.force_authenticate(user=admin.user)

        def upload(paid: bool) -> SimpleUploadedFile:
            workbook = Workbook()
            sheet = workbook.active
            assert sheet is not None
            sheet.append(
                [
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
            )
            sheet.append(
                [
                    "SYNTHETIC-PENDING",
                    "Selesai" if paid else "Belum Bayar",
                    "2026-04-02 10:00",
                    "2026-04-02 11:00" if paid else "-",
                    "",
                    "",
                    variant.sku_variant_code,
                    "2",
                    "119.000",
                    "59.500",
                ]
            )
            data = BytesIO()
            workbook.save(data)
            return SimpleUploadedFile("orders.xlsx", data.getvalue())

        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {"channel": str(channel.id), "file": upload(False)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["skipped"], [])
        order = SalesOrder.objects.get()
        self.assertEqual(order.status, SalesOrder.OrderStatus.PENDING)
        self.assertEqual(AccountsReceivable.objects.count(), 0)
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 10)
        historical_entity = channel.business_entity
        channel.business_entity = BusinessEntityFactory(company=admin.company)
        channel.save()
        historical_close = PeriodCloseFactory(
            company=admin.company,
            business_entity=historical_entity,
            period="2026-04",
            is_opening=False,
        )
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {"channel": str(channel.id), "file": upload(True)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["skipped"],
            [{"order_number": "SYNTHETIC-PENDING", "reason": "The month is closed."}],
        )
        order.refresh_from_db()
        self.assertEqual(order.status, SalesOrder.OrderStatus.PENDING)
        self.assertEqual(AccountsReceivable.objects.count(), 0)
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 10)
        historical_close.delete()
        for _ in range(2):
            response = self.client.post(
                "/finance/uploads/shopee/pesanan/",
                {"channel": str(channel.id), "file": upload(True)},
                format="multipart",
            )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["skipped"], [])
        order.refresh_from_db()
        self.assertEqual(order.status, SalesOrder.OrderStatus.CONFIRMED)
        self.assertEqual(order.warehouse, warehouse)
        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(AccountsReceivable.objects.get().expected_amount, Decimal("119000"))
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 8)

    def test_approved_return_upload_preserves_stock_and_receivable_on_retry(self) -> None:
        admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=admin.company)
        channel = MarketplaceConnectionFactory(company=admin.company, default_warehouse=warehouse)
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=channel.business_entity,
        )
        variant = ProductVariantFactory(
            product=product, company=admin.company, total_available_qty=10
        )
        stock = ProductVariantWarehouseFactory(
            company=admin.company, warehouse=warehouse, product_variant=variant, physical_qty=10
        )
        ProductCogsFactory(
            company=admin.company,
            warehouse=warehouse,
            product_variant=variant,
            original_qty=10,
            remaining_qty=10,
            cogs_amount=50000,
        )
        PeriodCloseFactory(
            company=admin.company, business_entity=channel.business_entity, period="2025-12"
        )
        self.client.force_authenticate(user=admin.user)

        def upload(returned: bool, status: str = "Selesai") -> SimpleUploadedFile:
            workbook = Workbook()
            sheet = workbook.active
            assert sheet is not None
            sheet.append(
                [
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
                    "Status Pembatalan/ Pengembalian",
                    "Returned quantity",
                ]
            )
            sheet.append(
                [
                    "SYNTHETIC-RETURN",
                    status,
                    "2026-04-02 10:00",
                    "2026-04-02 11:00",
                    "2026-04-03 10:00",
                    "",
                    variant.sku_variant_code,
                    "2",
                    "119.000",
                    "59.500",
                    "Permintaan Disetujui" if returned else "",
                    "1" if returned else "0",
                ]
            )
            data = BytesIO()
            workbook.save(data)
            return SimpleUploadedFile("orders.xlsx", data.getvalue())

        moment = datetime(2026, 5, 10, 12, tzinfo=timezone.utc)
        for returned in (False, True, True):
            with patch("django.utils.timezone.now", return_value=moment):
                response = self.client.post(
                    "/finance/uploads/shopee/pesanan/",
                    {"channel": str(channel.id), "file": upload(returned)},
                    format="multipart",
                )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["skipped"], [])
        returned_order = SalesReturn.objects.get()
        self.assertEqual(returned_order.refund_date, moment)
        self.assertEqual(returned_order.items.get().quantity, 1)
        self.assertEqual(returned_order.refund_amount, Decimal("0"))
        self.assertEqual(AccountsReceivable.objects.get().expected_amount, Decimal("119000"))
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 8)
        order = SalesOrder.objects.get()
        self.assertEqual(order.shopee_completed_date, datetime(2026, 4, 3, 3, tzinfo=timezone.utc))
        self.assertIsNone(order.completed_date)
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {"channel": str(channel.id), "file": upload(False, "Batal")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["skipped"][0]["order_number"], "SYNTHETIC-RETURN")
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 8)
        self.assertEqual(SalesOrder.objects.get().status, order.status)
        self.assertEqual(AccountsReceivable.objects.get().expected_amount, Decimal("119000"))
        self.assertEqual(SalesReturn.objects.count(), 1)

    def test_foreign_channel_is_not_found(self) -> None:
        admin = UserProfileFactory(role="admin")
        channel = MarketplaceConnectionFactory()
        self.client.force_authenticate(user=admin.user)
        workbook = Workbook()
        data = BytesIO()
        workbook.save(data)
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("orders.xlsx", data.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 404)

    def test_cancel_paid_order_and_retry(self) -> None:
        admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=admin.company)
        channel = MarketplaceConnectionFactory(company=admin.company, default_warehouse=warehouse)
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=channel.business_entity,
        )
        variant = ProductVariantFactory(
            product=product, company=admin.company, total_available_qty=10
        )
        second_variant = ProductVariantFactory(
            product=product, company=admin.company, total_available_qty=10
        )
        stock = ProductVariantWarehouseFactory(
            company=admin.company, warehouse=warehouse, product_variant=variant, physical_qty=10
        )
        layer = ProductCogsFactory(
            company=admin.company,
            warehouse=warehouse,
            product_variant=variant,
            original_qty=10,
            remaining_qty=10,
            cogs_amount=50000,
        )
        ProductVariantWarehouseFactory(
            company=admin.company,
            warehouse=warehouse,
            product_variant=second_variant,
            physical_qty=10,
        )
        ProductCogsFactory(
            company=admin.company,
            warehouse=warehouse,
            product_variant=second_variant,
            original_qty=10,
            remaining_qty=10,
            cogs_amount=30000,
        )
        PeriodCloseFactory(
            company=admin.company, business_entity=channel.business_entity, period="2025-12"
        )
        self.client.force_authenticate(user=admin.user)

        def upload(status: str = "Perlu Dikirim") -> SimpleUploadedFile:
            workbook = Workbook()
            sheet = workbook.active
            assert sheet is not None
            sheet.append(
                [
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
            )
            sheet.append(
                [
                    "SYNTHETIC-1",
                    status,
                    "2026-04-02 10:00",
                    "2026-04-02 11:00",
                    "",
                    "",
                    variant.sku_variant_code,
                    "2",
                    "119.000",
                    "59.500",
                ]
            )
            sheet.append(
                [
                    "SYNTHETIC-1",
                    status,
                    "2026-04-02 10:00",
                    "2026-04-02 11:00",
                    "",
                    "",
                    second_variant.sku_variant_code,
                    "1",
                    "20.000",
                    "20.000",
                ]
            )
            data = BytesIO()
            workbook.save(data)
            return SimpleUploadedFile("orders.xlsx", data.getvalue())

        for _ in range(2):
            response = self.client.post(
                "/finance/uploads/shopee/pesanan/",
                {"channel": str(channel.id), "file": upload()},
                format="multipart",
            )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["skipped"], [])
        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(AccountsReceivable.objects.get().expected_amount, Decimal("139000"))
        stock.refresh_from_db()
        layer.refresh_from_db()
        self.assertEqual(stock.physical_qty, 8)
        self.assertEqual(layer.remaining_qty, 8)
        cancelled_at = datetime(2026, 5, 10, 12, tzinfo=timezone.utc)
        for moment in (cancelled_at, datetime(2026, 5, 15, 12, tzinfo=timezone.utc)):
            with patch("django.utils.timezone.now", return_value=moment):
                response = self.client.post(
                    "/finance/uploads/shopee/pesanan/",
                    {"channel": str(channel.id), "file": upload("Batal")},
                    format="multipart",
                )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["skipped"], [])
            if moment == cancelled_at:
                self.assertEqual(
                    response.data["warnings"],
                    [
                        "Some cancellations were recorded using the upload time because the Shopee export did not include a cancellation date."
                    ],
                )
        order = SalesOrder.objects.get()
        self.assertEqual(order.cancelled_date, cancelled_at)
        self.assertEqual(order.status, SalesOrder.OrderStatus.CANCELLED)
        self.assertEqual(AccountsReceivable.objects.get().expected_amount, Decimal("0"))
        stock.refresh_from_db()
        layer.refresh_from_db()
        self.assertEqual(stock.physical_qty, 10)
        self.assertEqual(layer.remaining_qty, 10)
        self.assertEqual(len(order.cancellation_cogs), 2)
        self.assertEqual(order.net_revenue, Decimal("139000"))
        self.assertEqual(
            sum(Decimal(detail["total_cost"]) for detail in order.cancellation_cogs),
            Decimal("130000"),
        )
