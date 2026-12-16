from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db.models import Sum, TextChoices
from django_ulid.models import ULIDField
from rest_framework.exceptions import NotFound, ValidationError

from apps.finance.models import PaymentRecord, PurchaseOrderUpcomingEntry
from apps.inventory.services.inventory_service import allocate_largest_remainder
from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail, Supplier

ZERO = Decimal("0.00")


class ReceiptResolution(TextChoices):
    SPREAD = "SPREAD", "Spread"
    CREDIT = "CREDIT", "Credit"
    LOSS = "LOSS", "Loss"


@dataclass(frozen=True)
class ReceiptBalance:
    detail: PurchaseOrderDetail
    received_qty: int
    unit_value: Decimal
    paid: Decimal
    refunded: Decimal

    @property
    def net_paid(self) -> Decimal:
        return self.paid - self.refunded

    @property
    def shortfall(self) -> Decimal:
        return max(ZERO, self.net_paid - self.received_qty * self.unit_value)


@dataclass(frozen=True)
class CompletionDecision:
    balance: ReceiptBalance
    resolution: str
    credit_amount: Decimal = ZERO


def _receipt_detail_id(value: str | None, details: dict[str, Any]) -> str:
    try:
        detail_id = str(ULIDField().to_python(value))
    except ValueError as error:
        raise NotFound("Purchase order detail not found.") from error
    if detail_id not in details:
        raise NotFound("Purchase order detail not found.")
    return detail_id


def receipt_balances(
    po: PurchaseOrder,
    proposed: list[dict[str, Any]],
    *,
    has_discount: bool | None = None,
) -> dict[str, ReceiptBalance]:
    details = {
        str(detail.pk): detail
        for detail in po.order_details.filter(company=po.company).order_by("id")
    }
    quantities: dict[str, int] = {}
    for item in proposed:
        if "received_qty" not in item:
            continue
        detail_id = _receipt_detail_id(item.get("id"), details)
        if detail_id in quantities:
            raise ValidationError(
                {"order_details": "A receipt quantity can only be supplied once."}
            )
        quantities[detail_id] = item["received_qty"]

    discounted = po.has_discount if has_discount is None else has_discount
    unit_values = {
        detail_id: (
            detail.discounted_unit_price_base
            if discounted and detail.discounted_unit_price_base is not None
            else detail.unit_price_base or ZERO
        )
        for detail_id, detail in details.items()
    }
    ordered_values = {
        detail_id: unit_values[detail_id] * detail.ordered_qty
        for detail_id, detail in details.items()
    }
    paid = PaymentRecord.objects.filter(
        company=po.company,
        accounts_payable__purchase_order=po,
        accounts_payable__company=po.company,
    ).aggregate(total=Sum("amount", default=ZERO))["total"]
    total_paid = min(paid, sum(ordered_values.values(), ZERO))
    shares = allocate_largest_remainder(int(total_paid.scaleb(2)), list(ordered_values.values()))
    allocation = {detail_id: Decimal(share).scaleb(-2) for detail_id, share in zip(details, shares)}

    refunds = {
        str(row["detail_id"]): -row["total"]
        for row in PurchaseOrderUpcomingEntry.objects.filter(
            company=po.company,
            purchase_order=po,
            kind=PurchaseOrderUpcomingEntry.Kind.SUPPLIER_REFUND,
        )
        .values("detail_id")
        .annotate(total=Sum("amount"))
    }
    return {
        detail_id: ReceiptBalance(
            detail,
            quantities.get(detail_id, detail.received_qty),
            unit_values[detail_id],
            allocation[detail_id],
            refunds.get(detail_id, ZERO),
        )
        for detail_id, detail in details.items()
    }


def preview_short_receipts(
    po: PurchaseOrder, proposed: list[dict[str, Any]]
) -> list[dict[str, str]]:
    return [
        {"detail_id": detail_id, "shortfall_amount": f"{balance.shortfall:.2f}"}
        for detail_id, balance in receipt_balances(po, proposed).items()
        if balance.shortfall > ZERO
    ]


def completion_decisions(
    po: PurchaseOrder,
    proposed: list[dict[str, Any]],
    selections: list[dict[str, Any]],
    has_discount: bool,
    supplier: Supplier | None,
) -> list[CompletionDecision]:
    balances = receipt_balances(po, proposed, has_discount=has_discount)
    shortfalls = {detail_id for detail_id, balance in balances.items() if balance.shortfall > ZERO}
    decisions = {}
    for selection in selections:
        detail_id = _receipt_detail_id(selection["detail_id"], balances)
        if detail_id not in shortfalls or detail_id in decisions:
            raise ValidationError(
                {"short_receipts": "Choose one resolution for each item with a paid shortfall."}
            )
        resolution = selection["resolution"]
        credit = selection.get("credit_amount")
        if resolution not in ReceiptResolution.values or (
            resolution == ReceiptResolution.CREDIT
        ) != (credit is not None):
            raise ValidationError(
                {"short_receipts": "Only a credit resolution needs a credit amount."}
            )
        if resolution == ReceiptResolution.CREDIT:
            if supplier is None:
                raise ValidationError(
                    {"short_receipts": "Assign a supplier before confirming credit."}
                )
            if supplier.company != po.company:
                raise NotFound("Supplier not found.")
            if po.supplier is not None and po.supplier != supplier:
                raise ValidationError(
                    {"supplier_id": "Keep the existing supplier when confirming credit."}
                )
        decisions[detail_id] = CompletionDecision(balances[detail_id], resolution, credit or ZERO)

    if decisions.keys() != shortfalls:
        raise ValidationError(
            {"short_receipts": "Choose one resolution for each item with a paid shortfall."}
        )
    for detail_id, balance in balances.items():
        if balance.received_qty > balance.detail.ordered_qty and balance.net_paid > ZERO:
            decisions[detail_id] = CompletionDecision(balance, ReceiptResolution.SPREAD)
    return list(decisions.values())


def post_completion_entries(
    po: PurchaseOrder,
    decisions: list[CompletionDecision],
    capitalized: dict[str, Decimal],
    occurred_at: datetime,
) -> None:
    entries = []
    kinds = PurchaseOrderUpcomingEntry.Kind
    for decision in decisions:
        balance = decision.balance
        kind = kinds.SHORT_RECEIPT_LOSS
        amount = -balance.shortfall
        credit = ZERO
        if decision.resolution == ReceiptResolution.CREDIT:
            credit = decision.credit_amount
            kind = kinds.CREDIT_CONFIRMED
            amount = max(ZERO, credit - balance.shortfall)
            if credit < balance.shortfall:
                entries.append(
                    PurchaseOrderUpcomingEntry(
                        company=po.company,
                        purchase_order=po,
                        detail=balance.detail,
                        kind=kinds.SHORT_RECEIPT_LOSS,
                        amount=credit - balance.shortfall,
                        occurred_at=occurred_at,
                    )
                )
        elif (
            decision.resolution == ReceiptResolution.SPREAD
            and str(balance.detail.pk) in capitalized
        ):
            kind = kinds.GOODS_SPREAD
            amount = -capitalized[str(balance.detail.pk)]
        if amount or credit:
            entries.append(
                PurchaseOrderUpcomingEntry(
                    company=po.company,
                    purchase_order=po,
                    detail=balance.detail,
                    kind=kind,
                    amount=amount,
                    credit_delta=credit,
                    occurred_at=occurred_at,
                )
            )
    if entries:
        PurchaseOrderUpcomingEntry.objects.bulk_create(entries)
