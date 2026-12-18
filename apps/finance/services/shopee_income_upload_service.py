import hashlib
import json
from collections.abc import Collection
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Prefetch, Sum
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.finance.models import (
    AccountsReceivable,
    CashAccount,
    PeriodClose,
    RecapCategory,
    RecapTransaction,
    ShopeeIncomeEntry,
)
from apps.finance.services.historical_cogs_service import (
    HistoricalCogsResult,
    lookup_shopee_historical_cogs_batch,
)
from apps.finance.services.openings_service import require_openings
from apps.finance.services.period_service import PeriodClosed, period_bounds, period_for
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.sales.models import SalesOrder, SalesOrderItem, SalesReturn
from core.models import Company
from core.parsers.shopee_income_export import AdjustmentRow, IncomeRow, read_income


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.copy_abs() if value.is_zero() else value, ".2f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


def _post(
    entry: ShopeeIncomeEntry, wallet: CashAccount, category: str, label: str, amount: Decimal
) -> RecapTransaction:
    validate_posting_amount(amount)
    return RecapTransaction(
        company=entry.company,
        cash_account=wallet,
        occurred_at=entry.occurred_at,
        category=category,
        label=label,
        direction=RecapTransaction.Direction.IN if amount > 0 else RecapTransaction.Direction.OUT,
        amount=abs(amount),
        is_system=True,
        shopee_income_entry=entry,
    )


def validate_posting_amount(amount: Decimal) -> Decimal:
    if not amount.is_finite() or abs(amount) >= Decimal("10000000000000000"):
        raise ValidationError({"file": "A posting amount exceeds the supported range."})
    return amount


def recap_row(
    entry: ShopeeIncomeEntry, wallet: CashAccount, category: str, label: str, amount: Decimal
) -> RecapTransaction | None:
    return _post(entry, wallet, category, label, amount) if amount else None


def release_rows(
    entry: ShopeeIncomeEntry, wallet: CashAccount, row: IncomeRow, correction: Decimal = Decimal(0)
) -> list[RecapTransaction]:
    fees = [
        (RecapCategory.MARKETPLACE_FEE, "Marketplace Fee", row.marketplace_fee),
        (RecapCategory.MARKETING, "Marketing", row.marketing),
        (RecapCategory.TAX, "PPh 22", row.tax),
        (RecapCategory.OPERATIONAL, "Return Cost", row.return_cost),
    ]
    amounts = fees + [
        (
            RecapCategory.SALES,
            "Shopee release",
            row.net - sum((fee[2] for fee in fees), Decimal(0)) - correction,
        )
    ]
    return [
        item
        for category, label, amount in amounts
        if (item := recap_row(entry, wallet, category, label, amount)) is not None
    ]


def settle_receivable(receivable: AccountsReceivable, row: IncomeRow) -> None:
    receivable.status = AccountsReceivable.SettlementStatus.SETTLED
    receivable.settled_amount = row.net
    receivable.settlement_date = row.released_at.date()
    receivable.marketplace_settlement_id = row.order_number


def historical_posting(
    items: list[SalesOrderItem], result: HistoricalCogsResult | None
) -> tuple[bool, Decimal | None]:
    if not items or result is None or result.status == "unverified":
        return False, None
    if result.status == "found":
        return True, None
    if result.missing_skus:
        return False, None
    return True, validate_posting_amount(
        sum(
            (result.costs[item.product_variant.sku_variant_code] * item.quantity for item in items),
            Decimal(0),
        )
    )


