from django.db.models import QuerySet

from apps.sales.models import SalesOrder


def filter_by_platform(orders: QuerySet[SalesOrder], platform: str) -> QuerySet[SalesOrder]:
    return orders.filter(sales_channel__platform=platform)
