from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Q
from django.utils.dateparse import parse_datetime

from apps.finance.models import (
    AccountsReceivable,
    CashAccount,
    HeldShopeeOrder,
    PeriodClose,
    PeriodCloseBalance,
    RecapTransaction,
    ShopeeIncomeEntry,
)
from apps.finance.selectors import _money_sum, _signed
from apps.finance.services.openings_service import require_openings
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.finance.services.shopee_saldo_upload_service import saldo_prefills
from apps.inventory.models import ProductCogs, StockMovement, StockValueEntry
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.sales.models import SalesOrder, SalesOrderItem
from core.models import Company


def check_period_close(company: Company, entity: BusinessEntity, period: str) -> dict[str, Any]:
    require_openings(entity)
    start, cutoff = period_bounds(company, period)
    blockers: list[dict[str, str]] = []
    for held in HeldShopeeOrder.objects.filter(company=company, channel__business_entity=entity):
        value = held.payload[0].get("Waktu Pembayaran Dilakukan") if held.payload else None
        try:
            confirmed = parse_datetime(value) if value else None
        except (TypeError, ValueError):
            confirmed = None
        if confirmed is not None and confirmed.tzinfo is None:
            confirmed = confirmed.replace(tzinfo=COMPANY_TZ)
        if confirmed is None or confirmed <= cutoff:
            blockers.append({"code": "held_order", "id": str(held.id)})
    for income in ShopeeIncomeEntry.objects.filter(
        company=company, business_entity=entity, applied=False, occurred_at__lte=cutoff
    ):
        blockers.append({"code": "held_income", "id": str(income.id)})

    period_rows = RecapTransaction.objects.filter(
        company=company,
        cash_account__business_entity=entity,
        occurred_at__gt=start,
        occurred_at__lte=cutoff,
    )
    net_by_account = {
        str(item["cash_account_id"]): item["net"]
        for item in period_rows.values("cash_account_id").annotate(net=_money_sum(_signed()))
    }
    rows = list(period_rows.select_related("cash_account"))
    orders = (
        SalesOrder.objects.filter(company=company)
        .filter(Q(sales_channel__business_entity=entity) | Q(items__business_entity=entity))
        .filter(
            Q(confirmed_date__gt=start, confirmed_date__lte=cutoff)
            | Q(cancelled_date__gt=start, cancelled_date__lte=cutoff)
            | Q(completed_date__gt=start, completed_date__lte=cutoff)
        )
    )
    movements = StockMovement.objects.filter(
        company=company, occurred_at__gt=start, occurred_at__lte=cutoff
    )
    has_stock = any(
        str(valuation.get("entity_id")) == str(entity.id)
        for movement in movements
        for valuation in movement.valuation_by_entity
    )
    empty = not rows and not orders.exists() and not has_stock

    previous = f"{start.year:04d}-{start.month:02d}"
    prior = {
        str(balance.cash_account.pk): balance.amount
        for balance in PeriodCloseBalance.objects.select_related("cash_account").filter(
            company=company,
            period_close__business_entity=entity,
            period_close__period=previous,
            period_close__status=PeriodClose.Status.CLOSED,
        )
    }
    wallet_ids = {
        str(account_id)
        for account_id in MarketplaceConnection.objects.filter(
            company=company, business_entity=entity, platform="SHOPEE", cash_account__isnull=False
        ).values_list("cash_account_id", flat=True)
    }
    saldo = {
        str(key): value for key, value in saldo_prefills(company, entity, start, cutoff).items()
    }
    accounts = []
    for account in CashAccount.objects.filter(
        company=company, business_entity=entity, is_active=True
    ):
        key = str(account.id)
        closing = prior.get(key, Decimal("0.00")) + net_by_account.get(key, Decimal("0.00"))
        saldo_row = saldo.get(key)
        prefill = saldo_row[0] if saldo_row else None
        source = "saldo_saya" if prefill is not None else None
        quiet_wallet = key in wallet_ids and key not in net_by_account
        if key in prior and (
            (prefill is None and (empty or quiet_wallet))
            or (quiet_wallet and saldo_row is not None and not saldo_row[1])
        ):
            prefill = prior[key]
            source = "previous_close"
        accounts.append(
            {
                "id": key,
                "closing": str(closing),
                "prefill": str(prefill) if prefill is not None else None,
                "prefill_source": source,
            }
        )
    warnings: list[dict[str, Any]] = []
    channels = list(
        MarketplaceConnection.objects.select_related("shopee_shop").filter(
            company=company, business_entity=entity, is_active=True
        )
    )
    channel_ids = [channel.pk for channel in channels]
    channel_orders = list(
        SalesOrder.objects.filter(
            company=company, sales_channel_id__in=channel_ids, order_date__lte=cutoff
        )
        .select_related("sales_channel")
        .only(
            "sales_channel_id",
            "order_date",
            "confirmed_date",
            "cancelled_date",
            "completed_date",
            "shipped_date",
            "delivered_date",
            "shopee_completed_date",
            "shopee_paid_date",
        )
    )
    income_events = ShopeeIncomeEntry.objects.filter(
        company=company, channel_id__in=channel_ids, occurred_at__lte=cutoff
    ).values_list("channel_id", "occurred_at")
    latest: dict[Any, datetime] = {}
    order_days: dict[Any, set[date]] = {}
    for order in channel_orders:
        channel_id = order.sales_channel.pk
        order_days.setdefault(channel_id, set()).add(order.order_date.astimezone(COMPANY_TZ).date())
        for moment in (
            order.order_date,
            order.confirmed_date,
            order.cancelled_date,
            order.completed_date,
            order.shipped_date,
            order.delivered_date,
            order.shopee_completed_date,
            order.shopee_paid_date,
        ):
            if (
                moment
                and moment <= cutoff
                and (channel_id not in latest or moment > latest[channel_id])
            ):
                latest[channel_id] = moment
    for channel_id, moment in income_events:
        if channel_id not in latest or moment > latest[channel_id]:
            latest[channel_id] = moment
    first_day = start.date() + (timedelta(days=1) if start.time() != time.min else timedelta())
    last_day = cutoff.date() - (timedelta(days=1) if cutoff.time() != time.max else timedelta())
    for channel in channels:
        through = latest.get(channel.pk)
        if through is None or through < cutoff:
            warnings.append(
                {
                    "code": "data_through",
                    "channel": str(channel.pk),
                    "latest": through.isoformat() if through else None,
                }
            )
        if channel.shopee_shop is None:
            day = first_day
            missing = []
            while day <= last_day:
                if day not in order_days.get(channel.pk, set()):
                    missing.append(day.isoformat())
                day += timedelta(days=1)
            if missing:
                warnings.append(
                    {"code": "zero_order_days", "channel": str(channel.pk), "days": missing}
                )
    receivables = (
        AccountsReceivable.objects.filter(
            company=company,
            sales_order__sales_channel_id__in=channel_ids,
            sales_order__confirmed_date__lte=start,
        )
        .filter(
            Q(status=AccountsReceivable.SettlementStatus.PENDING)
            | Q(settlement_date__gt=cutoff.date())
        )
        .filter(_order_not_cancelled_by(cutoff))
        .select_related("sales_order__sales_channel__shopee_shop")
        .prefetch_related("sales_order__items__product_variant__product")
    )
    for receivable in receivables.order_by("sales_order__confirmed_date", "sales_order_id"):
        order = receivable.sales_order
        if order.confirmed_date is None:
            continue
        if order.sales_channel.shopee_shop is not None:
            continue
        products = [item.product_variant.product.name for item in order.items.all()]
        warnings.append(_order_warning("stale_receivable", order, order.confirmed_date, products))
    warnings.extend(_stock_received_after_sale(company, entity, start, cutoff))
    running = dict(prior)
    for row in sorted(rows, key=lambda item: (item.occurred_at, item.cdate, item.pk)):
        account_id = str(row.cash_account.pk)
        before = running.get(account_id, Decimal("0.00"))
        after = before + (
            row.amount if row.direction == RecapTransaction.Direction.IN else -row.amount
        )
        if (
            account_id in wallet_ids
            and row.category == "TRANSFER"
            and row.direction == RecapTransaction.Direction.OUT
            and after < 0
        ):
            warnings.append(
                {
                    "code": "shopee_withdrawal_exceeds_expected",
                    "id": str(row.pk),
                    "cash_account": account_id,
                    "expected_amount": str(before),
                }
            )
        running[account_id] = after
    return {"blockers": blockers, "warnings": warnings, "accounts": accounts, "empty": empty}


