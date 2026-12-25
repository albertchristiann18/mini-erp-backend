from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Q
from rest_framework.exceptions import ValidationError

from apps.finance.models import (
    CashAccount,
    PeriodClose,
    PeriodCloseBalance,
    RecapTransaction,
    Subcategory,
)
from apps.finance.selectors import (
    _money_sum,
    _signed,
    closed_entity_period,
    filter_scoped_entity,
    frozen_period_q,
    get_company_cash_account,
    period_header,
    recap_listing,
    resolve_scope,
)
from apps.finance.serializers import RecapRowSerializer
from apps.finance.services.openings_service import ZERO, require_openings
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.marketplace.models import BusinessEntity
from core.models import Company
from core.selectors import get_or_not_found


def _sort_rows(rows: list, *, reverse: bool) -> None:
    rows.sort(key=lambda row: str(row.get("id") or ""))
    rows.sort(key=lambda row: row.get("occurred_at") or "", reverse=reverse)
    rows.sort(key=lambda row: row.get("occurred_at") is None)


def build_recap_snapshot(company: Company, entity: BusinessEntity, period: str) -> dict[str, Any]:
    start, _ = period_bounds(company, period)
    accounts = CashAccount.objects.filter(company=company, business_entity=entity)
    balances = (
        PeriodCloseBalance.objects.filter(
            cash_account__in=accounts, period_close__period__lt=period
        )
        .select_related("period_close", "cash_account")
        .order_by("cash_account_id", "-period_close__period")
    )
    openings = {str(account.pk): ZERO for account in accounts}
    limits: dict[str, datetime] = {}
    seen = set()
    for balance in balances:
        account = str(balance.cash_account.pk)
        if account not in seen:
            seen.add(account)
            openings[account] = balance.amount
            limits[account] = period_bounds(company, balance.period_close.period)[1]
    movement_filter = Q(pk__in=[])
    for account in openings:
        condition = Q(cash_account_id=account, occurred_at__lte=start)
        if account in limits:
            condition &= Q(occurred_at__gt=limits[account])
        movement_filter |= condition
    movements = (
        RecapTransaction.objects.filter(company=company)
        .filter(movement_filter)
        .values("cash_account_id")
        .annotate(net=_money_sum(_signed()))
    )
    for movement in movements:
        openings[str(movement["cash_account_id"])] += movement["net"]
    listing = recap_listing(company, {"scope": f"entity:{entity.pk}", "period": period})
    return {
        "rows": list(RecapRowSerializer(listing["rows"], many=True).data),
        "openings": {account: str(amount) for account, amount in openings.items()},
    }


def frozen_recap_listing(company: Company, params: dict[str, Any]) -> dict[str, Any] | None:
    if not params["scope"].startswith("entity:"):
        entities = list(resolve_scope(company, params["scope"]))
        header = period_header(company, params["scope"], params["period"], entities)
        entities = filter_scoped_entity(company, entities, params.get("entity"))
        if params.get("account"):
            scoped_account = get_company_cash_account(company, params["account"])
            if scoped_account.business_entity not in entities:
                raise ValidationError({"account": "Account is not in the requested scope"})
            entities = [scoped_account.business_entity]
        closes = PeriodClose.objects.filter(
            frozen_period_q(),
            company=company,
            business_entity__in=entities,
            period=params["period"],
        )
        frozen_closes = {
            str(close.business_entity.pk): close
            for close in closes.select_related("business_entity")
            if "recap" in close.snapshot
        }
        if not frozen_closes:
            return None
        _validate_subcategory(company, params)
        listings = []
        for entity in entities:
            if str(entity.pk) in frozen_closes:
                scoped = {**params, "scope": f"entity:{entity.pk}"}
                listings.append(
                    _frozen_recap(
                        company, scoped, entity, frozen_closes[str(entity.pk)], include_header=False
                    )
                )
        live_ids = [str(entity.pk) for entity in entities if str(entity.pk) not in frozen_closes]
        if live_ids:
            live = recap_listing(company, params, entity_ids=live_ids)
            live["rows"] = list(RecapRowSerializer(live["rows"], many=True).data)
            listings.append(live)
        rows = [row for listing in listings for row in listing["rows"]]
        balance_view = (
            bool(params.get("account"))
            and not {"category", "subcategory", "direction"} & params.keys()
        )
        _sort_rows(rows, reverse=not balance_view)
        result = {
            **header,
            "totals": {
                key: str(sum((Decimal(item["totals"][key]) for item in listings), ZERO))
                for key in ("in", "out")
            },
            "opening": listings[0]["opening"] if balance_view else None,
            "closing": listings[0]["closing"] if balance_view else None,
            "rows": rows,
        }
        if balance_view:
            for key in ("statement_balance", "difference"):
                if key in listings[0]:
                    result[key] = listings[0][key]
        return result
    entities = list(resolve_scope(company, params["scope"]))
    entity = entities[0]
    filter_scoped_entity(company, entities, params.get("entity"))
    close = closed_entity_period(company, entity, params["period"])
    if close is None or "recap" not in close.snapshot:
        return None
    return _frozen_recap(company, params, entity, close)


