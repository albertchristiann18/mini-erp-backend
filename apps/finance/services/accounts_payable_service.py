from hashlib import sha256
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import QuerySet, Sum
from django.utils import timezone
from django_ulid.models import ULIDField
from PIL import Image
from rest_framework import exceptions

from apps.finance.models import (
    AccountsPayable,
    AccountsReceivable,
    PaymentRecord,
    PurchaseOrderFinanceAction,
    RecapCategory,
    RecapTransaction,
)
from apps.finance.services.openings_service import ZERO
from apps.finance.services.period_service import COMPANY_TZ, action_time
from apps.finance.services.purchase_order_finance_service import (
    lock_open_purchase_order_period,
    lock_payment_purchase_orders,
    lock_purchase_order,
    purchase_order_cash_account,
    record_goods_payment_entries,
    record_purchase_order_cash,
    start_po_finance_action,
    validate_selected_credits,
)
from apps.purchasing.models import PurchaseOrder
from apps.sales.models import SalesOrder
from core.utils import is_valid_pdf


def _payment_proof_digest(proof: UploadedFile) -> str:
    if (proof.size or 0) > 2 * 1024 * 1024:
        raise exceptions.ValidationError({"proof_file": "The file must be 2 MB or smaller."})
    if proof.read(4) == b"%PDF":
        extension = "pdf"
        valid_pdf, _ = is_valid_pdf(proof)
        if not valid_pdf:
            raise exceptions.ValidationError({"proof_file": "Upload a valid PDF file."})
    else:
        proof.seek(0)
        try:
            with Image.open(proof, formats=["JPEG", "PNG"]) as image:
                extension = "jpg" if image.format == "JPEG" else "png"
                image.verify()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
            raise exceptions.ValidationError(
                {"proof_file": "Upload a PDF, JPEG, or PNG file."}
            ) from error
    proof.seek(0)
    digest = sha256(proof.read()).hexdigest()
    proof.seek(0)
    proof.name = f"{uuid4().hex}.{extension}"
    return digest


def payable_status(payable: AccountsPayable) -> str:
    if not payable.paid_amount:
        return AccountsPayable.PaymentStatus.UNPAID
    if payable.paid_amount >= payable.total_amount:
        return AccountsPayable.PaymentStatus.PAID
    return AccountsPayable.PaymentStatus.PARTIAL


