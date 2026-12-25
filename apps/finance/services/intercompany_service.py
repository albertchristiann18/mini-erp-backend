from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from django.db import transaction
from django.db.models import Case, F, Max, Q, QuerySet, Sum, When
from rest_framework.exceptions import APIException, ValidationError

from apps.finance.models import IntercompanyFifoPosting, PeriodClose, RecapTransaction
from apps.finance.services.period_service import _shift, period_bounds, period_for
from apps.marketplace.models import BusinessEntity
from apps.marketplace.selectors import get_company_entity
from apps.sales.models import SalesOrderItem
from core.models import Company

# Query paths from a transfer's OUT row to the two entities.
SOURCE = "cash_account__business_entity_id"
TARGET = "transfer_pair__cash_account__business_entity_id"
ZERO = Decimal(0)


class ExceedsStockOwed(APIException):
    status_code = 400

    def __init__(self, owed: Decimal) -> None:
        super().__init__({"code": "exceeds_stock_owed", "owed": _owed_text(owed)})


class PayBack(NamedTuple):
    """One stock pay back; field order is the replay order."""

    occurred_at: datetime
    cdate: datetime
    id: str
    source: str
    amount: Decimal


class IntercompanyPosition(NamedTuple):
    """What transfers between entities add to one entity's Financial Position."""

    receivable: Decimal = ZERO  # stock posted this month, gross (Inventory rows)
    payable: Decimal = ZERO
    other_receivable: Decimal = ZERO  # change since the baseline close
    other_payable: Decimal = ZERO
    loans_given: Decimal = ZERO  # change since the period start
    loans: tuple[tuple[str, Decimal], ...] = ()  # (lender's name, change since the period start)


def _owed_text(net: Decimal) -> str:
    return str(net) if net > 0 else "0"


def _transfers(company: Company) -> QuerySet[RecapTransaction]:
    """One row per transfer between entities: the OUT side."""
    return RecapTransaction.objects.filter(
        company=company, direction=RecapTransaction.Direction.OUT, purpose__isnull=False
    )


def _between(company: Company, first: str, second: str) -> QuerySet[RecapTransaction]:
    return _transfers(company).filter(
        Q(**{SOURCE: first, TARGET: second}) | Q(**{SOURCE: second, TARGET: first})
    )


def _stock_postings(
    company: Company, debtor: str, creditor: str
) -> QuerySet[IntercompanyFifoPosting]:
    return IntercompanyFifoPosting.objects.filter(
        Q(seller_id=debtor, owner_id=creditor) | Q(seller_id=creditor, owner_id=debtor),
        company=company,
    )


def _owed_by(debtor: str) -> Case:
    """A posting's amount as what `debtor` owes: the seller owes the owner."""
    return Case(When(seller_id=debtor, then=F("amount")), default=-F("amount"))


def pair_net(
    company: Company,
    debtor: str,
    creditor: str,
    as_of: datetime,
    *,
    exclude_id: str | None = None,
) -> tuple[Decimal, Decimal]:
    """(stock, loan) `debtor` owes `creditor` at `as_of`; negative = it is owed instead."""
    postings = _stock_postings(company, debtor, creditor).filter(occurred_at__lte=as_of)
    stock: Decimal = postings.aggregate(net=Sum(_owed_by(debtor)))["net"] or ZERO
    loan = ZERO
    transfers = _between(company, debtor, creditor).filter(occurred_at__lte=as_of)
    if exclude_id:
        transfers = transfers.exclude(pk=exclude_id)
    for row in transfers.values("purpose", SOURCE).annotate(total=Sum("amount")):
        signed = -row["total"] if str(row[SOURCE]) == debtor else row["total"]
        if row["purpose"] == RecapTransaction.Purpose.LOAN:
            loan += signed
        else:
            stock += signed
    return stock, loan


def intercompany_balance(
    company: Company, from_entity: str, to_entity: str, as_of: datetime
) -> dict[str, str]:
    debtor = get_company_entity(company, from_entity)
    creditor = get_company_entity(company, to_entity)
    if debtor.pk == creditor.pk:
        raise ValidationError({"to_entity": "Choose a different entity"})
    stock, loan = pair_net(company, str(debtor.pk), str(creditor.pk), as_of)
    return {"stock_owed": _owed_text(stock), "loan_owed": _owed_text(loan)}


def _replay(
    debtor: str, postings: list[tuple[datetime, Decimal]], pay_backs: list[PayBack]
) -> dict[str, tuple[Decimal, Decimal]]:
    """Per pay back id: (amount above what was owed, what was owed). `postings` in time order."""
    net, index = ZERO, 0  # net = what `debtor` owes
    result = {}
    for pay_back in sorted(pay_backs):
        while index < len(postings) and postings[index][0] <= pay_back.occurred_at:
            net += postings[index][1]
            index += 1
        sign = 1 if pay_back.source == debtor else -1
        owed = max(sign * net, ZERO)
        result[pay_back.id] = (max(pay_back.amount - owed, ZERO), owed)
        net -= sign * pay_back.amount
    return result