def _validate_subcategory(company: Company, params: dict[str, Any]) -> None:
    if "subcategory" in params:
        get_or_not_found(
            Subcategory.objects.all(),
            "Subcategory not found",
            id=params["subcategory"],
            company=company,
        )


def _frozen_recap(
    company: Company,
    params: dict[str, Any],
    entity: BusinessEntity,
    close: PeriodClose,
    *,
    include_header: bool = True,
) -> dict[str, Any]:
    account = None
    if "account" in params:
        account = get_company_cash_account(company, params["account"])
        if account.business_entity.pk != entity.pk:
            raise ValidationError({"account": "Account is not in the requested scope"})
        require_openings(entity)
    if include_header:
        _validate_subcategory(company, params)
    snapshot = close.snapshot["recap"]
    rows = snapshot["rows"]
    start, end = period_bounds(company, params["period"])
    if "period_bounds" in close.snapshot:
        start = datetime.fromisoformat(close.snapshot["period_bounds"]["start"])
        end = datetime.fromisoformat(close.snapshot["period_bounds"]["end"])
    day_start = (
        datetime.combine(params["date_from"], time.min, tzinfo=COMPANY_TZ)
        if "date_from" in params
        else start
    )
    day_after = (
        datetime.combine(params["date_to"] + timedelta(days=1), time.min, tzinfo=COMPANY_TZ)
        if "date_to" in params
        else None
    )
    balance_view = (
        account is not None and not {"category", "subcategory", "direction"} & params.keys()
    )
    opening = (
        Decimal(snapshot["openings"].get(str(account.pk), "0.00"))
        if balance_view and account is not None
        else None
    )
    selected = []
    for row in reversed(rows):
        moment = datetime.fromisoformat(row["occurred_at"]) if row.get("occurred_at") else None
        amount = Decimal(row["amount"])
        signed = amount if row["direction"] == "IN" else -amount
        if account and row.get("cash_account") != str(account.pk):
            continue
        if moment is None and ("date_from" in params or "date_to" in params):
            continue
        if moment is not None and moment < day_start:
            if opening is not None:
                opening += signed
            continue
        if day_after and moment is not None and moment >= day_after:
            continue
        if any(
            row[key] != str(params[key])
            for key in ("category", "subcategory", "direction")
            if key in params
        ):
            continue
        # Months frozen before transfers between entities have neither key.
        selected.append(
            {"purpose": None, "counterparty_entity": None, **row, "entity": str(entity.pk)}
        )
    total_in = sum((Decimal(row["amount"]) for row in selected if row["direction"] == "IN"), ZERO)
    total_out = sum((Decimal(row["amount"]) for row in selected if row["direction"] == "OUT"), ZERO)
    listing = {
        **(
            period_header(company, params["scope"], params["period"], [entity], close=close)
            if include_header
            else {}
        ),
        "totals": {"in": str(total_in), "out": str(total_out)},
        "opening": str(opening) if opening is not None else None,
        "closing": str(opening + total_in - total_out) if opening is not None else None,
    }
    if opening is not None:
        running = opening
        for row in selected:
            amount = Decimal(row["amount"])
            running += amount if row["direction"] == "IN" else -amount
            row["balance"] = str(running)
        if day_start <= start and (day_after is None or day_after > end):
            statement = close.balances.filter(cash_account=account).first()
            listing["statement_balance"] = str(statement.amount) if statement else None
            listing["difference"] = str(statement.amount - running) if statement else None
    else:
        _sort_rows(selected, reverse=True)
    if opening is not None:
        selected.sort(key=lambda row: row.get("occurred_at") is None)
    listing["rows"] = selected
    return listing