def _income_holds(
    row: IncomeRow,
    order: SalesOrder | None,
    entity: BusinessEntity,
    opening_end: datetime,
    receivable: AccountsReceivable | None,
    historical_verified: bool,
    booking_entities: set[Any],
    refund: Decimal,
) -> list[dict[str, Any]]:
    holds: list[dict[str, Any]] = []
    if order is None:
        return [{"type": "unknown_order"}]
    if order.status == SalesOrder.OrderStatus.CANCELLED:
        holds.append({"type": "cancelled_order"})
    elif not order.confirmed_date:
        holds.append({"type": "unconfirmed_order"})
    if booking_entities != {entity.pk}:
        holds.append({"type": "wallet_entity_mismatch"})
    if row.gross != order.subtotal:
        holds.append({"type": "price_mismatch", "amount": str(row.gross - order.subtotal)})
    if row.refund != -refund:
        holds.append({"type": "refund_mismatch", "amount": str(row.refund + refund)})
    if any(row.unknown.values()):
        holds.append(
            {"type": "unknown_column", "amount": str(sum(row.unknown.values(), Decimal(0)))}
        )
    if (
        row.gross
        + row.refund
        + row.seller_discounts
        + row.marketplace_fee
        + row.marketing
        + row.tax
        + row.return_cost
        + sum(row.unknown.values(), Decimal(0))
        != row.net
    ):
        holds.append({"type": "income_mismatch"})
    historical = bool(order.confirmed_date and order.confirmed_date <= opening_end)
    if historical and not historical_verified:
        holds.append({"type": "historical_cogs_unverified"})
    if receivable is None and not historical:
        holds.append({"type": "missing_receivable"})
    elif receivable and receivable.status == AccountsReceivable.SettlementStatus.SETTLED:
        holds.append({"type": "receivable_already_settled"})
    return holds


def upload_income(company: Company, channel: str, file: UploadedFile) -> dict[str, int]:
    try:
        MarketplaceConnection.objects.get(pk=channel, company=company)
    except (MarketplaceConnection.DoesNotExist, ValueError) as error:
        raise NotFound("Sales channel not found.") from error
    income, adjustments = read_income(file)
    return _apply_income_rows(company, channel, income, adjustments)


def income_row_from_payload(payload: dict[str, Any]) -> IncomeRow:
    return IncomeRow(
        order_number=payload["order_number"],
        released_at=datetime.fromisoformat(payload["released_at"]),
        gross=Decimal(payload["gross"]),
        net=Decimal(payload["net"]),
        refund=Decimal(payload["refund"]),
        seller_discounts=Decimal(payload["seller_discounts"]),
        marketplace_fee=Decimal(payload["marketplace_fee"]),
        marketing=Decimal(payload["marketing"]),
        tax=Decimal(payload["tax"]),
        return_cost=Decimal(payload["return_cost"]),
        unknown={name: Decimal(value) for name, value in payload["unknown"].items()},
        fee_items={name: Decimal(value) for name, value in payload.get("fee_items", {}).items()},
    )


@transaction.atomic
def retry_unknown_income_holds(
    company: Company, channel: str, order_numbers: Collection[str]
) -> None:
    MarketplaceConnection.objects.select_for_update(of=("self",)).get(pk=channel, company=company)
    entries = ShopeeIncomeEntry.objects.filter(
        company=company,
        channel=channel,
        order_number__in=order_numbers,
        applied=False,
        hold_details__contains=[{"type": "unknown_order"}],
    )
    income: list[IncomeRow] = []
    adjustments: list[AdjustmentRow] = []
    for entry in entries:
        payload = entry.payload
        try:
            if entry.source_key.startswith("order:"):
                income.append(income_row_from_payload(payload))
            else:
                adjustments.append(
                    AdjustmentRow(
                        order_number=payload["order_number"],
                        occurred_at=datetime.fromisoformat(payload["occurred_at"]),
                        kind=payload["kind"],
                        amount=Decimal(payload["amount"]),
                    )
                )
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            raise ValueError(
                f"Invalid income payload for hold {entry.pk} on channel {channel}"
            ) from error
    if income or adjustments:
        _apply_income_rows(company, channel, income, adjustments, retry=True)