def assert_pay_backs_within_owed(
    company: Company,
    first: str,
    second: str,
    *,
    old: PayBack | None = None,
    new: PayBack | None = None,
) -> None:
    """Refuse a pay back above what is owed, and a change that breaks another one further.

    `old` is the pay back before the change, `new` after it. The caller holds both entity locks."""
    changed = [pay_back for pay_back in (old, new) if pay_back]
    if new:
        creditor = second if new.source == first else first
        owed = pair_net(company, new.source, creditor, new.occurred_at, exclude_id=new.id)[0]
        if new.amount > owed:
            raise ExceedsStockOwed(owed)
    row_id = changed[0].id  # `old` and `new` are the same row
    others = [
        PayBack(occurred_at, cdate, str(other_id), str(source), amount)
        for occurred_at, cdate, other_id, source, amount in _between(company, first, second)
        .filter(purpose=RecapTransaction.Purpose.PAY_BACK_STOCK)
        .exclude(pk=row_id)
        .values_list("occurred_at", "cdate", "id", SOURCE, "amount")
    ]
    since = min(pay_back.occurred_at for pay_back in changed)
    if not any(pay_back.occurred_at >= since for pay_back in others):
        return
    postings = list(
        _stock_postings(company, first, second)
        .annotate(signed=_owed_by(first))
        .order_by("occurred_at")
        .values_list("occurred_at", "signed")
    )
    before = _replay(first, postings, [*others, *([old] if old else [])])
    after = _replay(first, postings, [*others, *([new] if new else [])])
    for pay_back in sorted(others):
        excess, owed = after[pay_back.id]
        if excess > before[pay_back.id][0]:
            raise ExceedsStockOwed(owed)


def _positive_change(at_start: Decimal, at_end: Decimal) -> Decimal:
    """Only the positive side of a net shows: its positive part at the end minus that at the start."""
    return max(at_end, ZERO) - max(at_start, ZERO)


def intercompany_positions(
    company: Company, period: str, baselines: dict[str, str]
) -> dict[str, IntercompanyPosition]:
    """Per entity in `baselines` (entity id -> latest closed month before `period`, or "").

    Stock changes are counted from the entity's baseline, loan changes from the period start."""
    if not baselines:
        return {}
    start, end = period_bounds(company, period)
    month_amounts = {key: [ZERO, ZERO] for key in baselines}  # receivable, payable
    # entity -> counterparty -> what the entity owes it: [at window start, at period end]
    stock: dict[str, dict[str, list[Decimal]]] = {key: {} for key in baselines}
    loans: dict[str, dict[str, list[Decimal]]] = {key: {} for key in baselines}
    names: dict[str, str] = {}

    def add(nets: dict[str, list[Decimal]], other: str, at_start: Decimal, at_end: Decimal) -> None:
        net = nets.setdefault(other, [ZERO, ZERO])
        net[0] += at_start
        net[1] += at_end

    # Each entity reads its own period column: a closed month pushes only that side forward.
    for own, other, index, sign in (("owner", "seller", 0, -1), ("seller", "owner", 1, 1)):
        rows = (
            IntercompanyFifoPosting.objects.filter(
                company=company,
                **{f"{own}__in": list(baselines), f"{own}_period__lte": period},
            )
            .values(f"{own}_id", f"{other}_id", f"{own}_period")
            .annotate(total=Sum("amount"))
        )
        for row in rows:
            key, month = str(row[f"{own}_id"]), row[f"{own}_period"]
            if month == period:
                month_amounts[key][index] += row["total"]
            amount = sign * row["total"]
            at_start = amount if month <= baselines[key] else ZERO
            add(stock[key], str(row[f"{other}_id"]), at_start, amount)
    # One sum per distinct baseline: a transfer's two entities can count from different months.
    stock_starts = {
        month: (f"until_{index}", period_bounds(company, month)[1])
        for index, month in enumerate(set(baselines.values()) - {""})
    }
    transfers = (
        _transfers(company)
        .filter(
            Q(**{f"{SOURCE}__in": list(baselines)}) | Q(**{f"{TARGET}__in": list(baselines)}),
            occurred_at__lte=end,
        )
        .values(
            SOURCE,
            TARGET,
            "cash_account__business_entity__name",
            "transfer_pair__cash_account__business_entity__name",
            "purpose",
        )
        .annotate(
            total=Sum("amount"),
            until_start=Sum("amount", filter=Q(occurred_at__lte=start), default=ZERO),
            **{
                alias: Sum("amount", filter=Q(occurred_at__lte=bound), default=ZERO)
                for alias, bound in stock_starts.values()
            },
        )
    )
    for row in transfers:
        source, target = str(row[SOURCE]), str(row[TARGET])
        names[source] = row["cash_account__business_entity__name"]
        names[target] = row["transfer_pair__cash_account__business_entity__name"]
        for key, other, sign in ((source, target, -1), (target, source, 1)):
            if key not in baselines:
                continue
            if row["purpose"] == RecapTransaction.Purpose.LOAN:
                add(loans[key], other, sign * row["until_start"], sign * row["total"])
            else:
                baseline = baselines[key]
                at_start = row[stock_starts[baseline][0]] if baseline else ZERO
                add(stock[key], other, sign * at_start, sign * row["total"])

    def change(nets: dict[str, list[Decimal]], sign: int) -> Decimal:
        return sum(
            (
                _positive_change(sign * at_start, sign * at_end)
                for at_start, at_end in nets.values()
            ),
            ZERO,
        )

    return {
        key: IntercompanyPosition(
            receivable=month_amounts[key][0],
            payable=month_amounts[key][1],
            other_receivable=change(stock[key], -1),
            other_payable=change(stock[key], 1),
            loans_given=change(loans[key], -1),
            loans=tuple(
                (names[other], _positive_change(at_start, at_end))
                for other, (at_start, at_end) in loans[key].items()
                if at_start > 0 or at_end > 0
            ),
        )
        for key in baselines
    }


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
