from django.db.models import Q, QuerySet

from apps.sales.models import SalesOrder


def filter_by_platform(orders: QuerySet[SalesOrder], platform: str) -> QuerySet[SalesOrder]:
    # A linked order's source_platform defaults to MANUAL, so only its channel counts.
    return orders.filter(
        Q(sales_channel__platform=platform)
        | Q(sales_channel__isnull=True, source_platform=platform)
    )
