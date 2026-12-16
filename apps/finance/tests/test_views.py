from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import fitz
from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.models import AccountsPayable, AccountsReceivable
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    AccountsReceivableFactory,
    PaymentRecordFactory,
)
from apps.finance.views import AccountsPayableViewSet
from apps.inventory.tests.factories import ProductCogsFactory, StockMovementFactory
from apps.purchasing.tests.factories import PurchaseOrderFactory
from apps.sales.models import SalesOrder
from apps.sales.tests.factories import (
    SalesOrderCogsDetailFactory,
    SalesOrderFactory,
    SalesOrderItemFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.models import UserProfile
from core.test_helpers import local_media_api


class AccountsPayableAPITest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.user = User.objects.create_user(
            username="ap_api_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_list_accounts_payable(self):
        AccountsPayableFactory(company=self.company)
        AccountsPayableFactory(company=self.company)
        response = self.client.get("/accounts-payable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 2)

    def test_get_single_accounts_payable(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        response = self.client.get(f"/accounts-payable/{ap.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["total_amount"], "1000000.00")

    def test_record_payment_partial(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        response = self.client.post(
            f"/accounts-payable/{ap.id}/record-payment/",
            {
                "amount": 400000,
                "payment_date": str(date.today()),
                "payment_method": "TRANSFER",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        ap.refresh_from_db()
        self.assertEqual(ap.status, AccountsPayable.PaymentStatus.PARTIAL)

    def test_payment_proof_download_uses_private_local_route(self) -> None:
        payable = AccountsPayableFactory(company=self.company)
        other_payable = AccountsPayableFactory(company=self.company)
        empty_payment = PaymentRecordFactory(accounts_payable=payable)
        other_profile = UserProfileFactory()
        detail_url = f"/accounts-payable/{payable.id}/"
        download_client = APIClient()
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {AccessToken.for_user(self.user)}"}
        other_bearer = {"HTTP_AUTHORIZATION": f"Bearer {AccessToken.for_user(other_profile.user)}"}
        doc = fitz.open()
        doc.new_page()
        proof = doc.tobytes()
        doc.close()

        with local_media_api(AccountsPayableViewSet):
            response = self.client.post(
                f"{detail_url}record-payment/",
                {
                    "amount": Decimal("100.00"),
                    "payment_date": date.today().isoformat(),
                    "payment_method": "TRANSFER",
                    "proof_file": SimpleUploadedFile("proof.pdf", proof, "application/pdf"),
                },
                format="multipart",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
            payment_id = response.data["id"]
            payment_path = f"payments/{payment_id}/proof-file/"
            proof_url = f"{detail_url}{payment_path}"
            detail = self.client.get(detail_url)
            self.assertEqual(detail.status_code, status.HTTP_200_OK)
            proofs = {payment["id"]: payment["proof_file"] for payment in detail.data["payments"]}
            self.assertIsNone(proofs[str(empty_payment.id)])
            self.assertEqual(proofs[payment_id], proof_url)

            download = download_client.get(proof_url, **bearer)
            self.assertEqual(download.status_code, status.HTTP_200_OK)
            self.assertEqual(b"".join(download.streaming_content), proof)
            self.assertEqual(download["Content-Type"], "application/pdf")
            self.assertRegex(
                download["Content-Disposition"], r'^attachment; filename="[0-9a-f]{32}\.pdf"$'
            )
            self.assertEqual(download["Cache-Control"], "private, no-store")
            self.assertEqual(
                download_client.get(proof_url).status_code, status.HTTP_401_UNAUTHORIZED
            )
            invalid_auth = download_client.get(proof_url, HTTP_AUTHORIZATION="Bearer invalid")
            self.assertEqual(invalid_auth.status_code, status.HTTP_401_UNAUTHORIZED)
            foreign_company = download_client.get(proof_url, **other_bearer)
            self.assertEqual(foreign_company.status_code, status.HTTP_404_NOT_FOUND)

            missing_proof = f"{detail_url}payments/{empty_payment.id}/proof-file/"
            wrong_payable = f"/accounts-payable/{other_payable.id}/{payment_path}"
            malformed_payment = f"{detail_url}payments/invalid/proof-file/"
            for unavailable_url in (missing_proof, wrong_payable, malformed_payment):
                with self.subTest(url=unavailable_url):
                    result = download_client.get(unavailable_url, **bearer)
                    self.assertEqual(result.status_code, status.HTTP_404_NOT_FOUND)

            profileless = AccessToken.for_user(UserFactory())
            no_company = download_client.get(proof_url, HTTP_AUTHORIZATION=f"Bearer {profileless}")
            self.assertEqual(no_company.status_code, status.HTTP_404_NOT_FOUND)

            stored_name = payable.payments.get(pk=payment_id).proof_file.name
            public_download = download_client.get(default_storage.url(stored_name))
            self.assertEqual(public_download.status_code, status.HTTP_404_NOT_FOUND)
            default_storage.delete(stored_name)
            self.assertEqual(
                download_client.get(proof_url, **bearer).status_code, status.HTTP_404_NOT_FOUND
            )

    def test_purchase_order_attachments_and_payment_proof_keep_signed_r2_urls(self) -> None:
        attachments = {
            "purchase_order_invoice_file": "po/invoices/invoice.pdf",
            "delivery_order_file": "po/delivery_orders/delivery.pdf",
            "delivery_order_invoice_file": "po/delivery_invoices/delivery-invoice.pdf",
            "packing_list_file": "po/packing_lists/packing-list.pdf",
        }
        po = PurchaseOrderFactory(company=self.company, **attachments)
        payable = AccountsPayableFactory(company=self.company, purchase_order=po)
        proof = "finance/payment_proofs/proof.pdf"
        PaymentRecordFactory(accounts_payable=payable, proof_file=proof)

        with self.settings(
            MEDIA_STORAGE="r2",
            STORAGES={
                "default": {
                    "BACKEND": "storages.backends.s3.S3Storage",
                    "OPTIONS": {
                        "access_key": "test",
                        "secret_key": "test",
                        "bucket_name": "attachments",
                        "endpoint_url": "https://storage.example.test",
                    },
                },
            },
        ):
            po_response = self.client.get(f"/purchase-order/{po.id}/")
            payable_response = self.client.get(f"/accounts-payable/{payable.id}/")

        self.assertEqual(po_response.status_code, status.HTTP_200_OK)
        self.assertEqual(payable_response.status_code, status.HTTP_200_OK)
        signed_urls = {path: po_response.data[field] for field, path in attachments.items()}
        signed_urls[proof] = payable_response.data["payments"][0]["proof_file"]
        for path, signed_url in signed_urls.items():
            with self.subTest(path=path):
                url = urlsplit(signed_url)
                self.assertEqual(url.netloc, "storage.example.test")
                self.assertEqual(url.path, f"/attachments/{path}")
                self.assertIn("X-Amz-Signature", parse_qs(url.query))

    def test_record_payment_full_marks_paid(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        response = self.client.post(
            f"/accounts-payable/{ap.id}/record-payment/",
            {
                "amount": 1000000,
                "payment_date": str(date.today()),
                "payment_method": "CASH",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        ap.refresh_from_db()
        self.assertEqual(ap.status, AccountsPayable.PaymentStatus.PAID)

    def test_record_payment_exceeds_remaining_fails(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        response = self.client.post(
            f"/accounts-payable/{ap.id}/record-payment/",
            {
                "amount": 1500000,
                "payment_date": str(date.today()),
                "payment_method": "TRANSFER",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class AccountsReceivableAPITest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.user = User.objects.create_user(
            username="ar_api_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_list_accounts_receivable(self):
        AccountsReceivableFactory(company=self.company)
        response = self.client.get("/accounts-receivable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

    def test_settle_receivable(self):
        ar = AccountsReceivableFactory(company=self.company, expected_amount=500000)
        response = self.client.post(
            f"/accounts-receivable/{ar.id}/settle/",
            {
                "settled_amount": 500000,
                "settlement_date": str(date.today()),
                "marketplace_settlement_id": "MKP-456",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ar.refresh_from_db()
        self.assertEqual(ar.status, AccountsReceivable.SettlementStatus.SETTLED)


class CompanyScopedViewsTest(APITestCase):
    """Tests for company-scoped data isolation in finance views."""

    def setUp(self):
        self.company_a = CompanyFactory()
        self.company_b = CompanyFactory()
        self.user_a = User.objects.create_user(
            username="fin_user_a", password="password", is_staff=True
        )
        self.user_b = User.objects.create_user(
            username="fin_user_b", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user_a, company=self.company_a, role="admin")
        UserProfile.objects.create(user=self.user_b, company=self.company_b, role="admin")

        self.ap_a = AccountsPayableFactory(company=self.company_a)
        self.ap_b = AccountsPayableFactory(company=self.company_b)

        self.ar_a = AccountsReceivableFactory(company=self.company_a)
        self.ar_b = AccountsReceivableFactory(company=self.company_b)

    def test_accounts_payable_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/accounts-payable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [ap["id"] for ap in response.data["results"]]
        self.assertIn(str(self.ap_a.id), ids)
        self.assertNotIn(str(self.ap_b.id), ids)

    def test_accounts_receivable_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/accounts-receivable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [ar["id"] for ar in response.data["results"]]
        self.assertIn(str(self.ar_a.id), ids)
        self.assertNotIn(str(self.ar_b.id), ids)

    def test_report_uses_authenticated_company(self):
        self.client.force_authenticate(user=self.user_a)
        from datetime import date

        today = date.today()
        start = today - timedelta(days=30)
        response = self.client.get(
            f"/reports/income-statement/?start_date={start}&end_date={today}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class ReportAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.other_company = CompanyFactory()
        user = UserProfileFactory(company=self.company).user
        self.client.force_authenticate(user=user)

    def test_reports_require_all_date_parameters(self) -> None:
        balance_sheet = self.client.get("/reports/balance-sheet/")
        self.assertEqual(balance_sheet.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(balance_sheet.json(), {"error": "as_of_date is required."})

        for report in ("cash-flow", "stock-movement", "cogs"):
            for query in ({"end_date": "2026-03-31"}, {"start_date": "2026-03-01"}):
                with self.subTest(report=report, query=query):
                    response = self.client.get(f"/reports/{report}/", query)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertEqual(
                        response.json(), {"error": "start_date and end_date are required."}
                    )

    def test_balance_sheet_serializes_assets_and_unpaid_liabilities_for_company(self) -> None:
        variant = ProductVariantFactory(product=ProductFactory(company=self.company))
        ProductCogsFactory(
            product_variant=variant,
            company=self.company,
            remaining_qty=3,
            remaining_cost=Decimal("75.49"),
        )
        AccountsReceivableFactory(
            company=self.company, expected_amount=Decimal("55.00"), settled_amount=Decimal("5.00")
        )
        AccountsPayableFactory(
            company=self.company, total_amount=Decimal("45.50"), paid_amount=Decimal("5.00")
        )
        AccountsReceivableFactory(company=self.other_company)
        AccountsPayableFactory(company=self.other_company)

        response = self.client.get("/reports/balance-sheet/", {"as_of_date": "2026-03-31"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "as_of": "2026-03-31",
                "assets": {
                    "inventory_value": Decimal("75"),
                    "accounts_receivable": Decimal("50"),
                    "total_assets": Decimal("125"),
                },
                "liabilities": {
                    "accounts_payable": Decimal("41"),
                    "total_liabilities": Decimal("41"),
                },
                "equity": {"retained_earnings": Decimal("85")},
            },
        )
        self.assertIsInstance(response.json()["liabilities"]["accounts_payable"], int)

    def test_cash_flow_counts_company_receipts_and_payments_inside_period(self) -> None:
        payment_day = date(2026, 3, 1)
        payable = AccountsPayableFactory(company=self.company)
        AccountsReceivableFactory(
            company=self.company,
            settled_amount=Decimal("150.50"),
            settlement_date=date(2026, 3, 31),
        )
        AccountsReceivableFactory(
            company=self.company,
            settled_amount=Decimal("20.00"),
            settlement_date=date(2026, 4, 1),
        )
        AccountsReceivableFactory(
            company=self.other_company,
            settled_amount=Decimal("30.00"),
            settlement_date=date(2026, 3, 31),
        )
        PaymentRecordFactory(
            accounts_payable=payable, amount=Decimal("50.00"), payment_date=payment_day
        )
        PaymentRecordFactory(accounts_payable=payable, payment_date=date(2026, 2, 28))
        PaymentRecordFactory(
            accounts_payable=AccountsPayableFactory(company=self.other_company),
            payment_date=payment_day,
        )

        response = self.client.get(
            "/reports/cash-flow/", {"start_date": "2026-03-01", "end_date": "2026-03-31"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "period": {"start": "2026-03-01", "end": "2026-03-31"},
                "operating": {
                    "cash_in_sales": Decimal("151"),
                    "cash_out_purchases": Decimal("50"),
                    "cash_out_expenses": Decimal("0"),
                    "net_operating": Decimal("101"),
                },
                "net_cash_flow": Decimal("101"),
            },
        )

    def test_dashboard_serializes_company_sales_and_stock(self) -> None:
        order_date = datetime(2026, 3, 15, 12, tzinfo=UTC)
        variant = ProductVariantFactory(
            product=ProductFactory(company=self.company), total_available_qty=3
        )
        order = SalesOrderFactory(
            company=self.company,
            order_date=order_date,
            status=SalesOrder.OrderStatus.CONFIRMED,
            net_revenue=Decimal("80.50"),
            gross_profit=Decimal("20.00"),
        )
        SalesOrderItemFactory(
            sales_order=order, product_variant=variant, quantity=2, selling_price=Decimal("40.25")
        )
        SalesOrderFactory(company=self.company, order_date=order_date)
        SalesOrderFactory(company=self.other_company, order_date=order_date)
        ProductVariantFactory(product=ProductFactory(company=self.other_company))

        with patch("django.utils.timezone.now", return_value=order_date):
            response = self.client.get("/reports/dashboard/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["today_orders"], 2)
        self.assertEqual(data["today_revenue"], Decimal("81"))
        self.assertEqual(data["mtd_profit"], Decimal("20"))
        self.assertEqual(data["pending_orders"], 1)
        self.assertEqual(
            data["low_stock_variants"],
            [
                {
                    "variant_id": str(variant.id),
                    "sku": variant.sku_variant_code,
                    "name": variant.name,
                    "available_qty": Decimal("3"),
                }
            ],
        )
        self.assertEqual(
            data["top_skus_mtd"],
            [
                {
                    "variant_id": str(variant.id),
                    "sku": variant.sku_variant_code,
                    "name": variant.name,
                    "qty_sold": Decimal("2"),
                    "revenue": Decimal("81"),
                }
            ],
        )

    def test_stock_movement_filters_warehouse_and_variant_within_company(self) -> None:
        product = ProductFactory(company=self.company)
        variant = ProductVariantFactory(
            product=product, total_available_qty=12, current_cogs=Decimal("2.50")
        )
        other_variant = ProductVariantFactory(product=product)
        foreign_variant = ProductVariantFactory(product=ProductFactory(company=self.other_company))
        warehouse = WarehouseFactory(company=self.company)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 3, 10, tzinfo=UTC)):
            StockMovementFactory(
                company=self.company, warehouse=warehouse, product_variant=variant, quantity=5
            )
            StockMovementFactory(
                company=self.company, warehouse=warehouse, product_variant=other_variant, quantity=3
            )
            StockMovementFactory(
                company=self.company,
                warehouse=WarehouseFactory(company=self.company),
                product_variant=variant,
                quantity=7,
            )
        with patch("django.utils.timezone.now", return_value=datetime(2026, 4, 1, tzinfo=UTC)):
            StockMovementFactory(
                company=self.company, warehouse=warehouse, product_variant=variant, quantity=11
            )
        dates = {"start_date": "2026-03-01", "end_date": "2026-03-31"}

        unfiltered = self.client.get("/reports/stock-movement/", dates)
        self.assertEqual(unfiltered.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {row["variant_id"] for row in unfiltered.json()},
            {str(variant.id), str(other_variant.id)},
        )
        response = self.client.get(
            "/reports/stock-movement/",
            {**dates, "warehouse_id": str(warehouse.id), "variant_id": str(variant.id)},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            [
                {
                    "variant_id": str(variant.id),
                    "sku": variant.sku_variant_code,
                    "name": variant.name,
                    "beginning_qty": Decimal("7"),
                    "in_purchase": Decimal("5"),
                    "out_sales": Decimal("0"),
                    "adjustments": Decimal("0"),
                    "returns": Decimal("0"),
                    "ending_qty": Decimal("12"),
                    "ending_value": Decimal("30"),
                }
            ],
        )
        foreign = self.client.get(
            "/reports/stock-movement/", {**dates, "variant_id": str(foreign_variant.id)}
        )
        self.assertEqual(foreign.status_code, status.HTTP_200_OK)
        self.assertEqual(foreign.json(), [])

    def test_cogs_filters_order_and_serializes_fifo_layers(self) -> None:
        order_date = datetime(2026, 3, 10, 12, tzinfo=UTC)
        order = SalesOrderFactory(company=self.company, order_date=order_date)
        variant = ProductVariantFactory(product=ProductFactory(company=self.company))
        item = SalesOrderItemFactory(
            sales_order=order,
            product_variant=variant,
            quantity=2,
            selling_price=Decimal("35.49"),
            actual_cogs_per_unit=Decimal("10.75"),
            actual_cogs_total=Decimal("21.50"),
        )
        layer = ProductCogsFactory(
            company=self.company, product_variant=variant, reference_number="PO-FIFO"
        )
        SalesOrderCogsDetailFactory(
            sales_order_item=item,
            product_cogs=layer,
            quantity_consumed=2,
            cogs_per_unit=Decimal("10.75"),
        )
        another_order = SalesOrderFactory(company=self.company, order_date=order_date)
        SalesOrderItemFactory(sales_order=another_order, product_variant=variant)
        SalesOrderItemFactory(
            sales_order=SalesOrderFactory(
                company=self.company, order_date=datetime(2026, 4, 1, tzinfo=UTC)
            ),
            product_variant=variant,
        )
        foreign_order = SalesOrderFactory(company=self.other_company, order_date=order_date)
        SalesOrderItemFactory(sales_order=foreign_order)
        order.refresh_from_db()
        another_order.refresh_from_db()
        dates = {"start_date": "2026-03-01", "end_date": "2026-03-31"}

        unfiltered = self.client.get("/reports/cogs/", dates)
        self.assertEqual(unfiltered.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {row["order_number"] for row in unfiltered.json()},
            {order.order_number, another_order.order_number},
        )
        response = self.client.get("/reports/cogs/", {**dates, "sales_order_id": str(order.id)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            [
                {
                    "order_number": order.order_number,
                    "order_date": "2026-03-10",
                    "variant_sku": variant.sku_variant_code,
                    "variant_name": variant.name,
                    "quantity": Decimal("2"),
                    "selling_price": Decimal("35"),
                    "actual_cogs_per_unit": Decimal("11"),
                    "actual_cogs_total": Decimal("22"),
                    "fifo_layers": [
                        {
                            "reference": "PO-FIFO",
                            "qty_consumed": Decimal("2"),
                            "cogs_per_unit": Decimal("11"),
                            "total": Decimal("22"),
                        }
                    ],
                }
            ],
        )