def _order_not_cancelled_by(cutoff: datetime) -> Q:
    return Q(sales_order__cancelled_date__isnull=True) | Q(sales_order__cancelled_date__gt=cutoff)


def _order_warning(
    code: str, order: SalesOrder, confirmed_at: datetime, products: list[str]
) -> dict[str, Any]:
    return {
        "code": code,
        "order": str(order.pk),
        "order_number": order.marketplace_order_number or order.order_number,
        "confirmed_at": confirmed_at.isoformat(),
        "products": products,
    }


def _stock_received_after_sale(
    company: Company, entity: BusinessEntity, start: datetime, cutoff: datetime
) -> list[dict[str, Any]]:
    """Orders of the month that used a layer received after the sale's date."""
    items = list(
        SalesOrderItem.objects.filter(
            company=company,
            business_entity=entity,
            sales_order__confirmed_date__gt=start,
            sales_order__confirmed_date__lte=cutoff,
        )
        .filter(_order_not_cancelled_by(cutoff))
        .select_related("sales_order", "product_variant__product")
        .order_by("sales_order__confirmed_date", "sales_order_id", "pk")
    )
    # The sale rows, not the COGS details: a later cancel or return deletes those.
    used = list(
        StockValueEntry.objects.filter(
            company=company,
            cause=StockValueEntry.Cause.SALE,
            source_id__in=[str(item.pk) for item in items],
        ).values_list("source_id", "layer_id")
    )
    received = {
        str(layer_id): day
        for layer_id, day in ProductCogs.objects.filter(
            company=company, pk__in={layer_id for _, layer_id in used}
        ).values_list("pk", "transaction_date")
    }
    layers: dict[str, list[str]] = {}
    for item_id, layer_id in used:
        layers.setdefault(item_id, []).append(layer_id)
    found: dict[str, dict[str, Any]] = {}
    for item in items:
        order = item.sales_order
        if order.confirmed_date is None:
            continue
        sold_on = order.confirmed_date.astimezone(COMPANY_TZ).date()
        if not any(
            layer_id in received and received[layer_id] > sold_on
            for layer_id in layers.get(str(item.pk), [])
        ):
            continue
        warning = found.setdefault(
            str(order.pk),
            _order_warning("stock_received_after_sale", order, order.confirmed_date, []),
        )
        name = item.product_variant.product.name
        if name not in warning["products"]:
            warning["products"].append(name)
    return list(found.values())
