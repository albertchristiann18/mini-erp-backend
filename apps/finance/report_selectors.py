from collections import defaultdict
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.db.models import Case, DecimalField, F, Q, Sum, When
from django.db.models.query import QuerySet

from apps.finance.models import PeriodClose, RecapCategory, RecapTransaction, ShopeeIncomeEntry
from apps.finance.selectors import closed_entity_period, period_header, resolve_scope
from apps.finance.services.period_service import period_bounds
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


def _money(amount: Decimal) -> str:
    return str(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def confirmed_sale_cogs(item: SalesOrderItem, returned_cogs: Decimal | None) -> Decimal:
    if item.sales_order.cancelled_date:
        return sum(
            (
                Decimal(entry["total_cost"])
                for entry in item.sales_order.cancellation_cogs
                if entry["item_id"] == str(item.id)
            ),
            ZERO,
        )
    return item.actual_cogs_total + (returned_cogs or ZERO)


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


def sales_postings(
    company: Company,
    entities: list[BusinessEntity],
    start: datetime,
    end: datetime,
    *,
    income_entries: QuerySet[ShopeeIncomeEntry] | None = None,
) -> dict[tuple[str, str], dict[str, Decimal]]:
    entity_ids = {str(entity.id) for entity in entities}
    opening_ends = sales_opening_ends(company, entities)
    postings: dict[tuple[str, str], dict[str, Decimal]] = {}

    def channel(entity: str, channel_id: str) -> dict[str, Decimal]:
        return postings.setdefault((entity, channel_id), defaultdict(Decimal))

    items = (
        SalesOrderItem.objects.filter(
            company=company,
            business_entity__in=entities,
            sales_order__confirmed_date__gt=start,
            sales_order__confirmed_date__lte=end,
        )
        .select_related("sales_order__sales_channel", "business_entity")
        .annotate(returned_cogs=Sum("salesreturnitem__reversed_cogs_total"))
    )
    for item in items:
        if item.business_entity is None:
            continue
        entity = str(item.business_entity.pk)
        order = item.sales_order
        if (
            order.confirmed_date
            and entity in opening_ends
            and order.confirmed_date <= opening_ends[entity]
        ):
            continue
        card = channel(
            entity, str(order.sales_channel.pk if order.sales_channel else order.source_platform)
        )
        card["confirmed_gross"] += item.line_total
        card["confirmed_cogs"] += confirmed_sale_cogs(item, item.returned_cogs)

    cancelled = SalesOrderItem.objects.filter(
        company=company,
        business_entity__in=entities,
        sales_order__cancelled_date__gt=start,
        sales_order__cancelled_date__lte=end,
        sales_order__confirmed_date__isnull=False,
    ).select_related("sales_order__sales_channel", "business_entity")
    for cancelled_item in cancelled:
        if cancelled_item.business_entity is None:
            continue
        entity = str(cancelled_item.business_entity.pk)
        order = cancelled_item.sales_order
        if (
            order.confirmed_date
            and entity in opening_ends
            and order.confirmed_date <= opening_ends[entity]
        ):
            continue
        card = channel(
            entity, str(order.sales_channel.pk if order.sales_channel else order.source_platform)
        )
        card["cancellation_gross"] -= cancelled_item.line_total
        card["cancellation_cogs"] -= sum(
            (
                Decimal(entry["total_cost"])
                for entry in order.cancellation_cogs
                if entry["item_id"] == str(cancelled_item.id)
            ),
            ZERO,
        )

    returns = (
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
    )
    for returned in returns:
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
            and order.sales_channel
            and order.sales_channel.company.pk == company.pk
            and order.sales_channel.business_entity
        ):
            entity = str(order.sales_channel.business_entity.pk)
        else:
            continue
        if entity in entity_ids:
            channel(
                entity,
                str(order.sales_channel.pk if order.sales_channel else order.source_platform),
            )["refunds"] += returned.refund_amount

    for return_item in SalesReturnItem.objects.filter(
        company=company,
        sales_order_item__business_entity__in=entities,
        sales_return__return_date__gt=start,
        sales_return__return_date__lte=end,
        sales_return__status=SalesReturn.ReturnStatus.RECEIVED,
    ).select_related(
        "sales_order_item__business_entity", "sales_order_item__sales_order__sales_channel"
    ):
        if return_item.sales_order_item.business_entity is None:
            continue
        order = return_item.sales_order_item.sales_order
        channel(
            str(return_item.sales_order_item.business_entity.pk),
            str(order.sales_channel.pk if order.sales_channel else order.source_platform),
        )["returned_cogs"] -= return_item.reversed_cogs_total

    if income_entries is None:
        income_entries = _income_entries(company, entities, start, end)
    for entry in income_entries:
        entity = str(entry.business_entity.pk)
        if (
            "marketplace_fee" in entry.payload
            and entry.sales_order
            and entry.sales_order.confirmed_date
            and entity in opening_ends
            and entry.sales_order.confirmed_date <= opening_ends[entity]
        ):
            card = channel(entity, str(entry.channel.pk))
            card["pre_go_live_release_gross"] += Decimal(entry.payload["gross"])
            card["pre_go_live_release_cogs"] += entry.historical_cogs or ZERO
    return postings


