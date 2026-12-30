from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import (
    Case,
    DecimalField,
    F,
    Prefetch,
    Q,
    QuerySet,
    Sum,
    Value,
    When,
    Window,
)
from django.db.models.functions import Coalesce
from rest_framework.exceptions import ValidationError

from apps.finance.models import (
    CashAccount,
    PeriodClose,
    PeriodCloseBalance,
    PeriodCloseHistory,
    RecapTransaction,
    Subcategory,
)
from apps.finance.services.openings_service import ZERO, require_openings
from apps.finance.services.period_service import COMPANY_TZ, closed_period_q, period_bounds
from apps.marketplace.models import Brand, BusinessEntity
from apps.marketplace.selectors import get_company_brand, get_company_entity
from core.models import Company
from core.selectors import get_or_not_found

MONEY = DecimalField(max_digits=18, decimal_places=2)
PERIOD_OPEN = "OPEN"  # PeriodClose only stores closed periods; open = no row


def list_finance_scopes(company: Company) -> dict[str, list[dict[str, str | bool]]]:
    brands = (
        Brand.objects.filter(company=company)
        .order_by("name", "id")
        .values_list("id", "name", "is_active")
    )
    entities = (
        BusinessEntity.objects.filter(company=company, brand__company=company)
        .order_by("name", "id")
        .values_list("id", "name", "brand_id", "is_active")
    )
    return {
        "brands": [
            {"id": str(brand_id), "name": name, "is_active": is_active}
            for brand_id, name, is_active in brands
        ],
        "entities": [
            {
                "id": str(entity_id),
                "name": name,
                "brand_id": str(brand_id),
                "is_active": is_active,
            }
            for entity_id, name, brand_id, is_active in entities
        ],
    }


def _money_sum(expression: Any, **kwargs: Any) -> Coalesce:
    return Coalesce(Sum(expression, **kwargs), Value(ZERO), output_field=MONEY)


def list_cash_accounts(company: Company, entity_id: str | None = None) -> QuerySet[CashAccount]:
    qs = CashAccount.objects.filter(company=company)
    if entity_id:
        qs = qs.filter(business_entity=get_company_entity(company, entity_id))
    return qs.order_by("name", "pk")


def get_company_cash_account(
    company: Company, account_id: object, *, lock: bool = False
) -> CashAccount:
    """The company's CashAccount, else 404 (unknown, other company, or malformed id)."""
    accounts = CashAccount.objects.select_related("business_entity")
    if lock:
        accounts = accounts.select_for_update(of=("self",))
    return get_or_not_found(
        accounts,
        "Cash account not found",
        id=account_id,
        company=company,
    )


def get_company_recap(company: Company, recap_id: object) -> RecapTransaction:
    """The company's RecapTransaction with its accounts and pair, else 404."""
    return get_or_not_found(
        RecapTransaction.objects.select_related(
            "cash_account__business_entity",
            "subcategory",
            "transfer_pair__cash_account__business_entity",
        ),
        "Recap transaction not found",
        id=recap_id,
        company=company,
    )


def list_subcategories(
    company: Company, category: str | None = None, is_active: bool | None = None
) -> QuerySet[Subcategory]:
    qs = Subcategory.objects.filter(company=company)
    if category is not None:
        qs = qs.filter(category=category)
    if is_active is not None:
        qs = qs.filter(is_active=is_active)
    return qs.order_by("category", "name")


def resolve_scope(company: Company, scope: str) -> QuerySet[BusinessEntity]:
    """`entity:<id>`, `brand:<id>` or `company` → the company's entities; foreign ids are 404."""
    entities = BusinessEntity.objects.filter(company=company)
    kind, _, value = scope.partition(":")
    if scope == "company":
        return entities
    if kind == "entity" and value:
        return entities.filter(id=get_company_entity(company, value).id)
    if kind == "brand" and value:
        return entities.filter(brand=get_company_brand(company, value))
    raise ValidationError({"scope": "Use entity:<id>, brand:<id> or company"})


