from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import exceptions
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductVariantFactory
from apps.finance.models import (
    AccountsPayable,
    PeriodClose,
    PurchaseOrderUpcomingEntry,
    RecapTransaction,
)
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.period_service import COMPANY_TZ, period_for
from apps.finance.services.purchase_order_finance_service import record_freight_payment
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    CashAccountFactory,
    PaymentRecordFactory,
    PeriodCloseFactory,
)
from apps.inventory.models import ProductCogs, StockMovement
from apps.inventory.tests.factories import ProductCogsFactory
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import (
    PurchaseOrder,
    PurchaseOrderDetail,
    PurchaseOrderFreightAdjustment,
)
from apps.purchasing.services.purchasing_service import PurchaseOrderService
from apps.purchasing.services.short_receipt_service import preview_short_receipts
from apps.purchasing.tests.factories import (
    PurchaseOrderDetailFactory,
    PurchaseOrderFactory,
    SupplierFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.models import UserProfile


class ShortReceiptAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.warehouse = WarehouseFactory(company=self.company)
        self.supplier = SupplierFactory(company=self.company)
        self.variant = ProductVariantFactory(company=self.company, product__company=self.company)
        profile = UserProfileFactory(
            company=self.company, role=UserProfile.ROLE_ADMIN, user=UserFactory(is_staff=True)
        )
        self.client.force_authenticate(profile.user)

    def delivered_order(self) -> tuple[PurchaseOrder, PurchaseOrderDetail, AccountsPayable]:
        po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            buying_entity=self.entity,
            supplier=self.supplier,
            status=PurchaseOrder.POStatus.DELIVERED,
            total_amount=Decimal("1000.00"),
        )
        detail = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=po,
            product_variant=self.variant,
            ordered_qty=10,
            received_qty=2,
            remarks="Short shipment.",
            unit_price_base=Decimal("100.00"),
            total_price_base=Decimal("1000.00"),
        )
        payable = AccountsPayableFactory(
            company=self.company, purchase_order=po, total_amount=1000, paid_amount=750
        )
        PaymentRecordFactory(accounts_payable=payable, amount=750)
        return po, detail, payable

    def test_preview_uses_proposed_cumulative_receipt_without_saving_it(self) -> None:
        po, detail, _ = self.delivered_order()
        result = self.client.post(
            f"/purchase-order/{po.pk}/check_transition/",
            {"status": "COMPLETED", "order_details": [{"id": str(detail.pk), "received_qty": 5}]},
            format="json",
        )

        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(
            result.data["short_receipts"],
            [{"detail_id": str(detail.pk), "shortfall_amount": "250.00"}],
        )
        stored = self.client.get(f"/purchase-order/{po.pk}/")
        self.assertEqual(stored.data["order_details"][0]["received_qty"], 2)

    def test_partial_payment_is_allocated_by_ordered_value_at_preview_and_completion(self) -> None:
        po, detail, payable = self.delivered_order()
        detail.ordered_qty = 1
        detail.received_qty = 0
        detail.unit_price_base = Decimal("1.00")
        detail.total_price_base = Decimal("1.00")
        detail.save()
        other = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=po,
            product_variant=self.variant,
            ordered_qty=1,
            received_qty=0,
            unit_price_base=Decimal("2.00"),
            total_price_base=Decimal("2.00"),
        )
        payable.payments.all().update(amount=Decimal("1.00"))
        result = preview_short_receipts(po, [])
        self.assertCountEqual(
            result,
            [
                {"detail_id": str(detail.pk), "shortfall_amount": "0.33"},
                {"detail_id": str(other.pk), "shortfall_amount": "0.67"},
            ],
        )
        PurchaseOrderService().update_purchase_order(
            po,
            {
                "status": "COMPLETED",
                "short_receipts": [
                    {"detail_id": str(detail.pk), "resolution": "LOSS"},
                    {"detail_id": str(other.pk), "resolution": "LOSS"},
                ],
            },
        )
        self.assertCountEqual(
            po.upcoming_entries.filter(
                kind=PurchaseOrderUpcomingEntry.Kind.SHORT_RECEIPT_LOSS
            ).values_list("detail_id", "amount"),
            [(detail.pk, Decimal("-0.33")), (other.pk, Decimal("-0.67"))],
        )

    def test_credit_below_paid_shortfall_posts_only_the_uncovered_loss(self) -> None:
        po, detail, _ = self.delivered_order()
        PurchaseOrderService().update_purchase_order(
            po,
            {
                "status": PurchaseOrder.POStatus.COMPLETED,
                "order_details": [{"id": str(detail.pk), "received_qty": 5}],
                "short_receipts": [
                    {
                        "detail_id": str(detail.pk),
                        "resolution": "CREDIT",
                        "credit_amount": Decimal("200.00"),
                    }
                ],
            },
        )
        self.assertCountEqual(
            po.upcoming_entries.values_list("kind", "amount", "credit_delta"),
            [
                ("CREDIT_CONFIRMED", Decimal("0"), Decimal("200")),
                ("SHORT_RECEIPT_LOSS", Decimal("-50"), Decimal("0")),
            ],
        )

    def test_completion_rejects_a_supplier_from_another_company(self) -> None:
        po, detail, _ = self.delivered_order()
        supplier = SupplierFactory(company=CompanyFactory())
        result = self.client.patch(
            f"/purchase-order/{po.pk}/",
            {
                "status": "COMPLETED",
                "supplier_id": str(supplier.pk),
                "order_details": [{"id": str(detail.pk), "received_qty": 5}],
                "short_receipts": [
                    {"detail_id": str(detail.pk), "resolution": "CREDIT", "credit_amount": "250.00"}
                ],
            },
            format="json",
        )
        self.assertEqual(result.status_code, 404)
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.DELIVERED)
        self.assertFalse(po.upcoming_entries.exists())

    def test_ledger_payment_rejects_unrecognized_proof_content(self) -> None:
        _, _, payable = self.delivered_order()
        proof = SimpleUploadedFile("proof.png", b"invalid image data", content_type="image/png")
        with self.assertRaisesMessage(
            exceptions.ValidationError, "Upload a PDF, JPEG, or PNG file."
        ):
            AccountsPayableService().record_payment(
                payable, {"request_id": "invalid-proof", "proof_file": proof}
            )

    def test_legacy_payment_rejects_unrecognized_proof_content(self) -> None:
        _, _, payable = self.delivered_order()
        proof = SimpleUploadedFile("proof.pdf", b"not a pdf", content_type="application/pdf")
        with self.assertRaises(exceptions.ValidationError):
            AccountsPayableService().record_payment(
                payable,
                {
                    "amount": Decimal("1.00"),
                    "payment_date": datetime(2026, 9, 12).date(),
                    "proof_file": proof,
                },
            )
        payable.refresh_from_db()
        self.assertEqual(payable.paid_amount, Decimal("750.00"))

    def test_freight_requires_delivered_but_retry_after_completion_succeeds(self) -> None:
        po, _, _ = self.delivered_order()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        data = {
            "cash_account_id": str(bank.pk),
            "occurred_at": datetime(2026, 9, 10, 12, tzinfo=COMPANY_TZ),
            "amount": Decimal("10.00"),
            "request_id": "status-freight",
        }
        for status in (
            PurchaseOrder.POStatus.DRAFT,
            PurchaseOrder.POStatus.ORDERED,
            PurchaseOrder.POStatus.SHIPPED,
            PurchaseOrder.POStatus.COMPLETED,
        ):
            po.status = status
            po.save()
            with self.assertRaises(exceptions.ValidationError):
                record_freight_payment(po, data)
            self.assertFalse(po.finance_actions.filter(request_id="status-freight").exists())
            self.assertFalse(bank.recap_transactions.exists())
        po.status = PurchaseOrder.POStatus.DELIVERED
        po.save()
        action = record_freight_payment(po, data)
        po.status = PurchaseOrder.POStatus.COMPLETED
        po.save()
        self.assertEqual(record_freight_payment(po, data).pk, action.pk)

    def test_freight_payment_requires_finance_role(self) -> None:
        po, _, _ = self.delivered_order()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        body = {
            "cash_account_id": str(bank.pk),
            "occurred_at": "2026-09-10T12:00:00+07:00",
            "amount": "10.00",
            "request_id": "finance-role-freight",
        }
        url = f"/purchase-order/{po.pk}/record-freight-payment/"
        staff = UserProfileFactory(
            company=self.company, role="viewer", user=UserFactory(is_staff=True)
        )
        self.client.force_authenticate(staff.user)
        self.assertEqual(self.client.post(url, body, format="json").status_code, 403)
        finance = UserProfileFactory(
            company=self.company, role=UserProfile.ROLE_FINANCE, user=UserFactory(is_staff=False)
        )
        self.client.force_authenticate(finance.user)
        self.assertEqual(self.client.post(url, body, format="json").status_code, 201)

    def test_paid_purchase_order_cannot_change_supplier(self) -> None:
        po, _, _ = self.delivered_order()
        other = SupplierFactory(company=self.company)
        url = f"/purchase-order/{po.pk}/"
        self.assertEqual(
            self.client.patch(url, {"supplier_id": str(po.supplier_id)}, format="json").status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(url, {"supplier_id": str(other.pk)}, format="json").status_code, 400
        )
        unpaid = PurchaseOrderFactory(
            company=self.company, warehouse=self.warehouse, supplier=self.supplier
        )
        result = self.client.patch(
            f"/purchase-order/{unpaid.pk}/", {"supplier_id": str(other.pk)}, format="json"
        )
        self.assertEqual(result.status_code, 200, result.data)

    def test_ledger_payments_and_refunds_require_finance_but_legacy_accepts_staff(self) -> None:
        po, detail, payable = self.delivered_order()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        payment_url = f"/accounts-payable/{payable.pk}/record-payment/"
        refund_url = f"/purchase-order/{po.pk}/record-supplier-refund/"
        payment = {
            "amount": "10.00",
            "payment_date": "2026-09-10",
            "payment_method": "TRANSFER",
            "cash_account_id": str(bank.pk),
            "occurred_at": "2026-09-10T12:00:00+07:00",
            "request_id": "role-payment",
        }
        refund = {
            "amount": "5.00",
            "detail_id": str(detail.pk),
            "cash_account_id": str(bank.pk),
            "occurred_at": "2026-09-10T12:00:00+07:00",
            "request_id": "role-refund",
        }
        staff = UserProfileFactory(
            company=self.company, role="viewer", user=UserFactory(is_staff=True)
        )
        self.client.force_authenticate(staff.user)
        self.assertEqual(self.client.post(payment_url, payment, format="json").status_code, 403)
        self.assertEqual(self.client.post(refund_url, refund, format="json").status_code, 403)
        legacy = {"amount": "10.00", "payment_date": "2026-09-10", "payment_method": "TRANSFER"}
        self.assertEqual(self.client.post(payment_url, legacy, format="json").status_code, 201)
        finance = UserProfileFactory(
            company=self.company, role=UserProfile.ROLE_FINANCE, user=UserFactory(is_staff=False)
        )
        self.client.force_authenticate(finance.user)
        self.assertEqual(self.client.post(payment_url, payment, format="json").status_code, 201)
        self.assertEqual(self.client.post(refund_url, refund, format="json").status_code, 201)

    def test_freight_payment_retries_return_one_cash_row_and_leave_net_freight_alone(self) -> None:
        po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            buying_entity=self.entity,
            supplier=self.supplier,
            status=PurchaseOrder.POStatus.DELIVERED,
            actual_shipping_fee=Decimal("30.00"),
        )
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        body = {
            "cash_account_id": str(bank.pk),
            "occurred_at": "2026-09-10T12:00:00+07:00",
            "amount": "50.00",
            "request_id": "freight-payment-1",
        }
        url = f"/purchase-order/{po.pk}/record-freight-payment/"

        posted = self.client.post(url, body, format="json")
        retried = self.client.post(url, body, format="json")
        changed = self.client.post(url, {**body, "amount": "51.00"}, format="json")

        self.assertEqual(posted.status_code, 201)
        self.assertEqual(retried.status_code, 201, retried.data)
        self.assertEqual(retried.json(), posted.json())
        self.assertEqual(changed.status_code, 409, changed.data)
        rows = self.client.get(
            f"/finance/recap/?scope=entity:{self.entity.pk}&period=2026-09"
        ).data["results"]
        self.assertEqual(
            [(row["category"], row["direction"], row["amount"], row["is_system"]) for row in rows],
            [("SHIPPING", "OUT", "50.00", True)],
        )
        result = self.client.get(f"/purchase-order/{po.pk}/")
        self.assertEqual(Decimal(str(result.data["actual_shipping_fee"])), Decimal("30.00"))

    def test_refund_posts_cash_and_reduces_only_the_item_shortfall(self) -> None:
        po, detail, _ = self.delivered_order()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        url = f"/purchase-order/{po.pk}/record-supplier-refund/"

        refund = self.client.post(
            url,
            {
                "cash_account_id": str(bank.pk),
                "occurred_at": "2026-09-11T12:00:00+07:00",
                "detail_id": str(detail.pk),
                "amount": "50.00",
                "request_id": "refund-1",
            },
            format="json",
        )

        self.assertEqual(refund.status_code, 201)
        preview = self.client.post(
            f"/purchase-order/{po.pk}/check_transition/",
            {"status": "COMPLETED", "order_details": [{"id": str(detail.pk), "received_qty": 5}]},
            format="json",
        )
        self.assertEqual(preview.data["short_receipts"][0]["shortfall_amount"], "200.00")
        rows = self.client.get(
            f"/finance/recap/?scope=entity:{self.entity.pk}&period=2026-09"
        ).data["results"]
        self.assertEqual(
            [(row["category"], row["direction"], row["amount"], row["is_system"]) for row in rows],
            [("ORDER", "IN", "50.00", True)],
        )

    def test_completion_rejects_missing_choices_before_receiving_more_stock(self) -> None:
        po, detail, _ = self.delivered_order()
        url = f"/purchase-order/{po.pk}/"
        movements = StockMovement.objects.filter(company=self.company)
        layers = ProductCogs.objects.filter(company=self.company)
        before = (movements.count(), layers.count())

        for choices in ({}, {"short_receipts": []}):
            with self.subTest(choices=choices):
                result = self.client.patch(
                    url,
                    {
                        "status": "COMPLETED",
                        "order_details": [{"id": str(detail.pk), "received_qty": 5}],
                        **choices,
                    },
                    format="json",
                )

                self.assertEqual(result.status_code, 400, result.data)
                self.assertIn("short_receipts", result.data)
                stored = self.client.get(url)
                self.assertEqual(stored.data["status"], "DELIVERED")
                self.assertEqual(stored.data["order_details"][0]["received_qty"], 2)
                self.assertEqual((movements.count(), layers.count()), before)
                self.assertFalse(po.upcoming_entries.exists())

    def test_status_advance_rejects_a_paid_shortfall_without_a_choice(self) -> None:
        po, _, _ = self.delivered_order()

        result = self.client.post(
            f"/purchase-order/{po.pk}/advance_status/", {"status": "COMPLETED"}, format="json"
        )

        self.assertEqual(result.status_code, 400, result.data)
        self.assertIn("short_receipts", result.data)
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.DELIVERED)

    def test_status_advance_with_a_loss_choice_completes_and_records_the_loss(self) -> None:
        po, detail, _ = self.delivered_order()

        result = self.client.post(
            f"/purchase-order/{po.pk}/advance_status/",
            {
                "status": "COMPLETED",
                "short_receipts": [{"detail_id": str(detail.pk), "resolution": "LOSS"}],
            },
            format="json",
        )

        self.assertEqual(result.status_code, 200, result.data)
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.COMPLETED)
        self.assertEqual(
            po.upcoming_entries.values_list("amount", flat=True).get(
                kind=PurchaseOrderUpcomingEntry.Kind.SHORT_RECEIPT_LOSS
            ),
            Decimal("-550.00"),
        )

    def test_fully_paid_full_receipt_completes_without_choices(self) -> None:
        for method, path in (("patch", ""), ("post", "advance_status/")):
            with self.subTest(path=path):
                po, detail, payable = self.delivered_order()
                detail.received_qty = 10
                detail.save()
                payable.payments.all().update(amount=Decimal("1000.00"))

                result = getattr(self.client, method)(
                    f"/purchase-order/{po.pk}/{path}", {"status": "COMPLETED"}, format="json"
                )

                self.assertEqual(result.status_code, 200, result.data)
                po.refresh_from_db()
                self.assertEqual(po.status, PurchaseOrder.POStatus.COMPLETED)

    def test_ledger_goods_payment_cannot_exceed_remaining_goods_amount(self) -> None:
        po, _, payable = self.delivered_order()
        po.total_item_amount = Decimal("800.00")
        po.save()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        result = self.client.post(
            f"/accounts-payable/{payable.pk}/record-payment/",
            {
                "amount": "100.00",
                "payment_date": "2026-09-12",
                "payment_method": "TRANSFER",
                "cash_account_id": str(bank.pk),
                "occurred_at": "2026-09-12T12:00:00+07:00",
                "request_id": "excess-goods",
            },
            format="json",
        )
        self.assertEqual(result.status_code, 400, result.data)
        self.assertFalse(po.finance_actions.filter(request_id="excess-goods").exists())
        self.assertFalse(bank.recap_transactions.exists())

    def test_new_payable_accepts_goods_and_other_charges_once(self) -> None:
        po = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            buying_entity=self.entity,
            status=PurchaseOrder.POStatus.DELIVERED,
            total_item_amount=Decimal("800.00"),
            total_order_amount=Decimal("900.00"),
            total_amount=Decimal("1000.00"),
        )
        PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=po,
            product_variant=self.variant,
            ordered_qty=8,
            received_qty=2,
            unit_price_base=Decimal("100.00"),
            total_price_base=Decimal("800.00"),
        )
        payable = AccountsPayableService().create_payable_from_po(po)
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        url = f"/accounts-payable/{payable.pk}/record-payment/"
        body = {
            "amount": "900.00",
            "payment_date": "2026-09-12",
            "payment_method": "TRANSFER",
            "cash_account_id": str(bank.pk),
            "occurred_at": "2026-09-12T12:00:00+07:00",
            "request_id": "goods-and-charges",
        }
        result = self.client.post(url, body, format="json")
        replay = self.client.post(url, body, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(replay.json(), result.json())
        payable.refresh_from_db()
        self.assertEqual(payable.paid_amount, Decimal("900.00"))
        preview = self.client.post(
            f"/purchase-order/{po.pk}/check_transition/", {"status": "COMPLETED"}, format="json"
        )
        self.assertEqual(preview.data["short_receipts"][0]["shortfall_amount"], "600.00")

    def test_ap_payment_posts_cash_once_and_rejects_foreign_and_closed_period_writes(self) -> None:
        _, _, payable = self.delivered_order()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        foreign_account = CashAccountFactory()
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-08")
        url = f"/accounts-payable/{payable.pk}/record-payment/"
        body = {
            "amount": "100.00",
            "payment_date": "2026-09-12",
            "payment_method": "TRANSFER",
            "cash_account_id": str(bank.pk),
            "occurred_at": "2026-09-11T19:00:00-10:00",
            "request_id": "goods-payment-1",
        }

        foreign = self.client.post(
            url, {**body, "cash_account_id": str(foreign_account.pk)}, format="json"
        )
        posted = self.client.post(url, body, format="json")
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-09", is_opening=False
        )
        retried = self.client.post(url, body, format="json")
        closed = self.client.post(url, {**body, "request_id": "goods-payment-2"}, format="json")

        self.assertEqual(foreign.status_code, 404, foreign.data)
        self.assertEqual(posted.status_code, 201, posted.data)
        self.assertEqual(retried.json(), posted.json())
        self.assertEqual(closed.status_code, 409, closed.data)
        self.assertEqual(closed.data["code"], "period_closed")
        current = self.client.get(f"/accounts-payable/{payable.pk}/")
        self.assertEqual(current.data["paid_amount"], "850.00")
        rows = self.client.get(
            f"/finance/recap/?scope=entity:{self.entity.pk}&period=2026-09"
        ).data["results"]
        self.assertEqual(
            [(row["category"], row["amount"], row["is_system"]) for row in rows],
            [("ORDER", "100.00", True)],
        )

    def test_credit_can_fund_later_payments_and_be_written_off_by_finance(self) -> None:
        source, detail, _ = self.delivered_order()
        source_url = f"/purchase-order/{source.pk}/"
        completed_at = datetime(2026, 9, 10, 12, tzinfo=COMPANY_TZ)
        with patch("django.utils.timezone.now", return_value=completed_at):
            receipt = self.client.patch(
                source_url,
                {
                    "status": "COMPLETED",
                    "order_details": [{"id": str(detail.pk), "received_qty": 5}],
                    "short_receipts": [
                        {
                            "detail_id": str(detail.pk),
                            "resolution": "CREDIT",
                            "credit_amount": "300.00",
                        }
                    ],
                },
                format="json",
            )
        self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(
            source.upcoming_entries.values_list("amount", "credit_delta").get(
                kind="CREDIT_CONFIRMED"
            ),
            (Decimal("50.00"), Decimal("300.00")),
        )
        destination = PurchaseOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            buying_entity=self.entity,
            supplier=self.supplier,
            status=PurchaseOrder.POStatus.ORDERED,
        )
        payable = AccountsPayableFactory(company=self.company, purchase_order=destination)
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2026-09")
        list_url = f"/purchase-order/{destination.pk}/available-supplier-credits/"
        listed = self.client.get(list_url)
        self.assertEqual(
            listed.data["credits"],
            [
                {
                    "source_po_id": str(source.pk),
                    "source_po_number": self.client.get(source_url).data["purchase_order_number"],
                    "available_amount": "300.00",
                }
            ],
        )

        now = datetime(2026, 10, 10, 12, tzinfo=COMPANY_TZ)
        url = f"/accounts-payable/{payable.pk}/record-payment/"
        body = {
            "amount": "250.00",
            "payment_date": now.astimezone(COMPANY_TZ).date().isoformat(),
            "payment_method": "TRANSFER",
            "cash_account_id": str(bank.pk),
            "occurred_at": now.isoformat(),
            "request_id": "mixed-credit-payment",
            "supplier_credits": [{"source_po_id": str(source.pk), "amount": "200.00"}],
        }
        declined = self.client.post(
            url,
            {
                **body,
                "amount": "450.00",
                "supplier_credits": [{"source_po_id": str(source.pk), "amount": "400.00"}],
            },
            format="json",
        )
        self.assertEqual(declined.status_code, 400, declined.data)
        mixed = self.client.post(url, body, format="json")
        self.assertEqual(mixed.status_code, 201, mixed.data)
        fully_funded = self.client.post(
            url,
            {
                "amount": "50.00",
                "payment_date": body["payment_date"],
                "occurred_at": now.isoformat(),
                "request_id": "fully-credit-payment",
                "supplier_credits": [{"source_po_id": str(source.pk), "amount": "50.00"}],
            },
            format="json",
        )
        self.assertEqual(fully_funded.status_code, 201, fully_funded.data)
        cash_out = RecapTransaction.objects.filter(
            company=self.company, occurred_at=now, direction=RecapTransaction.Direction.OUT
        ).values_list("amount", flat=True)
        self.assertEqual(list(cash_out), [Decimal("50.00")])
        self.assertCountEqual(
            PurchaseOrderUpcomingEntry.objects.filter(action__request_id="mixed-credit-payment")
            .exclude(kind="GOODS_PAYMENT")
            .values_list("purchase_order_id", "occurred_at", "amount"),
            [(source.pk, now, Decimal("-200.00")), (destination.pk, now, Decimal("200.00"))],
        )

        write_off_url = f"/purchase-order/{source.pk}/write-off-supplier-credit/"
        write_off_body = {"amount": "25.00", "request_id": "write-off-1"}
        viewer = UserFactory(is_staff=True)
        UserProfileFactory(user=viewer, company=self.company, role="warehouse")
        self.client.force_authenticate(viewer)
        forbidden = self.client.post(write_off_url, write_off_body, format="json")
        self.assertEqual(forbidden.status_code, 403)
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role=UserProfile.ROLE_FINANCE)
        self.client.force_authenticate(finance)
        with patch("django.utils.timezone.now", return_value=now):
            written_off = self.client.post(write_off_url, write_off_body, format="json")
            self.assertEqual(written_off.status_code, 201, written_off.data)
            self.assertEqual(
                self.client.post(write_off_url, write_off_body, format="json").json(),
                written_off.json(),
            )
        self.assertEqual(self.client.get(list_url).data["credits"][0]["available_amount"], "25.00")
        self.assertEqual(
            source.upcoming_entries.values_list("occurred_at", "amount").get(
                kind="CREDIT_WRITE_OFF"
            ),
            (now, Decimal("-25.00")),
        )
        period = period_for(self.company, now)
        rows = self.client.get(
            f"/finance/recap/?scope=entity:{self.entity.pk}&period={period}"
        ).data["results"]
        self.assertEqual([(row["category"], row["amount"]) for row in rows], [("ORDER", "50.00")])

    def complete(self, method: str, po: PurchaseOrder, **body: object) -> Response:
        path = "advance_status/" if method == "post" else ""
        return getattr(self.client, method)(
            f"/purchase-order/{po.pk}/{path}", {"status": "COMPLETED", **body}, format="json"
        )

    def unpaid_order(self) -> tuple[PurchaseOrder, PurchaseOrderDetail]:
        po, detail, payable = self.delivered_order()
        payable.payments.all().delete()
        return po, detail

    def close_month(self, moment: datetime, entity: BusinessEntity | None = None) -> None:
        PeriodCloseFactory(
            company=self.company,
            business_entity=entity or self.entity,
            period=period_for(self.company, moment),
            is_opening=False,
        )

    def receive(self, po: PurchaseOrder, *lines: tuple[PurchaseOrderDetail, int, str]) -> None:
        response = self.client.patch(
            f"/purchase-order/{po.pk}/",
            {
                "order_details": [
                    {"id": str(detail.pk), "received_qty": qty, "received_date": day}
                    for detail, qty, day in lines
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def physical_movement(self, quantity: int) -> StockMovement:
        return StockMovement.objects.get(
            company=self.company, field_change="physical_qty", quantity=quantity
        )

    def test_past_dated_plain_completion_settles_freight_without_goods_entries(self) -> None:
        moment = datetime(2026, 3, 10, 12, tzinfo=COMPANY_TZ)
        for method in ("patch", "post"):
            with self.subTest(method=method):
                po, _ = self.unpaid_order()

                response = self.complete(
                    method, po, actual_shipping_fee="50.00", occurred_at=moment.isoformat()
                )

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(
                    list(
                        PurchaseOrderFreightAdjustment.objects.filter(
                            purchase_order=po
                        ).values_list("occurred_at", "amount")
                    ),
                    [(moment, Decimal("50.00"))],
                )
                self.assertFalse(po.upcoming_entries.exists())

    def test_past_dated_completion_with_a_shortage_dates_its_entries(self) -> None:
        moment = datetime(2026, 3, 10, 12, tzinfo=COMPANY_TZ)
        for method in ("patch", "post"):
            with self.subTest(method=method):
                po, detail, payable = self.delivered_order()
                payable.payments.all().update(payment_date=date(2026, 1, 5))

                response = self.complete(
                    method,
                    po,
                    occurred_at=moment.isoformat(),
                    short_receipts=[{"detail_id": str(detail.pk), "resolution": "LOSS"}],
                )

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(
                    list(po.upcoming_entries.values_list("occurred_at", flat=True)), [moment]
                )

    def test_completion_refuses_closed_months_and_future_dates(self) -> None:
        po, _ = self.unpaid_order()
        self.close_month(timezone.now())
        for method in ("patch", "post"):
            with self.subTest(method=method):
                closed = self.complete(method, po)
                self.assertEqual(closed.status_code, 409, closed.data)
                self.assertEqual(closed.data["code"], "period_closed")
                future = self.complete(method, po, occurred_at="2999-01-01T00:00:00+07:00")
                self.assertEqual(future.status_code, 400, future.data)
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.DELIVERED)

    def test_completion_cannot_precede_the_last_receipt_but_may_share_its_day(self) -> None:
        for method in ("patch", "post"):
            with self.subTest(method=method):
                po, detail = self.unpaid_order()
                detail.received_date = date(2026, 3, 10)
                detail.save(update_fields=["received_date"])

                early = self.complete(method, po, occurred_at="2026-03-09T23:00:00+07:00")
                same_day = self.complete(method, po, occurred_at="2026-03-10T00:00:00+07:00")

                self.assertEqual(early.status_code, 400, early.data)
                self.assertIn("occurred_at", early.data)
                self.assertEqual(same_day.status_code, 200, same_day.data)

    def test_completion_cannot_precede_a_payment_without_a_finance_action(self) -> None:
        po, detail, payable = self.delivered_order()
        payable.payments.all().update(payment_date=date(2026, 3, 10))
        for method in ("patch", "post"):
            with self.subTest(method=method):
                response = self.complete(
                    method,
                    po,
                    occurred_at="2026-03-09T23:00:00+07:00",
                    short_receipts=[{"detail_id": str(detail.pk), "resolution": "LOSS"}],
                )
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("occurred_at", response.data)

    def test_completion_cannot_precede_the_exact_time_of_a_freight_payment(self) -> None:
        po, _ = self.unpaid_order()
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        paid = self.client.post(
            f"/purchase-order/{po.pk}/record-freight-payment/",
            {
                "amount": "10.00",
                "request_id": "freight-before-completion",
                "cash_account_id": str(bank.pk),
                "occurred_at": "2026-03-10T15:00:00+07:00",
            },
            format="json",
        )
        self.assertEqual(paid.status_code, 201, paid.data)

        early = self.complete("patch", po, occurred_at="2026-03-10T14:00:00+07:00")
        exact = self.complete("post", po, occurred_at="2026-03-10T15:00:00+07:00")

        self.assertEqual(early.status_code, 400, early.data)
        self.assertIn("occurred_at", early.data)
        self.assertEqual(exact.status_code, 200, exact.data)

    def test_order_without_a_buyer_still_completes(self) -> None:
        for method in ("patch", "post"):
            with self.subTest(method=method):
                po, _ = self.unpaid_order()
                po.buying_entity = None
                po.save(update_fields=["buying_entity"])

                response = self.complete(method, po)

                self.assertEqual(response.status_code, 200, response.data)

    def test_date_without_completing_is_rejected(self) -> None:
        po, _ = self.unpaid_order()

        response = self.client.patch(
            f"/purchase-order/{po.pk}/",
            {"occurred_at": "2026-03-10T12:00:00+07:00"},
            format="json",
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("occurred_at", response.data)

    def test_another_companys_order_cannot_be_completed(self) -> None:
        foreign = PurchaseOrderFactory(status=PurchaseOrder.POStatus.DELIVERED)
        for method in ("patch", "post"):
            with self.subTest(method=method):
                response = self.complete(method, foreign, occurred_at="2026-03-10T12:00:00+07:00")
                self.assertEqual(response.status_code, 404)

    def test_lines_received_on_different_days_date_their_own_movements(self) -> None:
        po, detail = self.unpaid_order()
        detail.received_qty = 0
        detail.save(update_fields=["received_qty"])
        other = PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=po,
            product_variant=ProductVariantFactory(
                company=self.company, product__company=self.company
            ),
            ordered_qty=10,
            unit_price_base=Decimal("100.00"),
            total_price_base=Decimal("1000.00"),
        )

        self.receive(po, (detail, 4, "2026-03-01"), (other, 6, "2026-03-12"))

        self.assertEqual(
            self.physical_movement(4).occurred_at, datetime(2026, 3, 1, tzinfo=COMPANY_TZ)
        )
        self.assertEqual(
            self.physical_movement(6).occurred_at, datetime(2026, 3, 12, tzinfo=COMPANY_TZ)
        )

    def test_goods_received_on_the_first_count_in_that_month(self) -> None:
        po, detail = self.unpaid_order()

        self.receive(po, (detail, 4, "2026-03-01"))

        march = self.client.get("/stock-movements/closing/", {"month": "2026-03"})
        february = self.client.get("/stock-movements/closing/", {"month": "2026-02"})
        self.assertEqual([row["in_qty"] for row in march.data], [4])
        self.assertEqual(february.data, [])

    def test_lowered_receipt_is_dated_when_it_is_corrected(self) -> None:
        po, detail = self.unpaid_order()
        self.receive(po, (detail, 4, "2026-03-01"))
        before = timezone.now()

        response = self.client.patch(
            f"/purchase-order/{po.pk}/",
            {"order_details": [{"id": str(detail.pk), "received_qty": 3}]},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertGreaterEqual(self.physical_movement(-1).occurred_at, before)

    def test_receipt_lowered_at_completion_is_dated_at_completion(self) -> None:
        po, detail = self.unpaid_order()
        self.receive(po, (detail, 4, "2026-03-01"))
        moment = datetime(2026, 3, 10, 12, tzinfo=COMPANY_TZ)

        response = self.complete(
            "patch",
            po,
            occurred_at=moment.isoformat(),
            order_details=[{"id": str(detail.pk), "received_qty": 3}],
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.physical_movement(-1).occurred_at, moment)

    def assert_still_delivered(self, po: PurchaseOrder) -> None:
        po.refresh_from_db()
        self.assertEqual(po.status, PurchaseOrder.POStatus.DELIVERED)

    def assert_refused_for_date(self, response: Response) -> None:
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("occurred_at", response.data)

    def test_completion_dated_in_a_closed_month_is_refused_while_today_is_open(self) -> None:
        po, _ = self.unpaid_order()
        moment = datetime(2026, 3, 10, 12, tzinfo=COMPANY_TZ)
        self.close_month(moment)

        response = self.complete("patch", po, occurred_at=moment.isoformat())

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "period_closed")
        self.assert_still_delivered(po)

    def test_completion_cannot_precede_a_receipt_made_in_the_same_request(self) -> None:
        po, detail = self.unpaid_order()

        response = self.complete(
            "patch",
            po,
            occurred_at="2026-03-05T12:00:00+07:00",
            order_details=[
                {"id": str(detail.pk), "received_qty": 4, "received_date": "2026-03-12"}
            ],
        )

        self.assert_refused_for_date(response)
        self.assert_still_delivered(po)
        self.assertFalse(StockMovement.objects.filter(company=self.company).exists())

    def test_completion_cannot_precede_an_earlier_receipt_after_a_backdated_top_up(self) -> None:
        po, detail = self.unpaid_order()
        self.receive(po, (detail, 4, "2026-03-12"))
        self.receive(po, (detail, 6, "2026-03-01"))

        response = self.complete("patch", po, occurred_at="2026-03-05T12:00:00+07:00")

        self.assert_refused_for_date(response)
        self.assert_still_delivered(po)

    def test_spread_and_freight_entries_are_dated_at_completion(self) -> None:
        moment = datetime(2026, 3, 10, 12, tzinfo=COMPANY_TZ)
        kinds = PurchaseOrderUpcomingEntry.Kind
        # Sold-out stock turns the spread into a loss and leaves freight as its own adjustment.
        for sold_out, kind, freight_dates in (
            (True, kinds.SHORT_RECEIPT_LOSS, [moment]),
            (False, kinds.GOODS_SPREAD, []),
        ):
            with self.subTest(sold_out=sold_out):
                po, detail, payable = self.delivered_order()
                payable.payments.all().update(payment_date=date(2026, 1, 5))
                self.receive(po, (detail, 5, "2026-03-01"))
                if sold_out:
                    ProductCogs.objects.filter(purchase_order_detail=detail).update(
                        remaining_qty=0, remaining_cost=0
                    )

                response = self.complete(
                    "patch",
                    po,
                    occurred_at=moment.isoformat(),
                    actual_shipping_fee="50.00",
                    short_receipts=[{"detail_id": str(detail.pk), "resolution": "SPREAD"}],
                )

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(
                    list(po.upcoming_entries.values_list("kind", "occurred_at")), [(kind, moment)]
                )
                self.assertEqual(
                    list(
                        PurchaseOrderFreightAdjustment.objects.filter(
                            purchase_order=po
                        ).values_list("occurred_at", flat=True)
                    ),
                    freight_dates,
                )

    def test_completion_cannot_precede_the_exact_time_of_a_goods_payment(self) -> None:
        po, _ = self.unpaid_order()
        po.total_item_amount = Decimal("1000.00")
        po.save(update_fields=["total_item_amount"])
        payable = AccountsPayable.objects.get(purchase_order=po)
        bank = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period="2025-12")
        paid = self.client.post(
            f"/accounts-payable/{payable.pk}/record-payment/",
            {
                "amount": "100.00",
                "payment_date": "2026-03-10",
                "payment_method": "TRANSFER",
                "cash_account_id": str(bank.pk),
                "occurred_at": "2026-03-10T15:00:00+07:00",
                "request_id": "goods-before-completion",
            },
            format="json",
        )
        self.assertEqual(paid.status_code, 201, paid.data)
        self.assertTrue(po.finance_actions.filter(request_id="goods-before-completion").exists())

        early = self.complete("patch", po, occurred_at="2026-03-10T14:59:00+07:00")
        later = self.complete("post", po, occurred_at="2026-03-10T15:01:00+07:00")

        self.assert_refused_for_date(early)
        self.assertEqual(later.status_code, 200, later.data)

    def order_without_a_buyer(self, closed: datetime) -> tuple[PurchaseOrder, PurchaseOrderDetail]:
        """An unpaid order with no buyer, while one of two entities has `closed` shut."""
        po, detail = self.unpaid_order()
        po.buying_entity = None
        po.save(update_fields=["buying_entity"])
        self.close_month(closed, BusinessEntityFactory(company=self.company))
        return po, detail

    def test_receipt_without_a_buyer_refuses_any_entitys_closed_month(self) -> None:
        po, detail = self.order_without_a_buyer(datetime(2026, 3, 10, tzinfo=COMPANY_TZ))

        response = self.client.patch(
            f"/purchase-order/{po.pk}/",
            {
                "order_details": [
                    {"id": str(detail.pk), "received_qty": 4, "received_date": "2026-03-10"}
                ]
            },
            format="json",
        )

        self.assertEqual(response.status_code, 409, response.data)
        detail.refresh_from_db()
        self.assertEqual(detail.received_qty, 2)
        self.assertFalse(StockMovement.objects.filter(company=self.company).exists())
        self.assertFalse(ProductCogs.objects.filter(company=self.company).exists())

    def test_completion_without_a_buyer_refuses_any_entitys_closed_month(self) -> None:
        po, _ = self.order_without_a_buyer(timezone.now())
        for method in ("patch", "post"):
            with self.subTest(method=method):
                response = self.complete(method, po)
                self.assertEqual(response.status_code, 409, response.data)
                self.assert_still_delivered(po)

    def test_receiving_locks_the_buying_entity_before_the_closed_month_check(self) -> None:
        po, detail = self.unpaid_order()

        with CaptureQueriesContext(connection) as queries:
            self.receive(po, (detail, 4, "2026-03-01"))

        statements = [query["sql"] for query in queries.captured_queries]
        lock = next(
            index
            for index, sql in enumerate(statements)
            if f'FROM "{BusinessEntity._meta.db_table}"' in sql and "FOR NO KEY UPDATE" in sql
        )
        check = next(
            index
            for index, sql in enumerate(statements)
            if f'FROM "{PeriodClose._meta.db_table}"' in sql
        )
        self.assertLess(lock, check)

    def test_completion_cannot_precede_an_older_layer_linked_only_by_po_number(self) -> None:
        po, _ = self.unpaid_order()
        po.refresh_from_db()  # a trigger assigns the number on insert
        ProductCogsFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse,
            purchase_order_detail=None,
            reference_number=po.purchase_order_number,
            transaction_date=date(2026, 3, 10),
        )

        response = self.complete("patch", po, occurred_at="2026-03-09T23:00:00+07:00")

        self.assert_refused_for_date(response)
        self.assert_still_delivered(po)

    def test_undated_receipt_lands_on_the_company_day_not_the_utc_day(self) -> None:
        po, detail = self.unpaid_order()

        with patch("django.utils.timezone.now", return_value=datetime(2026, 3, 9, 20, tzinfo=UTC)):
            response = self.client.patch(
                f"/purchase-order/{po.pk}/",
                {"order_details": [{"id": str(detail.pk), "received_qty": 4}]},
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            ProductCogs.objects.get(purchase_order_detail=detail).transaction_date,
            date(2026, 3, 10),
        )
        self.assertEqual(
            self.physical_movement(4).occurred_at, datetime(2026, 3, 10, tzinfo=COMPANY_TZ)
        )