def pnl_report(
    company: Company, params: dict[str, Any], *, details: bool, round_lines: bool = True
) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"]))
    if params["scope"].startswith("entity:") and len(entities) == 1:
        close = closed_entity_period(company, entities[0], params["period"])
        if close:
            key = "income_statement" if round_lines else "income_statement_exact"
            statement = close.snapshot.get(key)
            sales_expenses = close.snapshot.get("sales_expenses")
            if isinstance(statement, dict) and isinstance(sales_expenses, dict):
                lines = statement["lines"]
                if not round_lines:
                    lines = [
                        {
                            **line,
                            "amount": Decimal(line["amount"]),
                            "entities": [
                                {**row, "amount": Decimal(row["amount"])}
                                for row in line["entities"]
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
    start, end = period_bounds(company, params["period"])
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

    income_entries = _income_entries(company, entities, start, end)
    for (entity, channel_id), posting in sales_postings(
        company, entities, start, end, income_entries=income_entries
    ).items():
        values[entity]["cogs"] += sum(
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
        if any(
            key in posting
            for key in (
                "confirmed_gross",
                "cancellation_gross",
                "refunds",
                "pre_go_live_release_gross",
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
                    )
                ),
                ZERO,
            )
            card["refunds"] += posting.get("refunds", ZERO)

    for movement in StockMovement.objects.filter(
        company=company,
        reason=StockMovement.AdjustmentReason.ENDORSE,
        cdate__gt=start,
        cdate__lte=end,
    ):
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
    for row in corrections:
        entity = str(row.cash_account.business_entity.pk)
        if row.shopee_income_entry is None:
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
    rows = RecapTransaction.objects.filter(
        company=company,
        cash_account__business_entity__in=entities,
        occurred_at__gt=start,
        occurred_at__lte=end,
        category__in=expenses.keys(),
    ).exclude(
        category=RecapCategory.OPERATIONAL,
        label="Return Cost",
        shopee_income_entry__source_key__startswith="order:",
    )
    signed = Case(
        When(direction=RecapTransaction.Direction.OUT, then=F("amount")),
        default=-F("amount"),
        output_field=DecimalField(max_digits=28, decimal_places=2),
    )
    for aggregate in rows.values("cash_account__business_entity_id", "category").annotate(
        total=Sum(signed)
    ):
        entity = str(aggregate["cash_account__business_entity_id"])
        values[entity][aggregate["category"]] += aggregate["total"]
        expenses[aggregate["category"]]["total"] += aggregate["total"]
    if details:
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
                    "amount": _money(amount),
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
                    key: _money(card[key])
                    for key in ("gross", "refunds", "seller_vouchers", "pph22", "return_cost")
                },
                "marketplace_fee": {
                    "total": _money(card["marketplace_fee"]),
                    "items": [
                        {"name": name, "amount": _money(amount)}
                        for name, amount in card["fee_items"].items()
                    ],
                },
                "net": _money(net),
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
        **period_header(company, params["scope"], params["period"], entities),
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
                "total": _money(expense["total"]),
                "subcategories": [
                    {**sub, "total": _money(sub["total"])}
                    for sub in expense["subcategories"].values()
                ],
            }
            for expense in expenses.values()
        ],
    }
