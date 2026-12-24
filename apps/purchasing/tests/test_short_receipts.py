from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import exceptions
from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductVariantFactory
from apps.finance.models import AccountsPayable, PurchaseOrderUpcomingEntry
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.period_service import COMPANY_TZ, period_for
from apps.finance.services.purchase_order_finance_service import record_freight_payment
from apps.finance.services.report_service import ReportService
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    CashAccountFactory,
    PaymentRecordFactory,
    PeriodCloseFactory,
)
from apps.inventory.models import ProductCogs, StockMovement
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail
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
        cash_flow = ReportService().cash_flow_statement(
            str(self.company.pk), now.date(), now.date()
        )
        self.assertEqual(cash_flow["operating"]["cash_out_purchases"], Decimal("50.00"))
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
