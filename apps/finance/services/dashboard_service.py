from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import F, Sum

from apps.finance.models import AccountsPayable, AccountsReceivable
from apps.finance.report_selectors import load_performance_inputs, pnl_report
from apps.finance.selectors import resolve_scope
from apps.finance.services.period_service import COMPANY_TZ, months_between
from apps.sales.models import SalesOrder
from core.models import Company


def dashboard_kpis(company: Company, start_date: date, end_date: date) -> dict[str, Any]:
    start = datetime.combine(start_date, time.min, tzinfo=COMPANY_TZ) - timedelta(microseconds=1)
    end = datetime.combine(end_date, time.max, tzinfo=COMPANY_TZ)
    months = months_between(start_date.isoformat()[:7], end_date.isoformat()[:7])

    entities = list(resolve_scope(company, "company"))
    inputs = load_performance_inputs(company, entities, months, calendar_window=(start, end))
    totals = {key: Decimal(0) for key in ("net", "gross_profit", "net_profit")}
    chart = []

    def money(value: Decimal) -> str:
        return format(value, "f") if value else "0"

    for month in months:
        report = pnl_report(
            company,
            {"scope": "company", "period": month},
            details=False,
            round_lines=False,
            _entities=entities,
            _inputs=inputs[month],
            _window=(start, end),
        )
        lines = {line["key"]: line["amount"] for line in report["lines"]}
        for key in totals:
            totals[key] += lines[key]
        chart.append(
            {
                "month": month,
                "revenue": money(lines["net"]),
                "expenses": money(lines["gross_profit"] - lines["net_profit"]),
            }
        )

    payable = AccountsPayable.objects.filter(company=company).exclude(
        status=AccountsPayable.PaymentStatus.PAID
    ).aggregate(total=Sum(F("total_amount") - F("paid_amount")))["total"] or Decimal(0)
    receivable = AccountsReceivable.objects.filter(
        company=company, status=AccountsReceivable.SettlementStatus.PENDING
    ).aggregate(total=Sum(F("expected_amount") - F("settled_amount")))["total"] or Decimal(0)
    orders = SalesOrder.objects.filter(
        company=company, confirmed_date__gt=start, confirmed_date__lte=end
    ).count()
    return {
        "total_revenue": money(totals["net"]),
        "total_expenses": money(totals["gross_profit"] - totals["net_profit"]),
        "gross_profit": money(totals["gross_profit"]),
        "net_profit": money(totals["net_profit"]),
        "outstanding_payables": money(payable),
        "outstanding_receivables": money(receivable),
        "total_orders": orders,
        "monthly_revenue": chart,
    }