def _apply_income_rows(
    company: Company,
    channel: str,
    income: list[IncomeRow],
    adjustments: list[AdjustmentRow],
    *,
    retry: bool = False,
) -> dict[str, int]:
    with transaction.atomic():
        try:
            sales_channel = (
                MarketplaceConnection.objects.select_for_update(of=("self",))
                .select_related("business_entity", "cash_account")
                .get(pk=channel, company=company)
            )
        except (MarketplaceConnection.DoesNotExist, ValueError) as error:
            raise NotFound("Sales channel not found.") from error
        wallet = sales_channel.cash_account
        if wallet:
            wallet = (
                CashAccount.objects.select_for_update(of=("self",))
                .select_related("company", "business_entity")
                .get(pk=wallet.pk)
            )
        if (
            sales_channel.platform != "SHOPEE"
            or not sales_channel.is_active
            or not wallet
            or not wallet.is_active
            or wallet.company.pk != company.pk
            or wallet.business_entity.pk != sales_channel.business_entity.pk
            or sales_channel.business_entity.company.pk != company.pk
        ):
            raise ValidationError(
                {"channel": "An active Shopee channel and same-entity wallet are required."}
            )
        entity = (
            BusinessEntity.objects.select_for_update(of=("self",))
            .select_related("company")
            .get(pk=wallet.business_entity.pk)
        )
        require_openings(entity)
        periods = list(
            PeriodClose.objects.filter(business_entity=entity, status=PeriodClose.Status.CLOSED)
        )
        opening = next(item for item in periods if item.is_opening)
        opening_end = period_bounds(company, opening.period)[1]
        numbers = {row.order_number for row in income} | {row.order_number for row in adjustments}
        orders = {
            order.marketplace_order_number: order
            for order in SalesOrder.objects.select_for_update()
            .filter(
                company=company, sales_channel=sales_channel, marketplace_order_number__in=numbers
            )
            .prefetch_related(
                Prefetch(
                    "items",
                    queryset=SalesOrderItem.objects.select_related(
                        "business_entity", "product_variant"
                    ),
                ),
            )
        }
        booking_by_order = {
            order.pk: {
                item.business_entity.pk if item.business_entity else None
                for item in order.items.all()
            }
            for order in orders.values()
        }
        booked_entity_ids = set().union(*booking_by_order.values())
        tenant_entities = {
            item.pk: item
            for item in BusinessEntity.objects.filter(company=company, pk__in=booked_entity_ids)
        }
        receivables = {
            item.sales_order.pk: item
            for item in AccountsReceivable.objects.select_for_update(of=("self",))
            .select_related("sales_order")
            .filter(company=company, sales_order__in=orders.values())
        }
        historical_orders = [
            order
            for order in orders.values()
            if order.confirmed_date and order.confirmed_date <= opening_end
        ]
        historical_results = lookup_shopee_historical_cogs_batch(
            company,
            entity,
            [
                (
                    order.marketplace_order_number,
                    order.shopee_paid_date,
                    [item.product_variant.sku_variant_code for item in order.items.all()],
                )
                for order in historical_orders
            ],
        )
        historical_by_order = dict(
            zip((order.pk for order in historical_orders), historical_results, strict=True)
        )
        refunds = {
            item["sales_order_id"]: item["total"]
            for item in SalesReturn.objects.filter(
                company=company,
                sales_order__in=orders.values(),
                status__in=[SalesReturn.ReturnStatus.APPROVED, SalesReturn.ReturnStatus.RECEIVED],
                refund_date__isnull=False,
            )
            .values("sales_order_id")
            .annotate(total=Sum("refund_amount"))
        }
        rows: list[tuple[str, IncomeRow | AdjustmentRow]] = [
            ("order:" + row.order_number, row) for row in income
        ]
        for adjustment in adjustments:
            payload = _json_value(asdict(adjustment))
            rows.append(
                (
                    "adjustment:"
                    + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
                    adjustment,
                )
            )
        existing = {
            item.source_key: item
            for item in ShopeeIncomeEntry.objects.select_for_update(of=("self",))
            .select_related("company")
            .filter(company=company, channel=sales_channel, source_key__in=[key for key, _ in rows])
        }
        new_entries: list[ShopeeIncomeEntry] = []
        changed_entries: list[ShopeeIncomeEntry] = []
        posts: list[RecapTransaction] = []
        new_receivables: list[AccountsReceivable] = []
        changed_receivables: list[AccountsReceivable] = []
        counts = {"created": 0, "updated": 0, "held": 0, "mismatches": 0}
        for key, row in rows:
            moment = row.occurred_at if isinstance(row, AdjustmentRow) else row.released_at
            payload = _json_value(asdict(row))
            entry = existing.get(key)
            if entry and entry.applied:
                comparable_payload = payload
                if isinstance(row, IncomeRow) and "fee_items" not in entry.payload:
                    comparable_payload = {
                        key: value for key, value in payload.items() if key != "fee_items"
                    }
                if entry.payload != comparable_payload:
                    conflict = APIException({"rejected_reason": "conflicting_correction"})
                    conflict.status_code = 409
                    raise conflict
                continue
            period = period_for(company, moment)
            if any(
                close.period == period or (close.is_opening and close.period >= period)
                for close in periods
            ):
                if retry:
                    continue
                raise PeriodClosed()
            order = orders.get(row.order_number)
            historical_result = historical_by_order.get(order.pk) if order else None
            historical_verified, historical_amount = (
                historical_posting(list(order.items.all()), historical_result)
                if order and historical_result
                else (False, None)
            )
            if isinstance(row, AdjustmentRow):
                holds = [] if order else [{"type": "unknown_order"}]
                if order and booking_by_order[order.pk] != {entity.pk}:
                    holds.append({"type": "wallet_entity_mismatch"})
                if row.kind.casefold().strip() not in ("komisi ams", "biaya komisi ams"):
                    holds.append({"type": "unknown_adjustment", "amount": str(row.amount)})
            else:
                holds = _income_holds(
                    row,
                    order,
                    entity,
                    opening_end,
                    receivables.get(order.pk) if order else None,
                    historical_verified,
                    booking_by_order.get(order.pk, set()) if order else set(),
                    refunds.get(order.pk, Decimal(0)) if order else Decimal(0),
                )
            booking_entities = booking_by_order.get(order.pk, set()) if order else set()
            hold_entity = (
                tenant_entities.get(next(iter(booking_entities)), entity)
                if len(booking_entities) == 1
                else entity
            )
            if entry is None:
                entry = ShopeeIncomeEntry(
                    company=company,
                    channel=sales_channel,
                    business_entity=hold_entity,
                    source_key=key,
                    order_number=row.order_number,
                    occurred_at=moment,
                    payload=payload,
                    sales_order=order,
                    hold_details=holds,
                )
                new_entries.append(entry)
                existing[key] = entry
                counts["created"] += 1
            else:
                entry.payload, entry.occurred_at, entry.sales_order, entry.hold_details = (
                    payload,
                    moment,
                    order,
                    holds,
                )
                entry.business_entity = hold_entity
                changed_entries.append(entry)
                counts["updated"] += 1
            if holds:
                counts["held"] += 1
                counts["mismatches"] += 1
                continue
            if isinstance(row, AdjustmentRow):
                post = recap_row(entry, wallet, RecapCategory.MARKETING, "Komisi AMS", row.amount)
                if post:
                    posts.append(post)
            else:
                posts.extend(release_rows(entry, wallet, row))
                assert order is not None
                if historical_result:
                    entry.historical_cogs = historical_amount
                receivable = receivables.get(order.pk)
                if receivable is None:
                    receivable = AccountsReceivable(
                        company=company, sales_order=order, expected_amount=order.subtotal
                    )
                    new_receivables.append(receivable)
                else:
                    changed_receivables.append(receivable)
                settle_receivable(receivable, row)
            entry.applied = True
        ShopeeIncomeEntry.objects.bulk_create(new_entries)
        ShopeeIncomeEntry.objects.bulk_update(
            changed_entries,
            [
                "payload",
                "occurred_at",
                "sales_order",
                "hold_details",
                "applied",
                "business_entity",
                "historical_cogs",
            ],
        )
        AccountsReceivable.objects.bulk_create(new_receivables)
        AccountsReceivable.objects.bulk_update(
            changed_receivables,
            ["status", "settled_amount", "settlement_date", "marketplace_settlement_id"],
        )
        RecapTransaction.objects.bulk_create(posts)
        return counts


def list_income_holds(company: Company) -> list[dict[str, Any]]:
    return [
        {
            "id": str(entry.pk),
            "channel": str(entry.channel.pk),
            "order_number": entry.order_number,
            "hold_details": [
                {key: value for key, value in hold.items() if key != "payload"}
                for hold in entry.hold_details
            ],
        }
        for entry in ShopeeIncomeEntry.objects.select_related("channel")
        .filter(company=company)
        .exclude(hold_details=[])
    ]