def frozen_period_q() -> Q:
    return Q(status=PeriodClose.Status.CLOSED) & (
        Q(is_opening=False) | Q(snapshot__retroloaded=True)
    )


def later_closes(entity: BusinessEntity, period: str) -> QuerySet[PeriodClose]:
    """The later closed months that reopening `period` makes outdated."""
    return PeriodClose.objects.filter(
        business_entity=entity,
        period__gt=period,
        is_opening=False,
        status=PeriodClose.Status.CLOSED,
    ).filter(Q(snapshot__retroloaded__isnull=True) | ~Q(snapshot__retroloaded=True))


def later_closed_periods(entity: BusinessEntity, period: str) -> list[str]:
    return list(later_closes(entity, period).order_by("period").values_list("period", flat=True))


def period_close_history(entity: BusinessEntity, period: str) -> QuerySet[PeriodCloseHistory]:
    """One month's close history, newest first."""
    return (
        PeriodCloseHistory.objects.filter(business_entity=entity, period=period)
        .select_related("user", "caused_by")
        .prefetch_related(
            Prefetch("outdated", queryset=PeriodCloseHistory.objects.order_by("period"))
        )
    )


def closed_entity_period(
    company: Company, entity: BusinessEntity, period: str
) -> PeriodClose | None:
    return PeriodClose.objects.filter(
        frozen_period_q(),
        company=company,
        business_entity=entity,
        period=period,
    ).first()


def filter_scoped_entity(company: Company, entities: list, entity_id: str | None) -> list:
    if not entity_id:
        return entities
    return [
        get_or_not_found(
            BusinessEntity.objects.filter(id__in=[entity.id for entity in entities]),
            "Entity not found",
            id=entity_id,
            company=company,
        )
    ]


def period_header(
    company: Company,
    scope: str,
    period: str,
    entities: list,
    *,
    close: PeriodClose | None = None,
    close_checked: bool = False,
) -> dict[str, Any]:
    start, end = period_bounds(company, period)
    bounds = {"start": start.isoformat(), "end": end.isoformat()}
    if scope.startswith("entity:") and len(entities) == 1:
        if close is None and not close_checked:
            close = closed_entity_period(company, entities[0], period)
        if close and isinstance(close.snapshot.get("period_bounds"), dict):
            bounds = close.snapshot["period_bounds"]
    closes = {
        c["business_entity"]: c["closed_at"]
        for c in PeriodClose.objects.filter(business_entity__in=entities)
        .filter(closed_period_q(period))
        .values("business_entity", "closed_at")
    }
    stale = set(
        PeriodClose.objects.filter(
            business_entity__in=entities, period=period, status=PeriodClose.Status.STALE
        ).values_list("business_entity", flat=True)
    )
    header: dict[str, Any] = {
        "scope": scope,
        "period": bounds,
        "statuses": [
            {
                "entity": str(entity.id),
                "status": (
                    PeriodClose.Status.CLOSED
                    if entity.id in closes
                    else PeriodClose.Status.STALE
                    if entity.id in stale
                    else PERIOD_OPEN
                ),
                "closed_at": closes.get(entity.id),
            }
            for entity in entities
        ],
    }
    if scope == "company":
        groups: dict[str, list] = {}
        for entity, status in zip(entities, header["statuses"], strict=True):
            groups.setdefault(str(getattr(entity, "brand_id")), []).append(status)
        header["statuses_by_brand"] = [
            {"brand": brand, "statuses": statuses} for brand, statuses in groups.items()
        ]
    return header


def _signed() -> Case:
    return Case(
        When(direction=RecapTransaction.Direction.IN, then=F("amount")),
        default=-F("amount"),
        output_field=MONEY,
    )


