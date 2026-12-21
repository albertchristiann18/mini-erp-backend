from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from django.db.models import Prefetch, Q

from apps.finance.models import AccountsReceivable, ShopeeIncomeEntry
from apps.finance.report_selectors import sales_postings
from apps.marketplace.models import BusinessEntity
from apps.sales.models import SalesOrder, SalesOrderItem, SalesReturn
from core.models import Company


class SalesReceivableRow(TypedDict):
    timestamp: datetime | None
    label: str
    amount: Decimal


def financial_position_sales(
    company: Company, entity: BusinessEntity, start: datetime, end: datetime
) -> list[SalesReceivableRow]:
    rows: list[SalesReceivableRow] = []
    for (_, channel), posting in sales_postings(company, [entity], start, end).items():
        for key, label in (("confirmed_gross", "Sales"), ("cancellation_gross", "Cancellation")):
            amount = posting.get(key, Decimal("0"))
            if amount:
                rows.append({"timestamp": None, "label": f"{label} {channel}", "amount": amount})

    releases = (
        ShopeeIncomeEntry.objects.filter(
            company=company,
            business_entity=entity,
            channel__company=company,
            applied=True,
            occurred_at__lte=end,
        )
        .filter(Q(sales_order__isnull=True) | Q(sales_order__company=company))
        .select_related("sales_order")
        .order_by("occurred_at", "id")
    )
    first_release: dict[object, datetime] = {}
    for entry in releases:
        if "marketplace_fee" not in entry.payload:
            continue
        if entry.sales_order is not None:
            first_release.setdefault(entry.sales_order.pk, entry.occurred_at)
        if start < entry.occurred_at:
            amount = -(
                Decimal(entry.payload["gross"]) - abs(Decimal(entry.payload.get("refund", "0")))
            )
            if amount:
                rows.append({"timestamp": entry.occurred_at, "label": "Release", "amount": amount})

    manual_orders = SalesOrder.objects.filter(
        company=company,
        source_platform=SalesOrder.SourcePlatform.MANUAL,
        sales_channel__company=company,
        sales_channel__platform="MANUAL",
        sales_channel__business_entity=entity,
        confirmed_date__isnull=False,
        cancelled_date__isnull=True,
        status__in=(SalesOrder.OrderStatus.COMPLETED, SalesOrder.OrderStatus.RETURNED),
        receivable__company=company,
        receivable__status=AccountsReceivable.SettlementStatus.SETTLED,
        completed_date__lte=end,
    ).prefetch_related(
        Prefetch(
            "items", queryset=SalesOrderItem.objects.select_related("company", "business_entity")
        ),
        Prefetch("returns", queryset=SalesReturn.objects.select_related("company")),
    )
    for order in manual_orders:
        paid_at = order.completed_date
        if paid_at is None:
            continue
        booked = {
            (item.company.pk, item.business_entity.pk if item.business_entity else None)
            for item in order.items.all()
        }
        if booked != {(company.pk, entity.pk)}:
            continue
        first_release[order.pk] = paid_at
        if start < paid_at:
            gross = sum(
                (item.line_total for item in order.items.all()),
                Decimal("0"),
            )
            refunds = sum(
                (
                    returned.refund_amount
                    for returned in order.returns.all()
                    if returned.company == company
                    and returned.refund_date
                    and returned.refund_date < paid_at
                    and returned.status
                    in (SalesReturn.ReturnStatus.APPROVED, SalesReturn.ReturnStatus.RECEIVED)
                ),
                Decimal("0"),
            )
            if gross != refunds:
                rows.append({"timestamp": paid_at, "label": "Release", "amount": refunds - gross})

    returns = (
        SalesReturn.objects.filter(
            company=company,
            sales_order__company=company,
            refund_amount__gt=0,
            refund_date__gt=start,
            refund_date__lte=end,
            status__in=(SalesReturn.ReturnStatus.APPROVED, SalesReturn.ReturnStatus.RECEIVED),
        )
        .filter(
            Q(sales_order__items__business_entity=entity)
            | Q(sales_order__sales_channel__business_entity=entity)
        )
        .select_related(
            "sales_order__sales_channel__company", "sales_order__sales_channel__business_entity"
        )
        .prefetch_related(
            "sales_order__items__business_entity", "items__sales_order_item__business_entity"
        )
        .distinct()
    )
    for returned in returns:
        order = returned.sales_order
        booked = {line.business_entity.pk for line in order.items.all() if line.business_entity}
        affected = {
            line.sales_order_item.business_entity.pk
            for line in returned.items.all()
            if line.sales_order_item.business_entity
        }
        if len(booked) == 1:
            owner = next(iter(booked))
        elif len(affected) == 1:
            owner = next(iter(affected))
        elif (
            not booked
            and order.sales_channel
            and order.sales_channel.company.pk == company.pk
            and order.sales_channel.business_entity
        ):
            owner = order.sales_channel.business_entity.pk
        else:
            continue
        released_at = first_release.get(order.pk)
        refund_date = returned.refund_date
        if (
            refund_date is not None
            and owner == entity.pk
            and (released_at is None or refund_date < released_at)
        ):
            rows.append(
                {
                    "timestamp": refund_date,
                    "label": "Refund",
                    "amount": -returned.refund_amount,
                }
            )
    return sorted(rows, key=lambda row: (row["timestamp"] or end, row["label"], row["amount"]))
