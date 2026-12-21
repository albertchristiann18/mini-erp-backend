import json
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder

from apps.marketplace.models import BusinessEntity
from core.models import Company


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
    position = financial_position_report(company, params, snapshot=snapshot)
    income = pnl_report(company, params, details=False)
    details = pnl_report(company, params, details=True)
    exact = pnl_report(company, params, details=False, round_lines=False)
    sales = cogs_sales_listing(company, params)
    start, end = period_bounds(company, period)
    snapshot.update(
        period_bounds={"start": start.isoformat(), "end": end.isoformat()},
        financial_position={
            key: position[key]
            for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
        },
        income_statement={"lines": income["lines"]},
        sales_expenses={key: details[key] for key in ("channels", "expenses")},
        income_statement_exact={"lines": exact["lines"]},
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
