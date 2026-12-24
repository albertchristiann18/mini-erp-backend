from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import QuerySet

from apps.finance.models import (
    CashAccount,
    PeriodClose,
    PeriodCloseBalance,
    RecapCategory,
    RecapTransaction,
)
from apps.finance.services.period_service import (
    COMPANY_TZ,
    assert_period_open,
    period_bounds,
    period_for,
)
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from core.models import Company

GO_LIVE_WALLET_LABEL = "Go-live wallet Sales"


@transaction.atomic
def import_go_live_wallet_sale(
    company: Company, entity: BusinessEntity, channel: MarketplaceConnection, amount: Decimal
) -> tuple[RecapTransaction, bool]:
    locked_channel = (
        MarketplaceConnection.objects.select_for_update()
        .filter(pk=channel.pk, company=company, business_entity=entity)
        .first()
    )
    if locked_channel is None:
        raise ValueError("An active marketplace channel and same-entity wallet are required")
    channel = locked_channel
    wallet = (
        CashAccount.objects.select_for_update(no_key=True)
        .filter(pk=getattr(channel, "cash_account_id"), company=company, business_entity=entity)
        .first()
    )
    entity = BusinessEntity.objects.select_for_update().get(pk=entity.pk, company=company)
    if (
        getattr(channel, "company_id") != company.pk
        or getattr(channel, "business_entity_id") != entity.pk
        or not channel.is_active
        or channel.platform not in ("SHOPEE", "TIKTOK")
        or wallet is None
        or not wallet.is_active
        or getattr(wallet, "company_id") != company.pk
        or getattr(wallet, "business_entity_id") != entity.pk
    ):
        raise ValueError("An active marketplace channel and same-entity wallet are required")
    if (
        not isinstance(amount, Decimal)
        or not amount.is_finite()
        or amount <= 0
        or amount > Decimal("9999999999999999.99")
        or amount != amount.quantize(Decimal("0.01"))
    ):
        raise ValueError("Amount must be positive exact money with at most two decimal places")

    existing = RecapTransaction.objects.filter(
        company=company, cash_account__business_entity=entity, go_live_sales_channel__isnull=False
    ).first()
    if existing:
        if (
            getattr(existing, "go_live_sales_channel_id") == channel.pk
            and getattr(existing, "cash_account_id") == wallet.pk
            and existing.amount == amount
        ):
            return existing, False
        raise ValueError("A different go-live wallet sale already exists for this entity")

    opening = PeriodClose.objects.filter(
        company=company, business_entity=entity, is_opening=True
    ).first()
    if opening is None:
        raise ValueError("The entity must have opening balances")
    balance = (
        PeriodCloseBalance.objects.select_for_update()
        .filter(company=company, period_close=opening, cash_account=wallet)
        .first()
    )
    if balance is None or balance.amount != 0:
        raise ValueError("The wallet opening balance must exist and be zero")

    cutoff = period_bounds(company, opening.period)[1]
    earliest = cutoff + timedelta(microseconds=1)
    next_day = datetime.combine(cutoff.date() + timedelta(days=1), time.min, tzinfo=COMPANY_TZ)
    first_end = period_bounds(company, period_for(company, earliest))[1]
    occurred_at = next_day if next_day <= first_end else earliest
    assert_period_open(entity, occurred_at)
    row = RecapTransaction.objects.create(
        company=company,
        cash_account=wallet,
        occurred_at=occurred_at,
        category=RecapCategory.SALES,
        label=GO_LIVE_WALLET_LABEL,
        direction=RecapTransaction.Direction.IN,
        amount=amount,
        is_system=True,
        go_live_sales_channel=channel,
    )
    return row, True


def go_live_wallet_sales(
    company: Company, entities: list[BusinessEntity], start: datetime, end: datetime
) -> QuerySet[RecapTransaction]:
    return RecapTransaction.objects.filter(
        company=company,
        cash_account__business_entity__in=entities,
        go_live_sales_channel__isnull=False,
        occurred_at__gt=start,
        occurred_at__lte=end,
    ).select_related("cash_account")
