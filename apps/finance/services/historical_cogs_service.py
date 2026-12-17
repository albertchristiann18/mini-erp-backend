from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal
from zipfile import BadZipFile

from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.cell.cell import ERROR_CODES
from openpyxl.utils.exceptions import InvalidFileException

from apps.finance.models import HistoricalCogsCost, HistoricalCogsCoverage, HistoricalCogsOrder
from apps.marketplace.models import BusinessEntity
from core.models import Company


@dataclass
class HistoricalCogsResult:
    status: Literal["found", "absent", "unverified"]
    costs: dict[str, Decimal]
    missing_skus: set[str]


class HistoricalCogsWorkbookError(ValueError):
    pass


def lookup_shopee_historical_cogs(
    company: Company,
    entity: BusinessEntity,
    order_id: str,
    paid_at: datetime | None,
    skus: list[str],
) -> HistoricalCogsResult:
    """Look up Shopee orders against buyer-paid coverage intervals."""
    return lookup_shopee_historical_cogs_batch(company, entity, [(order_id, paid_at, skus)])[0]


def lookup_shopee_historical_cogs_batch(
    company: Company,
    entity: BusinessEntity,
    requests: list[tuple[str, datetime | None, list[str]]],
) -> list[HistoricalCogsResult]:
    if not BusinessEntity.objects.filter(pk=entity.pk, company=company).exists():
        raise ValueError("Entity does not belong to company")
    scope = {"company": company, "business_entity": entity}
    intervals = list(HistoricalCogsCoverage.objects.filter(**scope).values_list("start", "end"))
    found = set(
        HistoricalCogsOrder.objects.filter(
            **scope, order_id__in=[_order_id(order_id) for order_id, _, _ in requests]
        ).values_list("order_id", flat=True)
    )
    costs = dict(
        HistoricalCogsCost.objects.filter(
            **scope, sku__in={sku for _, _, skus in requests for sku in skus}
        ).values_list("sku", "cost")
    )
    return [
        HistoricalCogsResult(
            "found"
            if _order_id(order_id) in found
            else "absent"
            if (
                paid_at is not None
                and timezone.is_aware(paid_at)
                and any(start <= paid_at < end for start, end in intervals)
            )
            else "unverified",
            {sku: costs[sku] for sku in skus if sku in costs},
            set(skus) - costs.keys(),
        )
        for order_id, paid_at, skus in requests
    ]


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 255:
        raise ValueError("Invalid identifier")
    return value.strip()


def _order_id(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 0 < value <= 999999999999999 and value == int(value):
            return str(int(value))
        raise ValueError("Invalid numeric order ID")
    identifier = _text(value)
    if identifier in ERROR_CODES:
        raise ValueError("Invalid identifier")
    return identifier


def _number(value: object) -> Decimal:
    try:
        if isinstance(value, bool) or value is None:
            raise ValueError("Invalid amount")
        amount = Decimal(str(value))
        if (
            not amount.is_finite()
            or amount < 0
            or amount >= Decimal("10000000000000000")
            or amount != amount.quantize(Decimal("0.01"))
        ):
            raise ValueError("Invalid amount")
        return amount
    except InvalidOperation as error:
        raise ValueError("Invalid amount") from error


def _rows(
    path: str, name: str, headers: dict[int, str], required: set[int]
) -> Iterator[tuple[object, ...]]:
    try:
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError) as error:
        raise HistoricalCogsWorkbookError(f"Invalid {name} workbook") from error
    try:
        formula_book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        names = [n for n in book.sheetnames if n.strip().casefold() == name.casefold()]
        if len(names) != 1:
            raise HistoricalCogsWorkbookError(f"Missing or ambiguous {name} sheet")
        rows = iter(book[names[0]].iter_rows(max_col=max(headers) + 1))
        formula_rows = iter(formula_book[names[0]].iter_rows(max_col=max(headers) + 1))
        next(formula_rows, ())
        header = tuple(cell.value for cell in next(rows, ()))
        if any(
            len(header) <= i
            or not isinstance(header[i], str)
            or header[i].strip().casefold() != label.casefold()
            for i, label in headers.items()
        ):
            raise HistoricalCogsWorkbookError(f"Invalid {name} sheet header")
        for row, formula_row in zip(rows, formula_rows, strict=True):
            yield tuple(
                object()
                if cell.data_type == "e"
                or (i in required and cell.value is None and formula_row[i].data_type == "f")
                else cell.value
                for i, cell in enumerate(row)
            )
    finally:
        book.close()
        if "formula_book" in locals():
            formula_book.close()


def import_historical_cogs(
    company: Company,
    entity: BusinessEntity,
    register: str,
    costs: str,
    start: datetime | None,
    end: datetime | None,
) -> None:
    if (start is None) != (end is None) or (
        start is not None
        and end is not None
        and (timezone.is_naive(start) or timezone.is_naive(end) or start >= end)
    ):
        raise ValueError("Coverage requires ordered timezone-aware bounds")
    orders: set[str] = set()
    for row_number, row in enumerate(
        _rows(
            register,
            "COGS Sales",
            {0: "SKU", 1: "Order ID", 2: "COGS", 3: "Qty", 4: "Marketplace"},
            {0, 1, 4},
        ),
        start=2,
    ):
        if row[0] is None and row[1] is None and row[4] is None:
            continue
        try:
            marketplace = _text(row[4]).casefold()
            if marketplace == "tiktok":
                continue
            if marketplace != "shopee":
                raise ValueError("Unknown marketplace")
            _text(row[0])
            order = _order_id(row[1])
            orders.add(order)
        except ValueError as error:
            raise HistoricalCogsWorkbookError(f"Invalid COGS Sales row {row_number}") from error
    values: dict[str, Decimal] = {}
    for row_number, row in enumerate(
        _rows(costs, "Master SKU Variant", {6: "SKU VARIANT CODE", 13: "COGS"}, {6, 13}), start=2
    ):
        if row[6] is None and row[13] is None:
            continue
        try:
            sku, cost = _text(row[6]), _number(row[13])
            if sku in values and values[sku] != cost:
                raise ValueError("Conflicting SKU costs")
        except ValueError as error:
            raise HistoricalCogsWorkbookError(
                f"Invalid Master SKU Variant row {row_number}"
            ) from error
        values[sku] = cost
    with transaction.atomic():
        if (
            not BusinessEntity.objects.select_for_update()
            .filter(pk=entity.pk, company=company)
            .exists()
        ):
            raise ValueError("Entity does not belong to company")
        scope = {"company": company, "business_entity": entity}
        existing = dict(
            HistoricalCogsCost.objects.filter(**scope, sku__in=values).values_list("sku", "cost")
        )
        if any(existing[sku] != values[sku] for sku in existing):
            raise ValueError("Conflicting existing SKU costs")
        HistoricalCogsCost.objects.bulk_create(
            [
                HistoricalCogsCost(**scope, sku=sku, cost=cost)
                for sku, cost in values.items()
                if sku not in existing
            ]
        )
        existing_orders = set(
            HistoricalCogsOrder.objects.filter(**scope, order_id__in=orders).values_list(
                "order_id", flat=True
            )
        )
        HistoricalCogsOrder.objects.bulk_create(
            [HistoricalCogsOrder(**scope, order_id=order) for order in orders - existing_orders]
        )
        if start is not None and end is not None:
            HistoricalCogsCoverage.objects.get_or_create(
                company=company, business_entity=entity, start=start, end=end
            )
