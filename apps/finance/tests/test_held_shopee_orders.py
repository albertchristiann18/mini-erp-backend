from datetime import datetime, timezone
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


class HeldShopeeOrdersTest(APITestCase):
    def test_fix_historical_order_after_channel_reassignment(self) -> None:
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
        other_variant = ProductVariantFactory(product=product, company=admin.company)
        other_channel = MarketplaceConnectionFactory(
            company=admin.company,
            business_entity=channel.business_entity,
            default_warehouse=warehouse,
            display_name="Other channel",
        )
        ProductVariantWarehouseFactory(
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

        def upload(sku: str, paid: bool, selected_channel=channel):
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
                    "HISTORICAL",
                    "Selesai" if paid else "Belum Bayar",
                    "2026-04-02 10:00",
                    "2026-04-02 11:00" if paid else "-",
                    "",
                    "",
                    sku,
                    "1",
                    "59.500",
                    "59.500",
                ]
            )
            data = BytesIO()
            workbook.save(data)
            return self.client.post(
                "/finance/uploads/shopee/pesanan/",
                {
                    "channel": str(selected_channel.id),
                    "file": SimpleUploadedFile("orders.xlsx", data.getvalue()),
                },
                format="multipart",
            )

        self.assertEqual(upload(variant.sku_variant_code, False).status_code, 200)
        self.assertEqual(
            upload(other_variant.sku_variant_code, False, other_channel).status_code, 200
        )
        channel.business_entity = BusinessEntityFactory(company=admin.company)
        channel.save()
        other_channel.business_entity = channel.business_entity
        other_channel.save()
        unrelated = ProductVariantFactory(
            company=admin.company,
            product__company=admin.company,
            product__category__company=admin.company,
            product__business_entity=channel.business_entity,
            sku_variant_code="HISTORICAL-ALIAS",
        )
        self.assertEqual(upload("HISTORICAL-ALIAS", True).data["held"], 1)
        self.assertEqual(upload("HISTORICAL-ALIAS", True, other_channel).data["held"], 1)
        response = self.client.get("/finance/held-orders/")
        self.assertEqual(response.data["results"][0]["unresolved_skus"], ["HISTORICAL-ALIAS"])
        self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "HISTORICAL-ALIAS", "product": str(unrelated.pk)},
            format="json",
        )
        self.assertEqual(self.client.get("/finance/held-orders/").data["count"], 2)
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "HISTORICAL-ALIAS", "product": str(variant.pk)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.get("/finance/held-orders/").data["count"], 1)
        self.assertEqual(
            SalesOrder.objects.get(sales_channel=channel).status, SalesOrder.OrderStatus.CONFIRMED
        )
        self.assertEqual(
            SalesOrder.objects.get(sales_channel=other_channel).status,
            SalesOrder.OrderStatus.PENDING,
        )
        self.assertEqual(AccountsReceivable.objects.count(), 1)

    def test_fix_same_order_number_on_two_channels(self) -> None:
        admin = UserProfileFactory(role="admin")
        first_warehouse = WarehouseFactory(company=admin.company)
        second_warehouse = WarehouseFactory(company=admin.company)
        first = MarketplaceConnectionFactory(
            company=admin.company, default_warehouse=first_warehouse
        )
        second = MarketplaceConnectionFactory(
            company=admin.company,
            business_entity=first.business_entity,
            default_warehouse=second_warehouse,
            display_name="Second channel",
        )
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=first.business_entity,
        )
        variant = ProductVariantFactory(product=product, company=admin.company)
        PeriodCloseFactory(
            company=admin.company, business_entity=first.business_entity, period="2025-12"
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
                "SAME-NUMBER",
                "Belum Bayar",
                "2026-04-02 10:00",
                "-",
                "",
                "",
                "UNKNOWN-SHARED",
                "1",
                "59.500",
                "59.500",
            ]
        )
        data = BytesIO()
        workbook.save(data)
        for channel in (first, second):
            response = self.client.post(
                "/finance/uploads/shopee/pesanan/",
                {
                    "channel": str(channel.id),
                    "file": SimpleUploadedFile("orders.xlsx", data.getvalue()),
                },
                format="multipart",
            )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response.data["held"], 1)
        variant.sku_variant_code = "UNKNOWN-SHARED"
        variant.save(update_fields=["sku_variant_code"])
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "UNKNOWN-SHARED", "product": str(variant.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["created"], 2)
        self.assertEqual(
            set(SalesOrder.objects.values_list("sales_channel_id", "warehouse_id")),
            {(first.pk, first_warehouse.pk), (second.pk, second_warehouse.pk)},
        )

    def test_stale_partial_resolution_can_be_replaced(self) -> None:
        admin = UserProfileFactory(role="admin")
        warehouse = WarehouseFactory(company=admin.company)
        channel = MarketplaceConnectionFactory(company=admin.company, default_warehouse=warehouse)
        other_entity = BusinessEntityFactory(company=admin.company)
        product = ProductFactory(
            company=admin.company,
            category__company=admin.company,
            business_entity=channel.business_entity,
        )
        stale = ProductVariantFactory(product=product, company=admin.company)
        replacement = ProductVariantFactory(
            product__company=admin.company,
            product__category__company=admin.company,
            product__business_entity=channel.business_entity,
            company=admin.company,
        )
        second = ProductVariantFactory(product=replacement.product, company=admin.company)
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
        for sku in ("UNKNOWN-A", "UNKNOWN-B"):
            sheet.append(
                [
                    "SYNTHETIC-PARTIAL",
                    "Belum Bayar",
                    "2026-04-02 10:00",
                    "-",
                    "",
                    "",
                    sku,
                    "1",
                    "59.500",
                    "59.500",
                ]
            )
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
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "UNKNOWN-A", "product": str(stale.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        product.business_entity = other_entity
        product.save(update_fields=["business_entity"])
        response = self.client.get("/finance/held-orders/")
        self.assertEqual(response.data["results"][0]["unresolved_skus"], ["UNKNOWN-A", "UNKNOWN-B"])
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "UNKNOWN-A", "product": str(replacement.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "UNKNOWN-B", "product": str(second.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(self.client.get("/finance/held-orders/").data["count"], 0)

    def test_fix_books_all_held_orders_and_rejects_foreign_variant(self) -> None:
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
        foreign = ProductVariantFactory()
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
        for number in ("SYNTHETIC-1", "SYNTHETIC-2"):
            sheet.append(
                [
                    number,
                    "Selesai",
                    "2026-04-02 10:00",
                    "2026-04-02 11:00",
                    "2026-04-03 10:00",
                    "",
                    "UNKNOWN",
                    "1",
                    "59.500",
                    "59.500",
                ]
            )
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
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["held"], 2)
        self.assertEqual(SalesOrder.objects.count(), 0)
        self.assertEqual(AccountsReceivable.objects.count(), 0)
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 10)
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "UNKNOWN", "product": str(foreign.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "UNKNOWN", "product": str(variant.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(SalesOrder.objects.count(), 2)
        self.assertEqual(AccountsReceivable.objects.count(), 2)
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
        self.assertEqual(SalesOrder.objects.count(), 2)
        self.assertEqual(AccountsReceivable.objects.count(), 2)
        response = self.client.get("/finance/held-orders/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)

        sheet.delete_rows(3)
        sheet.cell(row=2, column=7, value=" NEW-ALIAS ")
        changed = BytesIO()
        workbook.save(changed)
        stock.refresh_from_db()
        booked_stock = stock.physical_qty
        receivables = list(
            AccountsReceivable.objects.order_by("pk").values_list("expected_amount", flat=True)
        )
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("orders.xlsx", changed.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["held"], 1)
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, booked_stock)
        self.assertEqual(
            list(
                AccountsReceivable.objects.order_by("pk").values_list("expected_amount", flat=True)
            ),
            receivables,
        )

        sheet.cell(row=1, column=11, value="Status Pembatalan/ Pengembalian")
        sheet.cell(row=1, column=12, value="Returned quantity")
        sheet.cell(row=2, column=1, value="INVALID-RETURN")
        sheet.cell(row=2, column=7, value="MISSING")
        sheet.cell(row=2, column=11, value="Permintaan Disetujui")
        sheet.cell(row=2, column=12, value="invalid")
        invalid = BytesIO()
        workbook.save(invalid)
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("orders.xlsx", invalid.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["skipped"],
            [{"order_number": "INVALID-RETURN", "reason": "Invalid returned quantity."}],
        )
        self.assertEqual(self.client.get("/finance/held-orders/").data["count"], 1)
        wrong_variant = ProductVariantFactory(product=product, company=admin.company)
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "NEW-ALIAS", "product": str(wrong_variant.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.get("/finance/held-orders/")
        self.assertEqual(response.data["results"][0]["unresolved_skus"], ["NEW-ALIAS"])
        response = self.client.post(
            "/finance/held-orders/fix/",
            {"sku": "NEW-ALIAS", "product": str(variant.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        response = self.client.get("/finance/held-orders/")
        self.assertEqual(response.data["count"], 0)
        response = self.client.post(
            "/finance/uploads/shopee/pesanan/",
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("orders.xlsx", changed.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["created"], 0)
        self.assertEqual(response.data["updated"], 0)
        self.assertEqual(response.data["held"], 0)
        self.assertEqual(response.data["skipped"], [])
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, booked_stock)
        self.assertEqual(
            list(
                AccountsReceivable.objects.order_by("pk").values_list("expected_amount", flat=True)
            ),
            receivables,
        )

        sheet.cell(row=2, column=1, value="SYNTHETIC-1")
        sheet.cell(row=2, column=7, value="RETURN-ALIAS")
        sheet.cell(row=2, column=11, value="Permintaan Disetujui")
        sheet.cell(row=2, column=12, value="1")
        data = BytesIO()
        workbook.save(data)
        first_seen = datetime(2026, 5, 10, 12, tzinfo=timezone.utc)
        with patch("django.utils.timezone.now", return_value=first_seen):
            response = self.client.post(
                "/finance/uploads/shopee/pesanan/",
                {
                    "channel": str(channel.id),
                    "file": SimpleUploadedFile("orders.xlsx", data.getvalue()),
                },
                format="multipart",
            )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response.data["held"], 1)
        with patch(
            "django.utils.timezone.now", return_value=datetime(2026, 6, 11, 12, tzinfo=timezone.utc)
        ):
            response = self.client.post(
                "/finance/held-orders/fix/",
                {"sku": "RETURN-ALIAS", "product": str(variant.id)},
                format="json",
            )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(SalesReturn.objects.get().refund_date, first_seen)

        sheet.cell(row=2, column=1, value="TOO-LARGE")
        sheet.cell(row=2, column=7, value="MISSING-LARGE")
        sheet.cell(row=2, column=11, value="")
        sheet.cell(row=2, column=12, value="")
        sheet.cell(row=2, column=9, value="6.000.000.000.000.000")
        sheet.cell(row=2, column=10, value="6.000.000.000.000.000")
        sheet.append(
            [
                "TOO-LARGE",
                "Selesai",
                "2026-04-02 10:00",
                "2026-04-02 11:00",
                "2026-04-03 10:00",
                "",
                "MISSING-LARGE",
                "1",
                "6.000.000.000.000.000",
                "6.000.000.000.000.000",
            ]
        )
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
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["skipped"],
            [{"order_number": "TOO-LARGE", "reason": "Order total exceeds the allowed amount."}],
        )
        self.assertEqual(self.client.get("/finance/held-orders/").data["count"], 0)
