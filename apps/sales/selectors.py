from decimal import Decimal
from typing import Any

from django.db.models import Count, Q, QuerySet, Sum
from django.db.models.functions import TruncDate

from apps.finance.services.period_service import COMPANY_TZ
from apps.sales.models import SalesOrder


def filter_by_platform(orders: QuerySet[SalesOrder], platform: str) -> QuerySet[SalesOrder]:
    return orders.filter(sales_channel__platform=platform)


def sales_order_summary(orders: QuerySet[SalesOrder]) -> dict[str, Any]:
    cancelled = Q(status=SalesOrder.OrderStatus.CANCELLED)
    totals = orders.aggregate(
        total_orders=Count("id"),
        net_revenue=Sum("net_revenue", filter=~cancelled),
        cancelled_orders=Count("id", filter=cancelled),
    )
    # order_by on the day keeps any earlier ordering out of GROUP BY
    days = (
        orders.values(date=TruncDate("order_date", tzinfo=COMPANY_TZ))
        .annotate(count=Count("id"))
        .order_by("date")
    )
    return {
        "total_orders": totals["total_orders"],
        "net_revenue": f"{totals['net_revenue'] or Decimal('0'):.2f}",
        "cancelled_orders": totals["cancelled_orders"],
        "daily_orders": [{"date": d["date"].isoformat(), "count": d["count"]} for d in days],
    }