def _net(rows: QuerySet[RecapTransaction]) -> Decimal:
    net: Decimal = rows.aggregate(net=_money_sum(_signed()))["net"]
    return net


def _opening_balance(
    company: Company, account: CashAccount, period: str, range_start: Q
) -> Decimal:
    """Account balance just before the range: latest close balance before the period + movements."""
    base = (
        PeriodCloseBalance.objects.filter(cash_account=account, period_close__period__lt=period)
        .select_related("period_close")
        .order_by("-period_close__period")
        .first()
    )
    rows = RecapTransaction.objects.filter(cash_account=account).filter(range_start)
    amount = ZERO
    if base is not None:
        rows = rows.filter(occurred_at__gt=period_bounds(company, base.period_close.period)[1])
        amount = base.amount
    return amount + _net(rows)


def recap_listing(
    company: Company, params: dict[str, Any], *, entity_ids: list[str] | None = None
) -> dict[str, Any]:
    """Rows, totals, header and (single-account view) opening/closing for GET /finance/recap/."""
    period = params["period"]
    entities = list(resolve_scope(company, params["scope"]))
    header = period_header(company, params["scope"], period, entities)
    entities = filter_scoped_entity(company, entities, params.get("entity"))
    if entity_ids is not None:
        entities = [entity for entity in entities if str(entity.pk) in entity_ids]
    start, end = period_bounds(company, period)
    rows = RecapTransaction.objects.filter(
        company=company,
        cash_account__business_entity__in=entities,
        occurred_at__gt=start,
        occurred_at__lte=end,
    ).select_related("subcategory", "cash_account", "transfer_pair__cash_account")
    # Movements before the range start: up to the period start, or up to the first day shown.
    before = Q(occurred_at__lte=start)
    if "date_from" in params:
        day_start = datetime.combine(params["date_from"], time.min, tzinfo=COMPANY_TZ)
        rows = rows.filter(occurred_at__gte=day_start)
        if day_start > start:
            before = Q(occurred_at__lt=day_start)
    if "date_to" in params:
        day_after = datetime.combine(
            params["date_to"] + timedelta(days=1), time.min, tzinfo=COMPANY_TZ
        )
        rows = rows.filter(occurred_at__lt=day_after)
    account = None
    if "account" in params:
        account = get_company_cash_account(company, params["account"])
        if account.business_entity not in entities:
            raise ValidationError({"account": "Account is not in the requested scope"})
        require_openings(account.business_entity)
        rows = rows.filter(cash_account=account)
    if "category" in params:
        rows = rows.filter(category=params["category"])
    if "subcategory" in params:
        sub = get_or_not_found(
            Subcategory.objects.all(),
            "Subcategory not found",
            id=params["subcategory"],
            company=company,
        )
        rows = rows.filter(subcategory=sub)
    if "direction" in params:
        rows = rows.filter(direction=params["direction"])

    totals = rows.aggregate(
        total_in=_money_sum("amount", filter=Q(direction=RecapTransaction.Direction.IN)),
        total_out=_money_sum("amount", filter=Q(direction=RecapTransaction.Direction.OUT)),
    )
    listing: dict[str, Any] = {
        **header,
        "totals": {"in": str(totals["total_in"]), "out": str(totals["total_out"])},
        "opening": None,
        "closing": None,
    }
    if account is not None and not {"category", "subcategory", "direction"} & params.keys():
        opening = _opening_balance(company, account, period, before)
        listing["opening"] = str(opening)
        listing["closing"] = str(opening + totals["total_in"] - totals["total_out"])
        running = Window(
            Sum(_signed()), order_by=[F("occurred_at").asc(), F("cdate").asc(), F("id").asc()]
        )
        listing["rows"] = rows.annotate(
            balance=Value(opening, output_field=MONEY) + running
        ).order_by("occurred_at", "cdate", "id")
    else:
        listing["rows"] = rows.order_by("-occurred_at", "-cdate", "-id")
    return listing
