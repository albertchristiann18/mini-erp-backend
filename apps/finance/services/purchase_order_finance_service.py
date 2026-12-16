import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db import DatabaseError, transaction
from django.db.models import Q, QuerySet, Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.finance.models import (
    CashAccount,
    PurchaseOrderFinanceAction,
    PurchaseOrderUpcomingEntry,
    RecapCategory,
    RecapTransaction,
)
from apps.finance.selectors import get_company_cash_account
from apps.finance.services.openings_service import ZERO
from apps.finance.services.period_service import assert_period_open
from apps.marketplace.models import BusinessEntity
from apps.purchasing.models import PurchaseOrder
from core.selectors import get_or_not_found


class FinanceRequestConflict(APIException):
    status_code = 409

    def __init__(self) -> None:
        super().__init__({"code": "request_id_conflict"})


def lock_purchase_order(po: PurchaseOrder) -> PurchaseOrder:
    return PurchaseOrder.objects.select_for_update().get(pk=po.pk, company=po.company)


def lock_payment_purchase_orders(
    po: PurchaseOrder, source_ids: list[str]
) -> dict[str, PurchaseOrder]:
    po_ids = {str(po.pk), *source_ids}
    orders = {
        str(order.pk): order
        for order in PurchaseOrder.objects.select_for_update()
        .filter(company=po.company, id__in=po_ids)
        .order_by("id")
    }
    if po_ids != orders.keys():
        raise NotFound("Supplier credit purchase order not found.")
    return orders


def start_po_finance_action(
    po: PurchaseOrder, kind: str, data: dict[str, Any], occurred_at: datetime
) -> tuple[PurchaseOrderFinanceAction, bool]:
    payload = {key: value for key, value in data.items() if key != "request_id"}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    action, created = PurchaseOrderFinanceAction.objects.get_or_create(
        company=po.company,
        request_id=data["request_id"],
        defaults={
            "purchase_order": po,
            "kind": kind,
            "payload_hash": digest,
            "occurred_at": occurred_at,
            "amount": data["amount"],
        },
    )
    if not created and (
        getattr(action, "purchase_order_id") != po.pk
        or action.kind != kind
        or action.payload_hash != digest
    ):
        raise FinanceRequestConflict()
    return action, created


def lock_open_purchase_order_period(po: PurchaseOrder, occurred_at: datetime) -> BusinessEntity:
    entity_id = getattr(po, "buying_entity_id")
    if entity_id is None:
        raise ValidationError(
            {"buying_entity": "Assign a buying entity before posting finance actions."}
        )
    entity = get_or_not_found(
        BusinessEntity.objects.select_for_update(),
        "Buying entity not found.",
        company=po.company,
        pk=entity_id,
    )
    assert_period_open(entity, occurred_at)
    return entity


def purchase_order_cash_account(
    po: PurchaseOrder, account_id: str, entity: BusinessEntity
) -> CashAccount:
    account = get_company_cash_account(po.company, account_id, lock=True)
    if account.business_entity != entity or not account.is_active:
        raise ValidationError(
            {"cash_account_id": "Use an active cash account of the buying entity."}
        )
    return account


def record_purchase_order_cash(
    action: PurchaseOrderFinanceAction,
    account: CashAccount,
    *,
    category: str,
    direction: str,
    label: str,
    amount: Decimal,
) -> None:
    try:
        action.recap = RecapTransaction.objects.create(
            company=action.company,
            cash_account=account,
            occurred_at=action.occurred_at,
            category=category,
            label=label,
            direction=direction,
            amount=amount,
            is_system=True,
        )
        action.save(update_fields=["recap"])
    except DatabaseError as error:
        raise DatabaseError(
            f"Cannot save recap for finance action {action.pk}, cash account {account.pk}."
        ) from error


@transaction.atomic
def record_freight_payment(po: PurchaseOrder, data: dict[str, Any]) -> PurchaseOrderFinanceAction:
    try:
        po = lock_purchase_order(po)
        action, created = start_po_finance_action(
            po, PurchaseOrderFinanceAction.Kind.FREIGHT_PAYMENT, data, data["occurred_at"]
        )
        if not created:
            return action
        if po.status != PurchaseOrder.POStatus.DELIVERED:
            raise ValidationError(
                {"status": "Freight payment requires a delivered purchase order."}
            )
        entity = lock_open_purchase_order_period(po, action.occurred_at)
        account = purchase_order_cash_account(po, data["cash_account_id"], entity)
        record_purchase_order_cash(
            action,
            account,
            category=RecapCategory.SHIPPING,
            direction=RecapTransaction.Direction.OUT,
            label=f"Freight {po.purchase_order_number}",
            amount=action.amount,
        )
        PurchaseOrderUpcomingEntry.objects.create(
            company=po.company,
            purchase_order=po,
            action=action,
            kind=PurchaseOrderFinanceAction.Kind.FREIGHT_PAYMENT,
            occurred_at=action.occurred_at,
            amount=action.amount,
        )
        return action
    except DatabaseError as error:
        raise DatabaseError(f"Cannot record freight payment for purchase order {po.pk}.") from error


