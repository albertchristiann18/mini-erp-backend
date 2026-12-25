from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.db.models import (
    Case,
    CharField,
    DecimalField,
    F,
    Q,
    Sum,
    TextChoices,
    Value,
    When,
)
from django.db.models.functions import TruncMonth
from django.db.models.query import QuerySet

from apps.finance.models import PeriodClose, RecapCategory, RecapTransaction, ShopeeIncomeEntry
from apps.finance.selectors import (
    closed_entity_period,
    frozen_period_q,
    period_header,
    resolve_scope,
)
from apps.finance.services.go_live_wallet_service import go_live_wallet_sales
from apps.finance.services.period_service import COMPANY_TZ, period_bounds, period_for
from apps.inventory.models import StockMovement
from apps.marketplace.models import BusinessEntity
from apps.sales.models import SalesOrderItem, SalesReturn, SalesReturnItem
from core.models import Company

ZERO = Decimal(0)
EXPENSES = (
    (RecapCategory.OPERATIONAL, "Operational"),
    (RecapCategory.MARKETING, "Marketing"),
    (RecapCategory.SALARY, "Salary"),
    (RecapCategory.OTHERS, "Other"),
    (RecapCategory.LOAN_INTEREST, "Loan Interest"),
)


class CogsEvent(TextChoices):
    SALE = "SALE", "Sale"
    CANCELLATION = "CANCELLATION", "Cancellation"
    RETURN = "RETURN", "Return"
    REFUND = "REFUND", "Refund"
    PRE_GO_LIVE_RELEASE = "PRE_GO_LIVE_RELEASE", "Pre go-live release"


# Posting key per event amount; sales_postings posts wallet lines to go_live_wallet_gross.
EVENT_POSTING_KEYS: dict[CogsEvent, tuple[tuple[str, str], ...]] = {
    CogsEvent.CANCELLATION: (("gross", "cancellation_gross"), ("cogs", "cancellation_cogs")),
    CogsEvent.REFUND: (("refund", "refunds"),),
    CogsEvent.RETURN: (("cogs", "returned_cogs"),),
    CogsEvent.PRE_GO_LIVE_RELEASE: (
        ("gross", "pre_go_live_release_gross"),
        ("cogs", "pre_go_live_release_cogs"),
    ),
}


@dataclass(frozen=True)
class SalesEvent:
    event: CogsEvent
    entity: str
    channel: str
    occurred_at: datetime
    source: SalesOrderItem | SalesReturn | SalesReturnItem | ShopeeIncomeEntry | RecapTransaction
    gross: Decimal = ZERO
    cogs: Decimal = ZERO
    refund: Decimal = ZERO


