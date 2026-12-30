from collections.abc import Iterable
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import prefetch_related_objects

from apps.finance.models import PeriodClose, RecapTransaction
from apps.finance.report_selectors import (
    CogsEvent,
    SalesEvent,
    _income_entries,
    _money,
    _sales_inputs,
    confirmed_sale_cogs,
    counted_sale_items,
    sales_events,
    sales_postings,
)
from apps.finance.selectors import (
    closed_entity_period,
    filter_scoped_entity,
    frozen_period_q,
    period_header,
    resolve_scope,
)
from apps.finance.services.go_live_wallet_service import go_live_wallet_sales
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.inventory.models import StockMovement
from apps.marketplace.models import MarketplaceConnection
from apps.marketplace.selectors import get_company_channel
from apps.sales.models import SalesOrderItem, SalesReturnItem
from core.models import Company


def _dates(rows: Any, field: str, params: dict[str, Any]) -> Any:
    if "date_from" in params:
        start = datetime.combine(params["date_from"], time.min, tzinfo=COMPANY_TZ)
        rows = rows.filter(**{f"{field}__gte": start})
    if "date_to" in params:
        end = datetime.combine(params["date_to"] + timedelta(days=1), time.min, tzinfo=COMPANY_TZ)
        rows = rows.filter(**{f"{field}__lt": end})
    return rows


def _matches(sku: str | None, moment: datetime | None, params: dict[str, Any]) -> bool:
    if params.get("sku") and params["sku"].lower() not in (sku or "").lower():
        return False
    if moment is None:
        return not (params.get("date_from") or params.get("date_to"))
    date = moment.astimezone(COMPANY_TZ).date()
    return not (params.get("date_from") and date < params["date_from"]) and not (
        params.get("date_to") and date > params["date_to"]
    )