@transaction.atomic
def record_supplier_refund(po: PurchaseOrder, data: dict[str, Any]) -> PurchaseOrderFinanceAction:
    from apps.purchasing.services.short_receipt_service import receipt_balances

    po = lock_purchase_order(po)
    action, created = start_po_finance_action(
        po, PurchaseOrderFinanceAction.Kind.SUPPLIER_REFUND, data, data["occurred_at"]
    )
    if not created:
        return action
    detail = get_or_not_found(
        po.order_details.all(),
        "Purchase order detail not found.",
        pk=data["detail_id"],
        company=po.company,
    )
    if po.status not in {
        PurchaseOrder.POStatus.ORDERED,
        PurchaseOrder.POStatus.SHIPPED,
        PurchaseOrder.POStatus.DELIVERED,
    }:
        raise ValidationError({"detail_id": "Supplier refunds are recorded before completion."})
    entity = lock_open_purchase_order_period(po, action.occurred_at)
    account = purchase_order_cash_account(po, data["cash_account_id"], entity)
    if action.amount > receipt_balances(po, [])[str(detail.pk)].net_paid:
        raise ValidationError({"amount": "Refund exceeds the amount paid for this item."})
    record_purchase_order_cash(
        action,
        account,
        category=RecapCategory.ORDER,
        direction=RecapTransaction.Direction.IN,
        label=f"Refund {po.purchase_order_number}",
        amount=action.amount,
    )
    PurchaseOrderUpcomingEntry.objects.create(
        company=po.company,
        purchase_order=po,
        detail=detail,
        action=action,
        kind=PurchaseOrderUpcomingEntry.Kind.SUPPLIER_REFUND,
        occurred_at=action.occurred_at,
        amount=-action.amount,
    )
    return action


def _credit_sources(po: PurchaseOrder) -> QuerySet[PurchaseOrder]:
    return (
        PurchaseOrder.objects.filter(
            company=po.company,
            status=PurchaseOrder.POStatus.COMPLETED,
            supplier=po.supplier,
            supplier__company=po.company,
            buying_entity=po.buying_entity,
            buying_entity__company=po.company,
        )
        .filter(Q(cdate__lt=po.cdate) | Q(cdate=po.cdate, pk__lt=po.pk))
        .order_by("cdate", "pk")
    )


def available_supplier_credits(po: PurchaseOrder) -> list[dict[str, str]]:
    return [
        {
            "source_po_id": str(source["pk"]),
            "source_po_number": source["purchase_order_number"],
            "available_amount": f"{source['available']:.2f}",
        }
        for source in _credit_sources(po)
        .values("pk", "purchase_order_number")
        .annotate(available=Sum("upcoming_entries__credit_delta", default=ZERO))
        .filter(available__gt=0)
    ]


def _available_credit(po_ids: list[str], occurred_at: datetime) -> dict[str, Decimal]:
    return {
        str(row["purchase_order_id"]): min(row["current"], row["when_applied"])
        for row in PurchaseOrderUpcomingEntry.objects.filter(purchase_order_id__in=po_ids)
        .values("purchase_order_id")
        .annotate(
            current=Sum("credit_delta", default=ZERO),
            when_applied=Sum("credit_delta", filter=Q(occurred_at__lte=occurred_at), default=ZERO),
        )
    }


def validate_selected_credits(
    po: PurchaseOrder, credits: list[dict[str, Any]], occurred_at: datetime
) -> None:
    if not credits:
        return
    source_ids = [credit["source_po_id"] for credit in credits]
    if len(source_ids) != len(set(source_ids)):
        raise ValidationError({"supplier_credits": "Select each source purchase order once."})
    eligible = {
        str(pk) for pk in _credit_sources(po).filter(pk__in=source_ids).values_list("pk", flat=True)
    }
    if eligible != set(source_ids):
        raise ValidationError(
            {"supplier_credits": "Select earlier credits from the same supplier and buying entity."}
        )
    available = _available_credit(source_ids, occurred_at)
    if any(credit["amount"] > available.get(credit["source_po_id"], ZERO) for credit in credits):
        raise ValidationError({"supplier_credits": "Selected amount exceeds available credit."})


def record_goods_payment_entries(
    action: PurchaseOrderFinanceAction, cash_amount: Decimal, credits: list[dict[str, Any]]
) -> None:
    kind = PurchaseOrderUpcomingEntry.Kind
    common = {
        "company": action.company,
        "action": action,
        "occurred_at": action.occurred_at,
    }
    entries = []
    if cash_amount:
        entries.append(
            PurchaseOrderUpcomingEntry(
                purchase_order=action.purchase_order,
                amount=cash_amount,
                kind=kind.GOODS_PAYMENT,
                **common,
            )
        )
    for credit in credits:
        amount = credit["amount"]
        entries.extend(
            [
                PurchaseOrderUpcomingEntry(
                    purchase_order_id=credit["source_po_id"],
                    amount=-amount,
                    credit_delta=-amount,
                    kind=kind.CREDIT_OUT,
                    **common,
                ),
                PurchaseOrderUpcomingEntry(
                    purchase_order=action.purchase_order,
                    amount=amount,
                    kind=kind.CREDIT_IN,
                    **common,
                ),
            ]
        )
    PurchaseOrderUpcomingEntry.objects.bulk_create(entries)


@transaction.atomic
def write_off_supplier_credit(
    po: PurchaseOrder, data: dict[str, Any]
) -> PurchaseOrderFinanceAction:
    po = lock_purchase_order(po)
    action, created = start_po_finance_action(
        po, PurchaseOrderFinanceAction.Kind.CREDIT_WRITE_OFF, data, timezone.now()
    )
    if not created:
        return action
    lock_open_purchase_order_period(po, action.occurred_at)
    po_id = str(po.pk)
    if action.amount > _available_credit([po_id], action.occurred_at).get(po_id, ZERO):
        raise ValidationError({"amount": "Write-off exceeds available supplier credit."})
    PurchaseOrderUpcomingEntry.objects.create(
        company=po.company,
        purchase_order=po,
        action=action,
        kind=PurchaseOrderUpcomingEntry.Kind.CREDIT_WRITE_OFF,
        occurred_at=action.occurred_at,
        amount=-action.amount,
        credit_delta=-action.amount,
    )
    return action
