from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import fitz
from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.serializers import Serializer
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.finance.models import (
    AccountsPayable,
    AccountsReceivable,
    PaymentRecord,
    RecapTransaction,
)
from apps.finance.serializers import RecordPaymentSerializer, SettleReceivableSerializer
from apps.finance.services.period_service import COMPANY_TZ
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    AccountsReceivableFactory,
    CashAccountFactory,
    PaymentRecordFactory,
    PeriodCloseFactory,
)
from apps.finance.views import AccountsPayableViewSet
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.tests.factories import PurchaseOrderFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory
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

    def test_accounts_payable_shows_po_number_and_supplier_name(self):
        ap = AccountsPayableFactory(company=self.company)
        ap.purchase_order.refresh_from_db()  # po number is set by a database trigger
        response = self.client.get(f"/accounts-payable/{ap.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["po_number"], ap.purchase_order.purchase_order_number)
        self.assertEqual(response.data["supplier_name"], ap.purchase_order.supplier_name)

    def test_accounts_payable_without_supplier_name_returns_null(self):
        AccountsPayableFactory(company=self.company, purchase_order__supplier_name=None)
        response = self.client.get("/accounts-payable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["results"][0]["supplier_name"])

    def test_list_shows_the_orders_buying_entity(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        AccountsPayableFactory(company=self.company, purchase_order__buying_entity=entity)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/accounts-payable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = response.data["results"][0]
        self.assertEqual(row["buying_entity_id"], str(entity.id))
        self.assertEqual(row["buying_entity_name"], entity.name)
        entity_lookups = [
            query["sql"]
            for query in queries.captured_queries
            if f'FROM "{BusinessEntity._meta.db_table}"' in query["sql"]
        ]
        self.assertEqual(entity_lookups, [])

    def test_order_without_buying_entity_gives_null_entity_fields(self) -> None:
        AccountsPayableFactory(company=self.company, purchase_order__buying_entity=None)
        response = self.client.get("/accounts-payable/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = response.data["results"][0]
        self.assertIsNone(row["buying_entity_id"])
        self.assertIsNone(row["buying_entity_name"])

    def test_payment_from_the_bills_entity_account_posts_one_cash_out(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        payable = AccountsPayableFactory(
            company=self.company,
            purchase_order__company=self.company,
            purchase_order__buying_entity=entity,
        )
        account = CashAccountFactory(company=self.company, business_entity=entity)
        PeriodCloseFactory(company=self.company, business_entity=entity, period="2026-08")
        url = f"/accounts-payable/{payable.id}/"

        bill = self.client.get(url)
        self.assertEqual(bill.data["buying_entity_id"], str(account.business_entity_id))
        response = self.client.post(
            f"{url}record-payment/",
            {
                "amount": "400000.00",
                "payment_date": "2026-09-12",
                "payment_method": "TRANSFER",
                "cash_account_id": str(account.pk),
                "occurred_at": "2026-09-12T12:00:00+07:00",
                "request_id": "pay-from-entity-account",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            list(account.recap_transactions.values_list("direction", "amount")),
            [(RecapTransaction.Direction.OUT, Decimal("400000.00"))],
        )
        self.assertEqual(self.client.get(url).data["paid_amount"], "400000.00")

    def test_future_payment_is_refused_and_a_corrected_retry_is_recorded(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        payable = AccountsPayableFactory(
            company=self.company,
            purchase_order__company=self.company,
            purchase_order__buying_entity=entity,
        )
        account = CashAccountFactory(company=self.company, business_entity=entity)
        url = f"/accounts-payable/{payable.id}/record-payment/"
        future = (timezone.now() + timedelta(days=2)).astimezone(COMPANY_TZ)
        body = {
            "amount": "400000.00",
            "payment_date": future.date().isoformat(),
            "payment_method": "TRANSFER",
            "cash_account_id": str(account.pk),
            "occurred_at": future.isoformat(),
            "request_id": "future-payment",
        }

        refused = self.client.post(url, body, format="json")

        self.assertEqual(refused.status_code, status.HTTP_400_BAD_REQUEST, refused.data)
        self.assertEqual(refused.data, {"error": "Date cannot be in the future."})
        self.assertFalse(payable.payments.exists())
        self.assertFalse(account.recap_transactions.exists())
        self.assertFalse(payable.purchase_order.finance_actions.exists())

        retried = self.client.post(
            url,
            {**body, "payment_date": "2026-09-12", "occurred_at": "2026-09-12T12:00:00+07:00"},
            format="json",
        )

        self.assertEqual(retried.status_code, status.HTTP_201_CREATED, retried.data)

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

    def test_record_payment_accepts_empty_note(self) -> None:
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        response = self.client.post(
            f"/accounts-payable/{ap.id}/record-payment/",
            {
                "amount": 400000,
                "payment_date": str(date.today()),
                "payment_method": "TRANSFER",
                "note": "",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(PaymentRecord.objects.get(accounts_payable=ap).note, "")
        ap.refresh_from_db()
        self.assertEqual(ap.remaining_amount, Decimal("600000"))
        self.assertEqual(ap.status, AccountsPayable.PaymentStatus.PARTIAL)

    def _reference_serializers(self, value: str) -> dict[str, Serializer]:
        """Valid payloads for both serializers, keyed by the reference field set to value."""
        return {
            "reference_number": RecordPaymentSerializer(
                data={
                    "amount": "1.00",
                    "payment_date": str(date.today()),
                    "payment_method": "TRANSFER",
                    "reference_number": value,
                }
            ),
            "marketplace_settlement_id": SettleReceivableSerializer(
                data={
                    "settled_amount": "1.00",
                    "settlement_date": str(date.today()),
                    "marketplace_settlement_id": value,
                }
            ),
        }

    def test_optional_text_fields_accept_empty_string(self) -> None:
        for serializer in self._reference_serializers("").values():
            self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_reference_fields_refuse_more_than_255_characters(self) -> None:
        for field, serializer in self._reference_serializers("x" * 256).items():
            self.assertFalse(serializer.is_valid())
            self.assertEqual(list(serializer.errors), [field])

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
        self.assertEqual(
            response.data["error"],
            "Payment amount 1500000.00 exceeds remaining amount 1000000.00.",
        )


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


class LegacyReportEndpointsTest(APITestCase):
    def test_legacy_report_endpoints_are_gone(self) -> None:
        self.client.force_authenticate(user=UserProfileFactory().user)
        for report in (
            "income-statement",
            "balance-sheet",
            "cash-flow",
            "dashboard",
            "stock-movement",
            "cogs",
        ):
            with self.subTest(report=report):
                response = self.client.get(f"/reports/{report}/")
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