def _frozen_rows(
    rows: list[dict[str, Any]], date_key: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        value = row.get(date_key)
        if _matches(row.get("sku"), datetime.fromisoformat(value) if value else None, params):
            result.append({**row, "status": PeriodClose.Status.CLOSED})
    return result


def _row_sort_key(row: dict[str, Any], date_key: str) -> tuple[bool, str, str]:
    value = row.get(date_key)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return (value is not None, value.astimezone(COMPANY_TZ).isoformat() if value else "", row["id"])


def _sales_row_key(row: SalesOrderItem | dict[str, Any]) -> tuple[bool, str, str]:
    if isinstance(row, SalesOrderItem):
        row = {"id": str(row.id), "occurred_at": row.sales_order.confirmed_date}
    return _row_sort_key(row, "occurred_at")


def _event_money(amount: Decimal) -> str:
    text = _money(amount)
    return "0" if text == "-0" else text


def _event_row(record: SalesEvent) -> dict[str, Any]:
    source = record.source
    row_id = str(source.pk)
    sku = None
    quantity = 0
    order = None
    if isinstance(source, SalesOrderItem):
        # The sale row of the same item already uses the bare id.
        row_id = f"{source.pk}-cancellation"
        order = source.sales_order
        sku = source.product_variant.sku_variant_code
        quantity = -source.quantity
    elif isinstance(source, SalesReturnItem):
        order = source.sales_order_item.sales_order
        sku = source.sales_order_item.product_variant.sku_variant_code
        quantity = -source.quantity
    elif not isinstance(source, RecapTransaction):
        order = source.sales_order
    return {
        "id": row_id,
        "event": record.event,
        "occurred_at": record.occurred_at,
        "confirmed": order.confirmed_date if order else None,
        "order_id": str(order.pk) if order else None,
        "order_number": order.order_number if order else None,
        "marketplace_order_number": order.marketplace_order_number if order else None,
        "channel": record.channel,
        "sku": sku,
        "quantity": quantity,
        "cogs_per_unit": _event_money(record.cogs / quantity) if quantity else "0",
        "cogs": _event_money(record.cogs),
        "gross": _event_money(record.gross),
        "refund": _event_money(record.refund) if record.event == CogsEvent.REFUND else None,
        "fifo_layers": [],
        "fifo_layers_complete": True,
        "entity": record.entity,
    }


def cogs_sales_listing(company: Company, params: dict[str, Any]) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"]))
    close = (
        closed_entity_period(company, entities[0], params["period"])
        if params["scope"].startswith("entity:") and len(entities) == 1
        else None
    )
    header = period_header(
        company, params["scope"], params["period"], entities, close=close, close_checked=True
    )
    entities = filter_scoped_entity(company, entities, params.get("entity"))
    start, end = period_bounds(company, params["period"])
    channel = params.get("channel")
    channel_keys: set[str] | None = None
    if channel in dict(MarketplaceConnection.PLATFORM_CHOICES):
        connections = MarketplaceConnection.objects.filter(company=company, platform=channel)
        # Frozen periods may be keyed by the platform name itself instead of a channel id.
        channel_keys = {channel, *map(str, connections.values_list("pk", flat=True))}
    elif channel:
        channel_keys = {str(get_company_channel(company, channel).pk)}
    keys = (
        "confirmed_gross",
        "confirmed_cogs",
        "cancellation_gross",
        "cancellation_cogs",
        "returned_cogs",
        "pre_go_live_release_gross",
        "pre_go_live_release_cogs",
        "refunds",
    )
    totals = {key: Decimal(0) for key in keys}
    closes = PeriodClose.objects.filter(
        frozen_period_q(),
        company=company,
        business_entity__in=entities,
        period=params["period"],
    )
    frozen = {
        str(item.business_entity.pk): item.snapshot["cogs_sales"]
        for item in closes.select_related("business_entity")
        if "cogs_sales" in item.snapshot
    }
    live_entities = [entity for entity in entities if str(entity.id) not in frozen]
    live_ids = {str(entity.id) for entity in live_entities}
    inputs = _sales_inputs(company, live_entities, start, end)
    income = list(_income_entries(company, live_entities, start, end))
    wallet = list(go_live_wallet_sales(company, live_entities, start, end))
    inputs["wallet"] = [
        {
            "cash_account__business_entity_id": getattr(line.cash_account, "business_entity_id"),
            "go_live_sales_channel_id": getattr(line, "go_live_sales_channel_id"),
            "total": line.amount,
        }
        for line in wallet
    ]
    postings = [
        (channel_id, posting)
        for snapshot in frozen.values()
        for channel_id, posting in snapshot["summaries"].items()
    ] + [
        (channel_id, posting)
        for (_, channel_id), posting in sales_postings(
            company, live_entities, start, end, income_entries=income, _inputs=inputs
        ).items()
    ]
    wallet_gross = Decimal(0)
    for channel_id, posting in postings:
        if channel_keys is None or channel_id in channel_keys:
            for key in keys:
                if posting.get(key) is not None:
                    totals[key] += Decimal(posting[key])
            if posting.get("go_live_wallet_gross") is not None:
                wallet_gross += Decimal(posting["go_live_wallet_gross"])
    totals["gross"] = sum(
        (
            totals[key]
            for key in ("confirmed_gross", "cancellation_gross", "pre_go_live_release_gross")
        ),
        wallet_gross,
    )
    totals["cogs"] = sum(
        (
            totals[key]
            for key in (
                "confirmed_cogs",
                "cancellation_cogs",
                "returned_cogs",
                "pre_go_live_release_cogs",
            )
        ),
        Decimal(0),
    )
    # Snapshots frozen before events existed hold sale rows only, and older ones no typed number.
    frozen_rows = _frozen_rows(
        [
            {
                "event": CogsEvent.SALE,
                "occurred_at": row.get("confirmed"),
                "refund": None,
                "marketplace_order_number": None,
                **row,
            }
            for snapshot in frozen.values()
            for row in snapshot["rows"]
        ],
        "occurred_at",
        params,
    )
    rows: list[SalesOrderItem | dict[str, Any]] = [
        row for row in frozen_rows if channel_keys is None or row["channel"] in channel_keys
    ]

    for _, item in counted_sale_items(inputs["items"], live_ids, inputs["opening_ends"]):
        order = item.sales_order
        if channel_keys is not None and str(order.sales_channel.pk) not in channel_keys:
            continue
        if _matches(item.product_variant.sku_variant_code, order.confirmed_date, params):
            rows.append(item)

    events = list(sales_events(company, live_ids, inputs, income))
    events.extend(
        SalesEvent(
            CogsEvent.PRE_GO_LIVE_RELEASE,
            str(getattr(line.cash_account, "business_entity_id")),
            str(getattr(line, "go_live_sales_channel_id")),
            line.occurred_at,
            line,
            gross=line.amount,
        )
        for line in wallet
    )
    for record in events:
        if channel_keys is not None and record.channel not in channel_keys:
            continue
        row = _event_row(record)
        if _matches(row["sku"], record.occurred_at, params):
            rows.append(row)

    rows.sort(key=_sales_row_key, reverse=True)
    return {
        **header,
        "summary": {key: _money(value) for key, value in totals.items()},
        "rows": rows,
    }


def cogs_sales_rows(
    page: Iterable[SalesOrderItem | dict[str, Any]], status_by_entity: dict[str, str]
) -> list[dict[str, Any]]:
    page = list(page)
    prefetch_related_objects(
        [item for item in page if isinstance(item, SalesOrderItem)], "cogs_details"
    )
    rows = []
    for item in page:
        if isinstance(item, dict):
            if "status" not in item:
                item = {**item, "status": status_by_entity[item["entity"]]}
            rows.append(item)
            continue
        order = item.sales_order
        cost = confirmed_sale_cogs(item, getattr(item, "returned_cogs") or Decimal(0))
        layers = list(item.cogs_details.all())
        snapshot = (
            [entry for entry in order.cancellation_cogs if entry.get("item_id") == str(item.id)]
            if order.cancelled_date
            else []
        )
        if snapshot:
            fifo_layers: list[dict[str, Any]] = [
                {
                    "id": str(entry["layer_id"]),
                    "quantity": entry["quantity"],
                    "cogs_per_unit": _money(Decimal(entry["total_cost"]) / entry["quantity"]),
                    "cogs": _money(Decimal(entry["total_cost"])),
                }
                for entry in snapshot
                if entry.get("layer_id") and entry.get("quantity") and "total_cost" in entry
            ]
            complete = (
                len(fifo_layers) == len(snapshot)
                and sum(layer["quantity"] for layer in fifo_layers) == item.quantity
            )
        else:
            fifo_layers = [
                {
                    "id": str(getattr(detail, "product_cogs_id")),
                    "quantity": detail.quantity_consumed,
                    "cogs_per_unit": _money(detail.cogs_per_unit),
                    "cogs": _money(detail.total_cogs),
                }
                for detail in layers
            ]
            complete = sum(layer.quantity_consumed for layer in layers) == item.quantity
        rows.append(
            {
                "id": str(item.id),
                "event": CogsEvent.SALE,
                "occurred_at": order.confirmed_date,
                "refund": None,
                "confirmed": order.confirmed_date,
                "order_id": str(order.id),
                "order_number": order.order_number,
                "marketplace_order_number": order.marketplace_order_number,
                "channel": str(getattr(order, "sales_channel_id")),
                "sku": item.product_variant.sku_variant_code,
                "quantity": item.quantity,
                "cogs_per_unit": _money(cost / item.quantity) if item.quantity else "0",
                "cogs": _money(cost),
                "gross": _money(item.line_total),
                "fifo_layers": fifo_layers,
                "fifo_layers_complete": complete,
                "entity": str(getattr(item, "business_entity_id")),
                "status": status_by_entity[str(getattr(item, "business_entity_id"))],
            }
        )
    return rows


def cogs_endorse_listing(company: Company, params: dict[str, Any]) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"]))
    close = (
        closed_entity_period(company, entities[0], params["period"])
        if params["scope"].startswith("entity:") and len(entities) == 1
        else None
    )
    header = period_header(
        company, params["scope"], params["period"], entities, close=close, close_checked=True
    )
    statuses = {status["entity"]: status["status"] for status in header["statuses"]}
    entities = filter_scoped_entity(company, entities, params.get("entity"))
    selected_entities = {str(entity.id) for entity in entities}
    closes = PeriodClose.objects.filter(
        frozen_period_q(),
        company=company,
        business_entity__in=entities,
        period=params["period"],
    )
    frozen = {
        str(item.business_entity.pk): item.snapshot["cogs_endorse"]
        for item in closes.select_related("business_entity")
        if "cogs_endorse" in item.snapshot
    }
    selected_entities -= frozen.keys()
    start, end = period_bounds(company, params["period"])
    movements = (
        StockMovement.objects.filter(
            company=company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            occurred_at__gt=start,
            occurred_at__lte=end,
        )
        .select_related("product_variant__product")
        .order_by("-occurred_at", "-id")
    )
    if params.get("sku"):
        movements = movements.filter(product_variant__sku_variant_code__icontains=params["sku"])
    movements = _dates(movements, "occurred_at", params)
    rows = [
        row
        for snapshot in frozen.values()
        for row in _frozen_rows(snapshot["rows"], "date", params)
    ]
    for movement in movements:
        for valuation in movement.valuation_by_entity:
            entity = valuation["entity_id"]
            if entity in selected_entities:
                rows.append(
                    {
                        "id": f"{movement.id}:{entity}",
                        "date": movement.occurred_at,
                        "sku": movement.product_variant.sku_variant_code,
                        "item": movement.product_variant.product.name,
                        "quantity": -valuation["quantity"],
                        "cogs": _money(-Decimal(valuation["amount"])),
                        "notes": movement.note,
                        "entity": entity,
                        "status": statuses[entity],
                    }
                )
    rows.sort(key=lambda row: _row_sort_key(row, "date"), reverse=True)
    return {**header, "rows": rows}
