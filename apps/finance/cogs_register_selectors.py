from collections.abc import Iterable
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Q, Sum

from apps.finance.models import PeriodClose
from apps.finance.report_selectors import (
    _money,
    confirmed_sale_cogs,
    sales_opening_ends,
    sales_postings,
)
from apps.finance.selectors import (
    closed_entity_period,
    filter_scoped_entity,
    frozen_period_q,
    period_header,
    resolve_scope,
)
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.inventory.models import StockMovement
from apps.marketplace.models import MarketplaceConnection
from apps.sales.models import SalesOrder, SalesOrderItem
from core.models import Company
from core.selectors import get_or_not_found


def _dates(rows: Any, field: str, params: dict[str, Any]) -> Any:
    if "date_from" in params:
        start = datetime.combine(params["date_from"], time.min, tzinfo=COMPANY_TZ)
        rows = rows.filter(**{f"{field}__gte": start})
    if "date_to" in params:
        end = datetime.combine(params["date_to"] + timedelta(days=1), time.min, tzinfo=COMPANY_TZ)
        rows = rows.filter(**{f"{field}__lt": end})
    return rows


def _frozen_rows(
    rows: list[dict[str, Any]], date_key: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        value = row.get(date_key)
        date = datetime.fromisoformat(value).astimezone(COMPANY_TZ).date() if value else None
        if params.get("sku") and params["sku"].lower() not in (row.get("sku") or "").lower():
            continue
        if date is None and (params.get("date_from") or params.get("date_to")):
            continue
        if date is not None and params.get("date_from") and date < params["date_from"]:
            continue
        if date is not None and params.get("date_to") and date > params["date_to"]:
            continue
        result.append({**row, "status": PeriodClose.Status.CLOSED})
    return result


def _row_sort_key(row: dict[str, Any], date_key: str) -> tuple[bool, str, str]:
    value = row.get(date_key)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return (value is not None, value.astimezone(COMPANY_TZ).isoformat() if value else "", row["id"])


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
    if channel and channel not in SalesOrder.SourcePlatform.values:
        connection = get_or_not_found(
            MarketplaceConnection.objects.all(), "Channel not found", id=channel, company=company
        )
        channel = str(connection.pk)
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
    postings = [
        (channel_id, posting)
        for snapshot in frozen.values()
        for channel_id, posting in snapshot["summaries"].items()
    ] + [
        (channel_id, posting)
        for (_, channel_id), posting in sales_postings(company, live_entities, start, end).items()
    ]
    wallet_gross = Decimal(0)
    for channel_id, posting in postings:
        if not channel or channel_id == str(channel):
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
    frozen_rows = [
        row
        for snapshot in frozen.values()
        for row in _frozen_rows(snapshot["rows"], "confirmed", params)
    ]
    if channel:
        frozen_rows = [row for row in frozen_rows if row["channel"] == str(channel)]
    if not live_entities:
        frozen_rows.sort(key=lambda row: _row_sort_key(row, "confirmed"), reverse=True)
        return {
            **header,
            "summary": {key: _money(value) for key, value in totals.items()},
            "rows": frozen_rows,
        }
    rows = (
        SalesOrderItem.objects.filter(
            company=company,
            business_entity__in=live_entities,
            sales_order__confirmed_date__gt=start,
            sales_order__confirmed_date__lte=end,
        )
        .select_related("sales_order__sales_channel", "product_variant__product")
        .prefetch_related("cogs_details")
        .annotate(returned_cogs=Sum("salesreturnitem__reversed_cogs_total"))
    )
    for entity_id, opening_end in sales_opening_ends(company, live_entities).items():
        rows = rows.exclude(
            Q(business_entity_id=entity_id) & Q(sales_order__confirmed_date__lte=opening_end)
        )
    if channel in SalesOrder.SourcePlatform.values:
        rows = rows.filter(
            sales_order__sales_channel__isnull=True, sales_order__source_platform=channel
        )
    elif channel:
        rows = rows.filter(sales_order__sales_channel_id=channel)
    if params.get("sku"):
        rows = rows.filter(product_variant__sku_variant_code__icontains=params["sku"])
    rows = _dates(rows, "sales_order__confirmed_date", params)
    if not frozen_rows:
        return {
            **header,
            "summary": {key: _money(value) for key, value in totals.items()},
            "rows": rows.order_by("-sales_order__confirmed_date", "-id"),
        }
    statuses = {item["entity"]: item["status"] for item in header["statuses"]}
    combined = frozen_rows + cogs_sales_rows(rows, statuses)
    combined.sort(key=lambda row: _row_sort_key(row, "confirmed"), reverse=True)
    return {
        **header,
        "summary": {key: _money(value) for key, value in totals.items()},
        "rows": combined,
    }


def cogs_sales_rows(
    page: Iterable[SalesOrderItem | dict[str, Any]], status_by_entity: dict[str, str]
) -> list[dict[str, Any]]:
    rows = []
    for item in page:
        if isinstance(item, dict):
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
                "confirmed": order.confirmed_date,
                "order_id": str(order.id),
                "order_number": order.order_number,
                "channel": str(getattr(order, "sales_channel_id"))
                if getattr(order, "sales_channel_id")
                else order.source_platform,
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
            cdate__gt=start,
            cdate__lte=end,
        )
        .select_related("product_variant__product")
        .order_by("-cdate", "-id")
    )
    if params.get("sku"):
        movements = movements.filter(product_variant__sku_variant_code__icontains=params["sku"])
    movements = _dates(movements, "cdate", params)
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
                        "date": movement.cdate,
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
