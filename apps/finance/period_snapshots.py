import json
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder

from apps.marketplace.models import BusinessEntity
from core.models import Company


def _round_report(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {name: _round_report(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_round_report(item) for item in value]
    if value is not None and key in {
        "amount",
        "total",
        "gross",
        "refunds",
        "seller_vouchers",
        "pph22",
        "return_cost",
        "net",
        "opening",
        "net_profit",
        "adjustment_inventory",
        "closing",
    }:
        return str(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return value


def build_period_snapshot(company: Company, entity: BusinessEntity, period: str) -> dict[str, Any]:
    from apps.finance.cogs_register_selectors import (
        cogs_endorse_listing,
        cogs_sales_listing,
        cogs_sales_rows,
    )
    from apps.finance.financial_position_report import financial_position_report
    from apps.finance.recap_snapshots import build_recap_snapshot
    from apps.finance.report_selectors import pnl_report, sales_postings
    from apps.finance.services.period_service import period_bounds

    params = {"scope": f"entity:{entity.pk}", "period": period}
    snapshot: dict[str, Any] = {}
    exact_details = pnl_report(company, params, details=True, round_lines=False)
    net_profit = next(
        line["amount"] for line in exact_details["lines"] if line["key"] == "net_profit"
    )
    exact_position = financial_position_report(
        company, params, snapshot=snapshot, exact=True, net_profit=Decimal(net_profit)
    )
    position = _round_report(exact_position)
    details = _round_report(exact_details)
    sales = cogs_sales_listing(company, params)
    start, end = period_bounds(company, period)
    snapshot.update(
        period_bounds={"start": start.isoformat(), "end": end.isoformat()},
        financial_position={
            key: position[key]
            for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
        },
        financial_position_exact={
            key: exact_position[key]
            for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
        },
        income_statement={"lines": details["lines"]},
        sales_expenses={key: details[key] for key in ("channels", "expenses")},
        sales_expenses_exact={key: exact_details[key] for key in ("channels", "expenses")},
        income_statement_exact={"lines": exact_details["lines"]},
        recap=build_recap_snapshot(company, entity, period),
        cogs_sales={
            "rows": cogs_sales_rows(sales["rows"], {str(entity.pk): "CLOSED"}),
            "summaries": {
                channel: posting
                for (_, channel), posting in sales_postings(company, [entity], start, end).items()
            },
        },
        cogs_endorse={"rows": cogs_endorse_listing(company, params)["rows"]},
    )
    return dict(json.loads(json.dumps(snapshot, cls=DjangoJSONEncoder)))
