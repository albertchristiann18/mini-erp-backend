from decimal import Decimal
from typing import Any

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.finance.models import PeriodClose, RecapCategory
from apps.finance.report_selectors import ZERO, _money, load_performance_inputs, pnl_report
from apps.finance.selectors import frozen_period_q, resolve_scope
from apps.finance.services.openings_service import OPENINGS_REQUIRED, OpeningsConflict
from apps.finance.services.period_service import (
    MAX_REPORT_MONTHS,
    _shift,
    months_between,
    period_for,
)
from apps.marketplace.models import BusinessEntity
from core.models import Company

COMPONENTS = (
    "net",
    "cogs_sales",
    "cogs_endorse",
    "operational",
    "marketing",
    "salary",
    "other_expense",
    "interest",
    "pl",
    "cogs",
    "exp_interest",
)
RATIOS = COMPONENTS[1:8]
SALES_COGS = ("confirmed_cogs", "cancellation_cogs", "returned_cogs", "pre_go_live_release_cogs")


def _month_shift(month: str, delta: int) -> str:
    year, number = _shift(int(month[:4]), int(month[5:]), delta)
    return f"{year:04d}-{number:02d}"


def _ratio(numerator: Decimal, denominator: Decimal) -> str:
    return str(numerator / denominator if numerator and denominator else ZERO)


def _month_row(month: str, values: dict[str, Any], previous: Decimal) -> dict[str, Any]:
    gross = values["gross"]
    return {
        "month": month,
        "gross": None if gross is None else _money(gross),
        "net": _money(values["net"]),
        "cogs": _money(values["cogs"]),
        "exp_interest": _money(values["exp_interest"]),
        "pl": _money(values["pl"]),
        "pl_pct": _ratio(values["pl"], values["net"]),
        "growth": str(values["growth"])
        if values.get("growth") is not None
        else format(Decimal(_ratio(values["net"] - previous, previous)).normalize(), "f"),
        "retroloaded": values["retroloaded"],
    }


def _ratio_row(month: str, values: dict[str, Any]) -> dict[str, Any]:
    return {"month": month, **{key: _ratio(values[key], values["net"]) for key in RATIOS}}


def _components(
    entity: BusinessEntity, close: PeriodClose | None, report: dict[str, Any]
) -> dict[str, Any]:
    if close and close.snapshot.get("retroloaded"):
        values = {key: Decimal(close.snapshot["pnl_performance"][key]) for key in COMPONENTS[:9]}
        values["cogs"] = Decimal(
            close.snapshot["pnl_performance"].get(
                "cogs", values["cogs_sales"] + values["cogs_endorse"]
            )
        )
        values["exp_interest"] = Decimal(
            close.snapshot["pnl_performance"].get(
                "exp_interest", sum((values[key] for key in RATIOS[2:]), ZERO)
            )
        )
        return {
            **values,
            "gross": None,
            "growth": close.snapshot["pnl_performance"].get("growth"),
            "retroloaded": True,
        }
    if close:
        statement = (
            close.snapshot.get("income_statement_exact") or close.snapshot["income_statement"]
        )
        lines = {line["key"]: Decimal(line["amount"]) for line in statement["lines"]}
        postings = close.snapshot["cogs_sales"]["summaries"].values()
        cogs_sales = sum(
            (Decimal(posting.get(key, ZERO)) for posting in postings for key in SALES_COGS), ZERO
        )
    else:
        entity_id = str(entity.pk)
        lines = {
            line["key"]: next(
                row["amount"] for row in line["entities"] if row["entity"] == entity_id
            )
            for line in report["lines"]
        }
        cogs_sales = report["_cogs_sales"][entity_id]
    return {
        "gross": lines["gross"],
        "net": lines["net"],
        "cogs_sales": cogs_sales,
        "cogs_endorse": lines["cogs"] - cogs_sales,
        "operational": lines[RecapCategory.OPERATIONAL],
        "marketing": lines[RecapCategory.MARKETING],
        "salary": lines[RecapCategory.SALARY],
        "other_expense": lines[RecapCategory.OTHERS],
        "interest": lines[RecapCategory.LOAN_INTEREST],
        "pl": lines["net_profit"],
        "cogs": lines["cogs"],
        "exp_interest": sum(
            (
                lines[key]
                for key in (
                    RecapCategory.OPERATIONAL,
                    RecapCategory.MARKETING,
                    RecapCategory.SALARY,
                    RecapCategory.OTHERS,
                    RecapCategory.LOAN_INTEREST,
                )
            ),
            ZERO,
        ),
        "retroloaded": False,
    }


