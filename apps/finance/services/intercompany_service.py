from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Max, Sum

from apps.finance.models import IntercompanyFifoPosting, PeriodClose
from apps.finance.services.period_service import _shift, period_for
from apps.marketplace.models import BusinessEntity
from apps.sales.models import SalesOrderItem
from core.models import Company


def intercompany_fifo_balances(
    company: Company, period: str, after_periods: dict[str, str]
) -> dict[str, tuple[Decimal, Decimal, Decimal, Decimal]]:
    zero = Decimal("0")
    balances = {key: [zero, zero, zero, zero] for key in after_periods}
    if not balances:
        return {}
    earliest = min(after_periods.values())
    postings = IntercompanyFifoPosting.objects.filter(company=company)
    for field, index in (("owner", 0), ("seller", 1)):
        rows = (
            postings.filter(
                **{
                    f"{field}__in": list(after_periods),
                    f"{field}_period__gt": earliest,
                    f"{field}_period__lte": period,
                }
            )
            .values(f"{field}_id", f"{field}_period")
            .annotate(total=Sum("amount"))
        )
        for row in rows:
            key = str(row[f"{field}_id"])
            month = row[f"{field}_period"]
            if month == period:
                balances[key][index] += row["total"]
            if month > after_periods[key]:
                balances[key][index + 2] += row["total"]
    return {key: (values[0], values[1], values[2], values[3]) for key, values in balances.items()}


def _first_open_period(period: str, closed: set[str], opening: str) -> str:
    while period in closed or period <= opening:
        year, month = (int(part) for part in period.split("-"))
        year, month = _shift(year, month, 1)
        period = f"{year:04d}-{month:02d}"
    return period


@transaction.atomic
def record_intercompany_fifo(
    item: SalesOrderItem, occurred_at: datetime | None, costs_by_owner: dict[object, Decimal]
) -> None:
    seller_id = str(item.business_entity.pk) if item.business_entity else ""
    if not seller_id or not occurred_at:
        return
    costs: dict[str, Decimal] = {}
    for owner, cost in costs_by_owner.items():
        if owner and str(owner) != seller_id and cost:
            key = str(owner)
            costs[key] = costs.get(key, Decimal("0")) + cost
    costs = {owner: cost for owner, cost in costs.items() if cost}
    if not costs:
        return
    company = item.company
    entities = {
        str(entity.pk): entity
        for entity in BusinessEntity.objects.select_for_update()
        .filter(company=company, pk__in=[seller_id, *costs])
        .order_by("pk")
    }
    if seller_id not in entities or any(owner not in entities for owner in costs):
        raise ValueError("Intercompany entities must belong to the sales item's company")
    negative_owners = [owner for owner, cost in costs.items() if cost < 0]
    original_periods: dict[str, tuple[str, str]] = {}
    if negative_owners:
        rows = (
            IntercompanyFifoPosting.objects.filter(
                company=company,
                sales_order_item_id=str(item.pk),
                owner__in=[entities[owner] for owner in negative_owners],
                amount__gt=0,
            )
            .values("owner_id")
            .annotate(owner_latest=Max("owner_period"), seller_latest=Max("seller_period"))
        )
        original_periods = {
            str(row["owner_id"]): (row["owner_latest"], row["seller_latest"]) for row in rows
        }
        costs = {
            owner: cost for owner, cost in costs.items() if cost > 0 or owner in original_periods
        }
    if not costs:
        return
    closed: dict[str, set[str]] = {key: set() for key in entities}
    openings: dict[str, str] = {key: "" for key in entities}
    for entity_id, period, is_opening in PeriodClose.objects.filter(
        company=company, business_entity__in=entities.values(), status=PeriodClose.Status.CLOSED
    ).values_list("business_entity_id", "period", "is_opening"):
        key = str(entity_id)
        closed[key].add(period)
        if is_opening:
            openings[key] = period
    initial_period = period_for(company, occurred_at)
    IntercompanyFifoPosting.objects.bulk_create(
        [
            IntercompanyFifoPosting(
                company=company,
                owner=entities[owner],
                seller=entities[seller_id],
                sales_order_item_id=str(item.pk),
                occurred_at=occurred_at,
                owner_period=_first_open_period(
                    max(initial_period, original_periods.get(owner, ("", ""))[0]),
                    closed[owner],
                    openings[owner],
                ),
                seller_period=_first_open_period(
                    max(initial_period, original_periods.get(owner, ("", ""))[1]),
                    closed[seller_id],
                    openings[seller_id],
                ),
                amount=cost,
            )
            for owner, cost in costs.items()
        ]
    )
