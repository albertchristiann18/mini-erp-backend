from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError

from apps.finance.models import (
    AccountsReceivable,
    CashAccount,
    PeriodClose,
    RecapCategory,
    RecapTransaction,
    ShopeeIncomeEntry,
)
from apps.finance.services.historical_cogs_service import lookup_shopee_historical_cogs
from apps.finance.services.openings_service import require_openings
from apps.finance.services.period_service import assert_period_open, period_bounds
from apps.finance.services.shopee_income_upload_service import (
    historical_posting,
    income_row_from_payload,
    recap_row,
    release_rows,
    settle_receivable,
)
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.sales.models import SalesOrder
from core.models import Company


@transaction.atomic
def resolve_income_hold(
    company: Company, hold_id: str, reason: str, category: str | None = None
) -> dict[str, str | bool]:
    try:
        reference = ShopeeIncomeEntry.objects.select_related("channel", "business_entity").get(
            company=company, pk=hold_id
        )
    except (
        ShopeeIncomeEntry.DoesNotExist,
        DjangoValidationError,
        ValueError,
        OverflowError,
    ) as error:
        raise NotFound("Income hold not found.") from error
    channel = (
        MarketplaceConnection.objects.select_for_update(of=("self",))
        .select_related("cash_account", "business_entity")
        .get(pk=reference.channel.pk, company=company)
    )
    wallet = (
        CashAccount.objects.select_for_update(of=("self",))
        .select_related("business_entity")
        .filter(pk=channel.cash_account.pk, company=company)
        .first()
        if channel.cash_account
        else None
    )
    entity = BusinessEntity.objects.select_for_update().get(
        pk=reference.business_entity.pk, company=company
    )
    entry = (
        ShopeeIncomeEntry.objects.select_for_update(of=("self",))
        .select_related("business_entity", "channel", "sales_order")
        .get(pk=hold_id, company=company)
    )
    if (
        not channel.is_active
        or channel.platform != "SHOPEE"
        or entry.channel.pk != channel.pk
        or entry.business_entity.pk != entity.pk
        or not wallet
        or not wallet.is_active
        or wallet.business_entity.pk != entity.pk
        or channel.business_entity.pk != entity.pk
    ):
        raise ValidationError({"hold": "The wallet does not match the booked entity."})
    if entry.applied or not entry.hold_details or not reason or not reason.strip():
        raise ValidationError({"hold": "This hold cannot be resolved."})
    allowed = {"price_mismatch", "refund_mismatch", "unknown_column", "unknown_adjustment"}
    if any(hold.get("type") not in allowed for hold in entry.hold_details):
        raise ValidationError({"hold": "This hold cannot be overridden."})
    require_openings(entity)
    assert_period_open(entity, entry.occurred_at)
    order = (
        SalesOrder.objects.select_for_update()
        .filter(
            pk=entry.sales_order.pk if entry.sales_order else None,
            company=company,
            sales_channel=channel,
        )
        .first()
    )
    items = list(order.items.select_related("product_variant", "business_entity")) if order else []
    if not order or {
        item.business_entity.pk if item.business_entity else None for item in items
    } != {entity.pk}:
        raise ValidationError({"hold": "The order does not match the booked entity."})
    try:
        amounts = [(hold["type"], Decimal(hold["amount"])) for hold in entry.hold_details]
        if any(not amount.is_finite() for _, amount in amounts):
            raise ValueError
    except (KeyError, TypeError, InvalidOperation, ValueError) as error:
        raise ValidationError(
            {"hold": f"Invalid amount for hold {entry.pk} on channel {channel.pk}."}
        ) from error
    rows: list[RecapTransaction | None]
    if entry.source_key.startswith("adjustment:"):
        if (
            len(amounts) != 1
            or amounts[0][0] != "unknown_adjustment"
            or category
            not in {
                RecapCategory.SALES,
                RecapCategory.MARKETPLACE_FEE,
                RecapCategory.TAX,
                RecapCategory.OPERATIONAL,
                RecapCategory.MARKETING,
                RecapCategory.OTHERS,
            }
        ):
            raise ValidationError({"category": "Choose a supported category."})
        assert category is not None
        rows = [recap_row(entry, wallet, category, reason.strip()[:255], amounts[0][1])]
    else:
        if order.status == SalesOrder.OrderStatus.CANCELLED or not order.confirmed_date:
            raise ValidationError({"hold": "This hold cannot be resolved."})
        if any(kind == "unknown_adjustment" for kind, _ in amounts):
            raise ValidationError({"hold": "This hold cannot be overridden."})
        receivable = (
            AccountsReceivable.objects.select_for_update()
            .filter(company=company, sales_order=order)
            .first()
        )
        if receivable and receivable.status != AccountsReceivable.SettlementStatus.PENDING:
            raise ValidationError({"hold": "A pending receivable is required."})
        opening = PeriodClose.objects.get(business_entity=entity, is_opening=True)
        opening_end = period_bounds(company, opening.period)[1]
        historical = order.confirmed_date <= opening_end
        if historical:
            result = lookup_shopee_historical_cogs(
                company,
                entity,
                order.marketplace_order_number,
                order.shopee_paid_date,
                [item.product_variant.sku_variant_code for item in items],
            )
            verified, amount = historical_posting(items, result)
            if not verified:
                raise ValidationError({"hold": "A verified historical receivable is required."})
            entry.historical_cogs = amount
        if receivable is None:
            if not historical:
                raise ValidationError({"hold": "A verified historical receivable is required."})
            receivable = AccountsReceivable(
                company=company, sales_order=order, expected_amount=order.subtotal
            )
        payload = entry.payload
        try:
            row = income_row_from_payload(payload)
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ValidationError(
                {"hold": f"Invalid income payload for hold {entry.pk} on channel {channel.pk}."}
            ) from error
        correction = sum((amount for _, amount in amounts), Decimal(0))
        rows = list(release_rows(entry, wallet, row, correction=correction))
        rows.extend(
            recap_row(
                entry,
                wallet,
                RecapCategory.MARKETPLACE_FEE if kind == "unknown_column" else RecapCategory.SALES,
                kind,
                amount,
            )
            for kind, amount in amounts
        )
        settle_receivable(receivable, row)
        if receivable._state.adding:
            receivable.save()
        else:
            receivable.save(
                update_fields=[
                    "status",
                    "settled_amount",
                    "settlement_date",
                    "marketplace_settlement_id",
                ]
            )
    RecapTransaction.objects.bulk_create([item for item in rows if item is not None])
    entry.applied = True
    entry.hold_details = []
    entry.resolution_reason = reason.strip()
    entry.save(update_fields=["applied", "hold_details", "resolution_reason", "historical_cogs"])
    return {"id": str(entry.pk), "resolved": True}