class AccountsPayableService:
    @transaction.atomic
    def create_payable_from_po(self, po: PurchaseOrder) -> AccountsPayable:
        """Create AccountsPayable from a PurchaseOrder when PO transitions to ORDERED."""
        ap, _ = AccountsPayable.objects.get_or_create(
            purchase_order=po,
            defaults={
                "company": po.company,
                "total_amount": po.total_order_amount or 0,
                "excludes_shipping_freight": True,
            },
        )
        return ap

    @transaction.atomic
    def record_payment(self, payable: AccountsPayable, data: dict) -> PaymentRecord:
        """
        Record a payment against an AP.
        Raises ValidationError if amount > remaining_amount.
        """
        if "request_id" not in data:
            if proof := data.get("proof_file"):
                _payment_proof_digest(proof)
            lock_purchase_order(payable.purchase_order)
            payable = AccountsPayable.objects.select_for_update().get(id=payable.id)
            return self._post_payment(payable, data)

        payload = data.copy()
        if proof := data.get("proof_file"):
            payload["proof_file"] = _payment_proof_digest(proof)
        try:
            credits = sorted(
                (
                    {**credit, "source_po_id": str(ULIDField().to_python(credit["source_po_id"]))}
                    for credit in data.get("supplier_credits", [])
                ),
                key=lambda credit: credit["source_po_id"],
            )
        except ValueError as error:
            raise exceptions.NotFound("Supplier credit purchase order not found.") from error
        po = payable.purchase_order
        if po.company != payable.company:
            raise exceptions.NotFound("Purchase order not found.")
        locked = lock_payment_purchase_orders(po, [credit["source_po_id"] for credit in credits])
        po = locked[str(po.pk)]
        payable = AccountsPayable.objects.select_for_update().get(id=payable.id)
        occurred_at = data["occurred_at"]
        action, created = start_po_finance_action(
            po,
            PurchaseOrderFinanceAction.Kind.GOODS_PAYMENT,
            {**payload, "supplier_credits": credits},
            occurred_at,
        )
        if not created:
            assert action.payment is not None
            return action.payment

        if not payable.excludes_shipping_freight and po.total_item_amount is not None:
            paid = PaymentRecord.objects.filter(
                company=po.company, accounts_payable=payable
            ).aggregate(total=Sum("amount", default=ZERO))["total"]
            if data["amount"] > max(ZERO, po.total_item_amount - paid):
                raise exceptions.ValidationError(
                    {"amount": "Payment exceeds remaining goods amount."}
                )

        action_time(occurred_at, timezone.now())
        if occurred_at.astimezone(COMPANY_TZ).date() != data["payment_date"]:
            raise exceptions.ValidationError(
                {"payment_date": "Payment date must match the WIB date."}
            )
        cash_amount = data["amount"] - sum((credit["amount"] for credit in credits), ZERO)
        if cash_amount < ZERO:
            raise exceptions.ValidationError(
                {"supplier_credits": "Credit exceeds the payment amount."}
            )
        if cash_amount and ("cash_account_id" not in data or "payment_method" not in data):
            raise exceptions.ValidationError(
                {
                    field: "This field is required for a cash payment."
                    for field in ("cash_account_id", "payment_method")
                    if field not in data
                }
            )
        entity = lock_open_purchase_order_period(po, occurred_at)
        account = (
            purchase_order_cash_account(po, data["cash_account_id"], entity)
            if "cash_account_id" in data
            else None
        )
        validate_selected_credits(po, credits, occurred_at)
        payment = self._post_payment(payable, data)
        action.payment = payment
        action.save(update_fields=["payment"])
        if cash_amount and account is not None:
            record_purchase_order_cash(
                action,
                account,
                category=RecapCategory.ORDER,
                direction=RecapTransaction.Direction.OUT,
                label=f"Order {po.purchase_order_number}",
                amount=cash_amount,
            )
        record_goods_payment_entries(action, cash_amount, credits)
        return payment

    @staticmethod
    def _post_payment(payable: AccountsPayable, data: dict) -> PaymentRecord:
        amount = data["amount"]
        if amount > payable.remaining_amount:
            raise ValidationError(
                {
                    "amount": f"Payment amount {amount} exceeds remaining amount {payable.remaining_amount}."
                }
            )

        payment = PaymentRecord.objects.create(
            company=payable.company,
            accounts_payable=payable,
            amount=amount,
            payment_date=data["payment_date"],
            payment_method=data.get("payment_method", ""),
            reference_number=data.get("reference_number", ""),
            proof_file=data.get("proof_file"),
            note=data.get("note", ""),
        )

        payable.paid_amount += amount
        payable.status = payable_status(payable)
        payable.save()

        return payment

    def get_outstanding(self, company_id: str) -> QuerySet[AccountsPayable]:
        """Return queryset of UNPAID and PARTIAL AP records for a company."""
        return AccountsPayable.objects.filter(
            company_id=company_id,
            status__in=[
                AccountsPayable.PaymentStatus.UNPAID,
                AccountsPayable.PaymentStatus.PARTIAL,
            ],
        )

    @transaction.atomic
    def create_receivable_from_so(self, so: SalesOrder) -> AccountsReceivable:
        """Create AccountsReceivable from a SalesOrder when SO transitions to COMPLETED."""
        ar, _ = AccountsReceivable.objects.get_or_create(
            sales_order=so,
            defaults={
                "company": so.company,
                "expected_amount": so.net_revenue,
            },
        )
        return ar

    @transaction.atomic
    def settle_receivable(self, receivable: AccountsReceivable, data: dict) -> AccountsReceivable:
        """Mark AR as settled."""
        receivable = AccountsReceivable.objects.select_for_update().get(id=receivable.id)
        receivable.settled_amount = data["settled_amount"]
        receivable.settlement_date = data["settlement_date"]
        receivable.marketplace_settlement_id = data.get("marketplace_settlement_id", "")
        receivable.status = AccountsReceivable.SettlementStatus.SETTLED
        receivable.save()
        return receivable