def _money(amount: Decimal) -> str:
    return str(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def consolidated_pnl(
    company: Company,
    params: dict[str, Any],
    entities: list[BusinessEntity],
    *,
    details: bool,
    round_lines: bool,
) -> dict[str, Any]:
    closes = {
        str(getattr(close, "business_entity_id")): close
        for close in PeriodClose.objects.filter(
            frozen_period_q(),
            company=company,
            business_entity__in=entities,
            period=params["period"],
        )
    }
    frozen = {}
    for entity in entities:
        close = closes.get(str(entity.pk))
        if close:
            statement = close.snapshot.get("income_statement_exact") or close.snapshot.get(
                "income_statement"
            )
            sales = close.snapshot.get("sales_expenses_exact") or close.snapshot.get(
                "sales_expenses"
            )
            if isinstance(statement, dict) and isinstance(sales, dict):
                exact_lines = {
                    line["key"]: line["amount"]
                    for line in close.snapshot.get("income_statement_exact", {}).get("lines", [])
                    if "key" in line and "amount" in line
                }
                expense_keys = {label: key for key, label in EXPENSES}
                frozen[str(entity.pk)] = {
                    "lines": statement.get("lines", []),
                    "channels": sales.get("channels", []),
                    "expenses": [
                        {
                            **expense,
                            "total": exact_lines.get(
                                expense_keys.get(expense.get("category")), expense.get("total")
                            ),
                        }
                        for expense in sales.get("expenses", [])
                    ],
                }
    live = [entity for entity in entities if str(entity.pk) not in frozen]
    live_report = pnl_report(company, params, details=details, round_lines=False, _entities=live)
    reports = []
    for entity in entities:
        entity_id = str(entity.pk)
        if entity_id in frozen:
            reports.append(frozen[entity_id])
            continue
        lines = [
            {
                **line,
                "amount": next(
                    row["amount"] for row in line["entities"] if row["entity"] == entity_id
                ),
            }
            for line in live_report["lines"]
        ]
        expenses = []
        for index, expense in enumerate(live_report["expenses"]):
            subs = []
            for sub in expense["subcategories"]:
                sub_rows = [row for row in sub["rows"] if row["entity"] == entity_id]
                if sub_rows:
                    subs.append(
                        {
                            **sub,
                            "rows": sub_rows,
                            "total": sum((Decimal(row["amount"]) for row in sub_rows), ZERO),
                        }
                    )
            amount = next(line["amount"] for line in lines if line["key"] == EXPENSES[index][0])
            expenses.append({**expense, "total": amount, "subcategories": subs})
        reports.append(
            {
                "lines": lines,
                "expenses": expenses,
                "channels": [
                    card for card in live_report["channels"] if card["entity"] == entity_id
                ],
            }
        )

    def money(value: Decimal) -> str | Decimal:
        return _money(value) if round_lines else value

    def nullable_money(value: Any) -> str | None:
        return _money(Decimal(value)) if value is not None else None

    def nullable_total(values: list[Any]) -> str | None:
        return (
            None
            if any(value is None for value in values)
            else _money(sum((Decimal(value) for value in values), ZERO))
        )

    result: dict[str, Any] = {
        **period_header(company, params["scope"], params["period"], entities),
        "lines": [],
        "channels": [],
        "expenses": [],
    }
    definitions = {line["key"]: line for line in live_report["lines"]}
    canonical = set(definitions)
    for report in reports:
        for line in report.get("lines", []):
            definitions.setdefault(line["key"], line)
    for line in definitions.values():
        rows: list[dict[str, Any]] = [
            {
                "entity": str(entity.pk),
                "amount": next(
                    (
                        Decimal(item["amount"]) if item.get("amount") is not None else None
                        for item in report.get("lines", [])
                        if item.get("key") == line["key"]
                    ),
                    None if line["key"] in canonical else ZERO,
                ),
            }
            for entity, report in zip(entities, reports, strict=True)
        ]
        aggregate: dict[str, Any] = {
            "key": line["key"],
            "label": line["label"],
            "amount": None
            if any(row["amount"] is None for row in rows)
            else money(sum((row["amount"] for row in rows), ZERO)),
        }
        if params["scope"] == "company":
            brands: dict[str, list[dict[str, Any]]] = {}
            for entity, row in zip(entities, rows, strict=True):
                brands.setdefault(str(getattr(entity, "brand_id")), []).append(row)
            aggregate["brands"] = [
                {
                    "brand": brand,
                    "amount": None
                    if any(row["amount"] is None for row in members)
                    else money(sum((row["amount"] for row in members), ZERO)),
                    "entities": members,
                }
                for brand, members in brands.items()
            ]
        for row in rows:
            if row["amount"] is not None:
                row["amount"] = money(row["amount"])
        aggregate["entities"] = rows
        result["lines"].append(aggregate)
    for report in reports:
        for card in report["channels"]:
            card = dict(card)
            for key in ("gross", "refunds", "seller_vouchers", "pph22", "return_cost", "net"):
                if card.get(key) is not None:
                    card[key] = _money(Decimal(card[key]))
            fee = card.get("marketplace_fee")
            if fee is not None:
                card["marketplace_fee"] = {
                    "total": nullable_money(fee.get("total")),
                    "items": [
                        {**item, "amount": nullable_money(item.get("amount"))}
                        for item in fee.get("items", [])
                    ],
                }
            result["channels"].append(card)
    if details:
        channel_entities = [
            {
                "entity": str(entity.pk),
                "channels": [
                    card for card in result["channels"] if card["entity"] == str(entity.pk)
                ],
            }
            for entity in entities
        ]
        result["channels_by_entity"] = channel_entities
        if params["scope"] == "company":
            channel_brands: dict[str, list[dict[str, Any]]] = {}
            for entity, row in zip(entities, channel_entities, strict=True):
                channel_brands.setdefault(str(getattr(entity, "brand_id")), []).append(row)
            result["channels_by_brand"] = [
                {"brand": brand, "entities": members} for brand, members in channel_brands.items()
            ]
    for expense in live_report["expenses"]:
        entries = [
            next(
                (
                    entry
                    for entry in report.get("expenses", [])
                    if entry.get("category") == expense["category"]
                ),
                {"category": expense["category"], "total": None, "subcategories": []},
            )
            for report in reports
        ]
        subcategories: dict[tuple[str | None, str], dict[str, Any]] = {}
        for entry in entries:
            for sub in entry.get("subcategories", []):
                sub_key = (sub.get("id"), sub["name"])
                target = subcategories.setdefault(sub_key, {**sub, "total": ZERO, "rows": []})
                if target["total"] is not None:
                    target["total"] = (
                        target["total"] + Decimal(sub["total"])
                        if sub.get("total") is not None
                        else None
                    )
                target["rows"].extend(
                    {**row, "amount": nullable_money(row.get("amount"))}
                    for row in sub.get("rows", [])
                )
        expense_rows = [
            {
                "entity": str(entity.pk),
                "total": nullable_money(entry.get("total")),
                "subcategories": [
                    {
                        **sub,
                        "total": nullable_money(sub.get("total")),
                        "rows": [
                            {**row, "amount": nullable_money(row.get("amount"))}
                            for row in sub.get("rows", [])
                        ],
                    }
                    for sub in entry.get("subcategories", [])
                ],
            }
            for entity, entry in zip(entities, entries, strict=True)
        ]
        output_expense = {
            "category": expense["category"],
            "total": nullable_total([entry.get("total") for entry in entries]),
            "entities": expense_rows,
            "subcategories": [
                {**sub, "total": nullable_money(sub["total"])} for sub in subcategories.values()
            ],
        }
        if params["scope"] == "company":
            brand_indexes: dict[str, list[int]] = {}
            for position, entity in enumerate(entities):
                brand_indexes.setdefault(str(getattr(entity, "brand_id")), []).append(position)
            output_expense["brands"] = [
                {
                    "brand": brand,
                    "total": nullable_total([entries[i].get("total") for i in indexes]),
                    "entities": [expense_rows[i] for i in indexes],
                }
                for brand, indexes in brand_indexes.items()
            ]
        result["expenses"].append(output_expense)
    return result


def _cancellation_cost(item: SalesOrderItem) -> Decimal:
    return sum(
        (
            Decimal(entry["total_cost"])
            for entry in item.sales_order.cancellation_cogs
            if entry["item_id"] == str(item.id)
        ),
        ZERO,
    )


def confirmed_sale_cogs(item: SalesOrderItem, returned_cogs: Decimal | None) -> Decimal:
    # The snapshot is net of received returns, the same as the live cost.
    cost = _cancellation_cost(item) if item.sales_order.cancelled_date else item.actual_cogs_total
    return cost + (returned_cogs or ZERO)


def _income_entries(
    company: Company, entities: list[BusinessEntity], start: datetime, end: datetime
) -> QuerySet[ShopeeIncomeEntry]:
    return ShopeeIncomeEntry.objects.filter(
        company=company,
        business_entity__in=entities,
        applied=True,
        occurred_at__gt=start,
        occurred_at__lte=end,
    ).select_related("sales_order", "business_entity", "channel")


def sales_opening_ends(company: Company, entities: list[BusinessEntity]) -> dict[str, datetime]:
    return {
        str(close.business_entity.pk): period_bounds(company, close.period)[1]
        for close in PeriodClose.objects.filter(
            company=company, business_entity__in=entities, is_opening=True
        ).select_related("business_entity")
    }


def _sales_inputs(
    company: Company, entities: list[BusinessEntity], start: datetime, end: datetime
) -> dict[str, Any]:
    return {
        "opening_ends": sales_opening_ends(company, entities),
        "items": list(
            SalesOrderItem.objects.filter(
                company=company,
                business_entity__in=entities,
                sales_order__confirmed_date__gt=start,
                sales_order__confirmed_date__lte=end,
            )
            .select_related("sales_order__sales_channel", "business_entity", "product_variant")
            .annotate(returned_cogs=Sum("salesreturnitem__reversed_cogs_total"))
        ),
        "cancelled": list(
            SalesOrderItem.objects.filter(
                company=company,
                business_entity__in=entities,
                sales_order__cancelled_date__gt=start,
                sales_order__cancelled_date__lte=end,
                sales_order__confirmed_date__isnull=False,
            ).select_related("sales_order__sales_channel", "business_entity", "product_variant")
        ),
        "returns": list(
            SalesReturn.objects.filter(
                company=company,
                refund_date__gt=start,
                refund_date__lte=end,
                status__in=(SalesReturn.ReturnStatus.APPROVED, SalesReturn.ReturnStatus.RECEIVED),
            )
            .filter(
                Q(sales_order__items__business_entity__in=entities)
                | Q(sales_order__sales_channel__business_entity__in=entities)
            )
            .select_related(
                "sales_order__sales_channel__business_entity", "sales_order__sales_channel__company"
            )
            .prefetch_related(
                "sales_order__items__business_entity", "items__sales_order_item__business_entity"
            )
            .distinct()
        ),
        "return_items": list(
            SalesReturnItem.objects.filter(
                company=company,
                sales_order_item__business_entity__in=entities,
                sales_return__return_date__gt=start,
                sales_return__return_date__lte=end,
                sales_return__status=SalesReturn.ReturnStatus.RECEIVED,
            ).select_related(
                "sales_order_item__business_entity",
                "sales_order_item__sales_order__sales_channel",
                "sales_order_item__product_variant",
                "sales_return",
            )
        ),
    }


def counted_sale_items(
    items: Iterable[SalesOrderItem], entity_ids: set[str], opening_ends: dict[str, datetime]
) -> Iterator[tuple[str, Any]]:
    """Items of the given entities whose order was not confirmed before go-live."""
    for item in items:
        if item.business_entity is None or str(item.business_entity.pk) not in entity_ids:
            continue
        entity = str(item.business_entity.pk)
        confirmed = item.sales_order.confirmed_date
        if confirmed and entity in opening_ends and confirmed <= opening_ends[entity]:
            continue
        yield entity, item


def sales_events(
    company: Company,
    entity_ids: set[str],
    inputs: dict[str, Any],
    income_entries: Iterable[ShopeeIncomeEntry],
) -> Iterator[SalesEvent]:
    """Cancellations, refunds, returns and pre-go-live releases, with unrounded amounts."""
    opening_ends = inputs["opening_ends"]

    for entity, cancelled_item in counted_sale_items(inputs["cancelled"], entity_ids, opening_ends):
        order = cancelled_item.sales_order
        yield SalesEvent(
            CogsEvent.CANCELLATION,
            entity,
            str(order.sales_channel.pk),
            order.cancelled_date,
            cancelled_item,
            gross=-cancelled_item.line_total,
            cogs=-_cancellation_cost(cancelled_item),
        )

    for returned in inputs["returns"]:
        order = returned.sales_order
        booked = {
            str(line.business_entity.pk) for line in order.items.all() if line.business_entity
        }
        affected = {
            str(line.sales_order_item.business_entity.pk)
            for line in returned.items.all()
            if line.sales_order_item.business_entity
        }
        # Supported dated refunds have one booked entity per order.
        if len(booked) == 1:
            entity = next(iter(booked))
        elif len(affected) == 1:
            entity = next(iter(affected))
        elif (
            not booked
            and order.sales_channel.company.pk == company.pk
            and order.sales_channel.business_entity
        ):
            entity = str(order.sales_channel.business_entity.pk)
        else:
            continue
        if entity in entity_ids:
            yield SalesEvent(
                CogsEvent.REFUND,
                entity,
                str(order.sales_channel.pk),
                returned.refund_date,
                returned,
                refund=returned.refund_amount,
            )

    for return_item in inputs["return_items"]:
        if (
            return_item.sales_order_item.business_entity is None
            or str(return_item.sales_order_item.business_entity.pk) not in entity_ids
        ):
            continue
        order = return_item.sales_order_item.sales_order
        yield SalesEvent(
            CogsEvent.RETURN,
            str(return_item.sales_order_item.business_entity.pk),
            str(order.sales_channel.pk),
            return_item.sales_return.return_date,
            return_item,
            cogs=-return_item.reversed_cogs_total,
        )

    for entry in income_entries:
        entity = str(entry.business_entity.pk)
        if (
            "marketplace_fee" in entry.payload
            and entry.sales_order
            and entry.sales_order.confirmed_date
            and entity in opening_ends
            and entry.sales_order.confirmed_date <= opening_ends[entity]
        ):
            yield SalesEvent(
                CogsEvent.PRE_GO_LIVE_RELEASE,
                entity,
                str(entry.channel.pk),
                entry.occurred_at,
                entry,
                gross=Decimal(entry.payload["gross"]),
                cogs=entry.historical_cogs or ZERO,
            )


def sales_postings(
    company: Company,
    entities: list[BusinessEntity],
    start: datetime,
    end: datetime,
    *,
    income_entries: Iterable[ShopeeIncomeEntry] | None = None,
    _inputs: dict[str, Any] | None = None,
) -> dict[tuple[str, str], dict[str, Decimal]]:
    entity_ids = {str(entity.id) for entity in entities}
    inputs = _inputs if _inputs is not None else _sales_inputs(company, entities, start, end)
    postings: dict[tuple[str, str], dict[str, Decimal]] = {}

    def channel(entity: str, channel_id: str) -> dict[str, Decimal]:
        return postings.setdefault((entity, channel_id), defaultdict(Decimal))

    for entity, item in counted_sale_items(inputs["items"], entity_ids, inputs["opening_ends"]):
        card = channel(entity, str(item.sales_order.sales_channel.pk))
        card["confirmed_gross"] += item.line_total
        card["confirmed_cogs"] += confirmed_sale_cogs(item, item.returned_cogs)

    if income_entries is None:
        income_entries = _income_entries(company, entities, start, end)
    for event in sales_events(company, entity_ids, inputs, income_entries):
        card = channel(event.entity, event.channel)
        for amount, key in EVENT_POSTING_KEYS[event.event]:
            card[key] += getattr(event, amount)
    wallet_rows = inputs.get("wallet")
    if wallet_rows is None:
        wallet_rows = (
            go_live_wallet_sales(company, entities, start, end)
            .values("cash_account__business_entity_id", "go_live_sales_channel_id")
            .annotate(total=Sum("amount"))
        )
    for row in wallet_rows:
        if str(row["cash_account__business_entity_id"]) not in entity_ids:
            continue
        channel(
            str(row["cash_account__business_entity_id"]),
            str(row["go_live_sales_channel_id"]),
        )["go_live_wallet_gross"] += row["total"]
    return postings


def _expense_rows(
    company: Company, entities: list[BusinessEntity], start: datetime, end: datetime
) -> QuerySet[RecapTransaction]:
    return RecapTransaction.objects.filter(
        company=company,
        cash_account__business_entity__in=entities,
        occurred_at__gt=start,
        occurred_at__lte=end,
        category__in=[category for category, _ in EXPENSES],
    ).exclude(
        category=RecapCategory.OPERATIONAL,
        label="Return Cost",
        shopee_income_entry__source_key__startswith="order:",
    )


def _correction_rows(
    company: Company, entities: list[BusinessEntity], start: datetime, end: datetime
) -> QuerySet[RecapTransaction]:
    return (
        RecapTransaction.objects.filter(
            company=company,
            cash_account__business_entity__in=entities,
            category__in=(RecapCategory.MARKETPLACE_FEE, RecapCategory.TAX),
            shopee_income_entry__applied=True,
            occurred_at__gt=start,
            occurred_at__lte=end,
        )
        .exclude(
            Q(shopee_income_entry__source_key__startswith="order:")
            & (
                Q(category=RecapCategory.MARKETPLACE_FEE, label="Marketplace Fee")
                | Q(category=RecapCategory.TAX, label="PPh 22")
            )
        )
        .select_related("cash_account__business_entity", "shopee_income_entry__channel")
    )


def _signed_expense() -> Case:
    return Case(
        When(direction=RecapTransaction.Direction.OUT, then=F("amount")),
        default=-F("amount"),
        output_field=DecimalField(max_digits=28, decimal_places=2),
    )


def load_performance_inputs(
    company: Company,
    entities: list[BusinessEntity],
    months: list[str],
    *,
    calendar_window: tuple[datetime, datetime] | None = None,
) -> dict[str, dict[str, Any]]:
    if not months:
        return {}
    start, end = calendar_window or (
        period_bounds(company, months[0])[0],
        period_bounds(company, months[-1])[1],
    )
    sales = _sales_inputs(company, entities, start, end)
    buckets: dict[str, dict[str, Any]] = {
        month: {
            "opening_ends": sales["opening_ends"],
            **{
                key: []
                for key in (
                    "items",
                    "cancelled",
                    "returns",
                    "return_items",
                    "wallet",
                    "income",
                    "movements",
                    "corrections",
                    "expenses",
                )
            },
        }
        for month in months
    }

    def add(key: str, rows: Any, moment: Any) -> None:
        for row in rows:
            occurred = moment(row)
            if calendar_window is not None:
                local = occurred.astimezone(COMPANY_TZ)
                month = f"{local.year:04d}-{local.month:02d}"
            else:
                month = period_for(company, occurred)
            if month in buckets:
                buckets[month][key].append(row)

    add("items", sales["items"], lambda row: row.sales_order.confirmed_date)
    add("cancelled", sales["cancelled"], lambda row: row.sales_order.cancelled_date)
    add("returns", sales["returns"], lambda row: row.refund_date)
    add("return_items", sales["return_items"], lambda row: row.sales_return.return_date)
    add("income", _income_entries(company, entities, start, end), lambda row: row.occurred_at)
    add(
        "movements",
        StockMovement.objects.filter(
            company=company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            occurred_at__gt=start,
            occurred_at__lte=end,
        ),
        lambda row: row.occurred_at,
    )
    add("corrections", _correction_rows(company, entities, start, end), lambda row: row.occurred_at)
    month_expression = (
        TruncMonth("occurred_at", tzinfo=COMPANY_TZ)
        if calendar_window is not None
        else Case(
            *(
                When(
                    occurred_at__gt=period_bounds(company, month)[0],
                    occurred_at__lte=period_bounds(company, month)[1],
                    then=Value(month),
                )
                for month in months
            ),
            output_field=CharField(),
        )
    )
    wallet = (
        go_live_wallet_sales(company, entities, start, end)
        .annotate(report_month=month_expression)
        .values("report_month", "cash_account__business_entity_id", "go_live_sales_channel_id")
        .annotate(total=Sum("amount"))
    )
    expenses = (
        _expense_rows(company, entities, start, end)
        .annotate(report_month=month_expression)
        .values("report_month", "cash_account__business_entity_id", "category")
        .annotate(total=Sum(_signed_expense()))
    )
    for key, rows in (("wallet", wallet), ("expenses", expenses)):
        for row in rows:
            if calendar_window is not None:
                row["report_month"] = (
                    f"{row['report_month'].year:04d}-{row['report_month'].month:02d}"
                )
            if row["report_month"] in buckets:
                buckets[row["report_month"]][key].append(row)
    return buckets


def pnl_report(
    company: Company,
    params: dict[str, Any],
    *,
    details: bool,
    round_lines: bool = True,
    _entities: list[BusinessEntity] | None = None,
    _inputs: dict[str, Any] | None = None,
    _window: tuple[datetime, datetime] | None = None,
) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"])) if _entities is None else _entities
    if _entities is None and not params["scope"].startswith("entity:"):
        return consolidated_pnl(company, params, entities, details=details, round_lines=round_lines)
    if _entities is None and params["scope"].startswith("entity:") and len(entities) == 1:
        close = closed_entity_period(company, entities[0], params["period"])
        if close:
            key = "income_statement" if round_lines else "income_statement_exact"
            statement = close.snapshot.get(key)
            if not round_lines and not isinstance(statement, dict):
                statement = close.snapshot.get("income_statement")
            sales_expenses = close.snapshot.get(
                "sales_expenses_exact" if not round_lines else "sales_expenses"
            ) or close.snapshot.get("sales_expenses")
            if isinstance(statement, dict) and isinstance(sales_expenses, dict):
                lines = statement["lines"]
                if not round_lines:
                    lines = [
                        {
                            **line,
                            "amount": Decimal(line["amount"])
                            if line.get("amount") is not None
                            else None,
                            "entities": [
                                {
                                    **row,
                                    "amount": Decimal(row["amount"])
                                    if row.get("amount") is not None
                                    else None,
                                }
                                for row in line.get("entities", [])
                            ],
                        }
                        for line in lines
                    ]
                return {
                    **period_header(
                        company, params["scope"], params["period"], entities, close=close
                    ),
                    "lines": lines,
                    "channels": sales_expenses["channels"],
                    "expenses": sales_expenses["expenses"]
                    if details
                    else [
                        {**expense, "subcategories": []} for expense in sales_expenses["expenses"]
                    ],
                }
    entity_ids = {str(entity.id) for entity in entities}

    def money(value: Decimal) -> str:
        return _money(value) if round_lines else str(value)

    start, end = _window or period_bounds(company, params["period"])
    values: dict[str, dict[str, Decimal]] = {
        str(entity.id): defaultdict(Decimal) for entity in entities
    }
    channels: dict[tuple[str, str], dict[str, Any]] = {}

    def channel(entity: str, channel_id: str) -> dict[str, Any]:
        return channels.setdefault(
            (entity, channel_id),
            {
                "channel": channel_id,
                "entity": entity,
                "gross": ZERO,
                "refunds": ZERO,
                "seller_vouchers": ZERO,
                "marketplace_fee": ZERO,
                "fee_items": defaultdict(Decimal),
                "pph22": ZERO,
                "return_cost": ZERO,
            },
        )

    income_entries = (
        _income_entries(company, entities, start, end)
        if _inputs is None
        else [row for row in _inputs["income"] if str(row.business_entity.pk) in entity_ids]
    )
    for (entity, channel_id), posting in sales_postings(
        company, entities, start, end, income_entries=income_entries, _inputs=_inputs
    ).items():
        cogs_sales = sum(
            (
                posting.get(key, ZERO)
                for key in (
                    "confirmed_cogs",
                    "cancellation_cogs",
                    "returned_cogs",
                    "pre_go_live_release_cogs",
                )
            ),
            ZERO,
        )
        values[entity]["cogs"] += cogs_sales
        values[entity]["cogs_sales"] += cogs_sales
        if any(
            key in posting
            for key in (
                "confirmed_gross",
                "cancellation_gross",
                "refunds",
                "pre_go_live_release_gross",
                "go_live_wallet_gross",
            )
        ):
            card = channel(entity, channel_id)
            card["gross"] += sum(
                (
                    posting.get(key, ZERO)
                    for key in (
                        "confirmed_gross",
                        "cancellation_gross",
                        "pre_go_live_release_gross",
                        "go_live_wallet_gross",
                    )
                ),
                ZERO,
            )
            card["refunds"] += posting.get("refunds", ZERO)

    movements = (
        StockMovement.objects.filter(
            company=company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            occurred_at__gt=start,
            occurred_at__lte=end,
        )
        if _inputs is None
        else _inputs["movements"]
    )
    for movement in movements:
        for valuation in movement.valuation_by_entity:
            if valuation["entity_id"] in entity_ids:
                values[valuation["entity_id"]]["cogs"] -= Decimal(valuation["amount"])

    for entry in income_entries:
        payload = entry.payload
        if "marketplace_fee" not in payload:
            continue
        card = channel(str(entry.business_entity.pk), str(entry.channel.pk))
        for key, source in (
            ("seller_vouchers", "seller_discounts"),
            ("marketplace_fee", "marketplace_fee"),
            ("pph22", "tax"),
            ("return_cost", "return_cost"),
        ):
            card[key] -= Decimal(payload[source])
        fee_items = payload.get("fee_items")
        if fee_items is None:
            fee_items = {"Marketplace Fee": payload["marketplace_fee"]}
        for name, amount in fee_items.items():
            card["fee_items"][name] -= Decimal(amount)

    corrections = (
        _correction_rows(company, entities, start, end)
        if _inputs is None
        else _inputs["corrections"]
    )
    for row in corrections:
        entity = str(row.cash_account.business_entity.pk)
        if row.shopee_income_entry is None or entity not in entity_ids:
            continue
        card = channel(entity, str(row.shopee_income_entry.channel.pk))
        amount = row.amount if row.direction == RecapTransaction.Direction.OUT else -row.amount
        if row.category == RecapCategory.TAX:
            card["pph22"] += amount
        else:
            card["marketplace_fee"] += amount
            card["fee_items"][row.label] += amount

    expenses: dict[str, dict[str, Any]] = {
        category: {"category": label, "total": ZERO, "subcategories": {}}
        for category, label in EXPENSES
    }
    rows: QuerySet[RecapTransaction] | None
    if _inputs is None:
        rows = _expense_rows(company, entities, start, end)
        aggregates = rows.values("cash_account__business_entity_id", "category").annotate(
            total=Sum(_signed_expense())
        )
    else:
        rows = None
        aggregates = _inputs["expenses"]
    for aggregate in aggregates:
        entity = str(aggregate["cash_account__business_entity_id"])
        if entity not in entity_ids:
            continue
        values[entity][aggregate["category"]] += aggregate["total"]
        expenses[aggregate["category"]]["total"] += aggregate["total"]
    if details and rows is not None:
        for row in rows.select_related("cash_account__business_entity", "subcategory").order_by(
            "occurred_at", "id"
        ):
            entity = str(row.cash_account.business_entity.pk)
            amount = row.amount if row.direction == RecapTransaction.Direction.OUT else -row.amount
            expense = expenses[row.category]
            name = row.subcategory.name if row.subcategory else row.label
            sub_id = str(row.subcategory.pk) if row.subcategory else None
            sub = expense["subcategories"].setdefault(
                (sub_id, name), {"id": sub_id, "name": name, "total": ZERO, "rows": []}
            )
            sub["total"] += amount
            sub["rows"].append(
                {
                    "id": str(row.id),
                    "entity": entity,
                    "date": row.occurred_at.isoformat(),
                    "label": row.label,
                    "amount": money(amount),
                }
            )

    output_channels = []
    for (entity, _), card in channels.items():
        net = card["gross"] - sum(
            (
                card[key]
                for key in ("refunds", "seller_vouchers", "marketplace_fee", "pph22", "return_cost")
            ),
            ZERO,
        )
        values[entity]["gross"] += card["gross"]
        values[entity]["net"] += net
        output_channels.append(
            {
                **{key: card[key] for key in ("channel", "entity")},
                **{
                    key: money(card[key])
                    for key in ("gross", "refunds", "seller_vouchers", "pph22", "return_cost")
                },
                "marketplace_fee": {
                    "total": money(card["marketplace_fee"]),
                    "items": [
                        {"name": name, "amount": money(amount)}
                        for name, amount in card["fee_items"].items()
                    ],
                },
                "net": money(net),
            }
        )
    for entity_values in values.values():
        entity_values["gross_profit"] = entity_values["net"] - entity_values["cogs"]
        entity_values["ebit"] = entity_values["gross_profit"] - sum(
            (entity_values[category] for category, _ in EXPENSES[:-1]), ZERO
        )
        entity_values["net_profit"] = (
            entity_values["ebit"] - entity_values[RecapCategory.LOAN_INTEREST]
        )
    lines = [
        ("gross", "Gross Revenue"),
        ("net", "Net Revenue"),
        ("cogs", "COGS"),
        ("gross_profit", "Gross Profit"),
        *EXPENSES[:-1],
        ("ebit", "EBIT"),
        EXPENSES[-1],
        ("net_profit", "Net Profit"),
    ]
    return {
        **(
            {"_cogs_sales": {entity: value["cogs_sales"] for entity, value in values.items()}}
            if _entities is not None
            else {}
        ),
        **(
            period_header(company, params["scope"], params["period"], entities)
            if _entities is None
            else {}
        ),
        "lines": [
            {
                "key": key,
                "label": label,
                "amount": (
                    _money(sum((v[key] for v in values.values()), ZERO))
                    if round_lines
                    else sum((v[key] for v in values.values()), ZERO)
                ),
                "entities": [
                    {"entity": entity, "amount": _money(v[key]) if round_lines else v[key]}
                    for entity, v in values.items()
                ],
            }
            for key, label in lines
        ],
        "channels": output_channels,
        "expenses": [
            {
                "category": expense["category"],
                "total": money(expense["total"]),
                "subcategories": [
                    {**sub, "total": money(sub["total"])}
                    for sub in expense["subcategories"].values()
                ],
            }
            for expense in expenses.values()
        ],
    }
