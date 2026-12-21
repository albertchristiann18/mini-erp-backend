from datetime import datetime

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.finance.models import AccountsReceivable, RecapCategory, RecapTransaction
from apps.finance.selectors import get_company_cash_account
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.period_service import COMPANY_TZ, assert_period_open
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.sales.models import SalesOrder, SalesReturn


@transaction.atomic
def record_manual_payment(order: SalesOrder, cash_account_id: str, paid_at: datetime) -> SalesOrder:
    order = SalesOrder.objects.select_for_update().get(pk=order.pk, company=order.company)
    channel = order.sales_channel
    if (
        order.source_platform != SalesOrder.SourcePlatform.MANUAL
        or order.status != SalesOrder.OrderStatus.DELIVERED
        or not order.confirmed_date
        or channel is None
        or channel.platform != "MANUAL"
        or channel.company != order.company
    ):
        raise ValidationError({"order": "A confirmed, delivered manual order is required."})
    if paid_at < order.confirmed_date or paid_at > timezone.now():
        raise ValidationError({"paid_at": "Payment must be between confirmation and now."})
    entity = BusinessEntity.objects.select_for_update().get(
        pk=channel.business_entity.pk, company=order.company
    )
    booked = set(order.items.values_list("company_id", "business_entity_id"))
    if booked != {(order.company.pk, entity.pk)}:
        raise ValidationError({"order": "Order lines must belong to the channel entity."})
    assert_period_open(entity, paid_at)
    account = get_company_cash_account(order.company, cash_account_id, lock=True)
    if (
        account.business_entity != entity
        or not account.is_active
        or MarketplaceConnection.objects.filter(
            cash_account=account, platform__in=("SHOPEE", "TIKTOK")
        ).exists()
    ):
        raise ValidationError({"cash_account_id": "Use an active bank account of the entity."})
    service = AccountsPayableService()
    receivable = service.create_receivable_from_so(order)
    receivable = AccountsReceivable.objects.select_for_update().get(pk=receivable.pk)
    if receivable.status == AccountsReceivable.SettlementStatus.SETTLED:
        raise ValidationError({"order": "This order is already paid."})
    refunds = sum(
        (
            returned.refund_amount
            for returned in order.returns.filter(
                company=order.company,
                refund_date__lte=paid_at,
                status__in=(SalesReturn.ReturnStatus.APPROVED, SalesReturn.ReturnStatus.RECEIVED),
            )
        ),
        start=0,
    )
    amount = receivable.expected_amount - refunds
    if amount <= 0:
        raise ValidationError({"order": "Payment amount must be positive."})
    service.settle_receivable(
        receivable,
        {
            "settled_amount": amount,
            "settlement_date": paid_at.astimezone(COMPANY_TZ).date(),
        },
    )
    RecapTransaction.objects.create(
        company=order.company,
        cash_account=account,
        occurred_at=paid_at,
        category=RecapCategory.SALES,
        direction=RecapTransaction.Direction.IN,
        amount=amount,
        is_system=True,
        label=order.order_number,
    )
    order.status = SalesOrder.OrderStatus.COMPLETED
    order.completed_date = paid_at
    order.save(update_fields=["status", "completed_date"])
    return order