def pnl_performance_report(company: Company, params: dict[str, Any]) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"]))
    end = params.get("to") or period_for(company, timezone.now())
    start = params.get("from") or _month_shift(end, -11)
    if start < "0001-03" or start > end:
        raise ValidationError({"from": "Must be a supported month on or before to."})
    count = (int(end[:4]) - int(start[:4])) * 12 + int(end[5:]) - int(start[5:]) + 1
    if count > MAX_REPORT_MONTHS:
        raise ValidationError({"to": f"The range cannot exceed {MAX_REPORT_MONTHS} months."})
    months = months_between(start, end)
    prior = _month_shift(start, -1)
    closes = {
        (str(getattr(close, "business_entity_id")), close.period): close
        for close in PeriodClose.objects.filter(
            frozen_period_q(),
            company=company,
            business_entity__in=entities,
            period__in=[prior, *months],
        )
    }
    openings = set(
        str(entity_id)
        for entity_id in PeriodClose.objects.filter(
            business_entity__in=entities, is_opening=True
        ).values_list("business_entity_id", flat=True)
    )
    for entity in entities:
        if str(entity.pk) not in openings and any(
            not (close := closes.get((str(entity.pk), month)))
            or not close.snapshot.get("retroloaded")
            for month in months
        ):
            raise OpeningsConflict(OPENINGS_REQUIRED)

    prior_entities = [
        entity
        for entity in entities
        if str(entity.pk) in openings or (str(entity.pk), prior) in closes
    ]
    live_months = [
        month
        for month, selected in [(prior, prior_entities), *((month, entities) for month in months)]
        if any((str(entity.pk), month) not in closes for entity in selected)
    ]
    inputs = load_performance_inputs(company, entities, live_months)

    def month_components(month: str, selected: list[BusinessEntity]) -> dict[str, dict[str, Any]]:
        live = [entity for entity in selected if (str(entity.pk), month) not in closes]
        report = (
            pnl_report(
                company,
                {"scope": params["scope"], "period": month},
                details=False,
                round_lines=False,
                _entities=live,
                _inputs=inputs[month],
            )
            if live
            else {}
        )
        return {
            str(entity.pk): _components(entity, closes.get((str(entity.pk), month)), report)
            for entity in selected
        }

    prior_values = month_components(prior, prior_entities)
    previous: dict[str, Decimal] = {}
    for entity in entities:
        entity_id = str(entity.pk)
        previous[entity_id] = prior_values[entity_id]["net"] if entity_id in prior_values else ZERO

    output_months = []
    output_ratios = []
    for month in months:
        values = month_components(month, entities)
        rows = [values[str(entity.pk)] for entity in entities]
        totals: dict[str, Any] = {key: sum((row[key] for row in rows), ZERO) for key in COMPONENTS}
        totals["gross"] = (
            None
            if any(row["gross"] is None for row in rows)
            else sum((row["gross"] for row in rows), ZERO)
        )
        totals["retroloaded"] = any(row["retroloaded"] for row in rows)
        if params["scope"].startswith("entity:") and rows:
            totals["growth"] = rows[0].get("growth")
        month_row = _month_row(month, totals, sum(previous.values(), ZERO))
        ratio_row = _ratio_row(month, totals)
        if not params["scope"].startswith("entity:"):
            month_row["entities"] = [
                {"entity": str(entity.pk), **_month_row(month, row, previous[str(entity.pk)])}
                for entity, row in zip(entities, rows, strict=True)
            ]
            ratio_row["entities"] = [
                {"entity": str(entity.pk), **_ratio_row(month, row)}
                for entity, row in zip(entities, rows, strict=True)
            ]
        output_months.append(month_row)
        output_ratios.append(ratio_row)
        previous = {str(entity.pk): row["net"] for entity, row in zip(entities, rows, strict=True)}
    return {
        "scope": params["scope"],
        "from": start,
        "to": end,
        "months": output_months,
        "ratios": output_ratios,
    }
