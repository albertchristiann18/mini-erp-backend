import factory
from django.utils import timezone

from apps.catalog.tests.factories import ProductVariantFactory
from apps.inventory.tests.factories import ProductCogsFactory
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.sales.models import (
    SalesOrder,
    SalesOrderCogsDetail,
    SalesOrderItem,
    SalesReturn,
    SalesReturnItem,
)
from core.factories import CompanyFactory, WarehouseFactory
from core.models import Company


def _default_channel(company: Company) -> MarketplaceConnection:
    """One Shopee channel per company, on the company's existing entity when it has one."""
    name = "Factory channel"
    channel = MarketplaceConnection.objects.filter(company=company, display_name=name).first()
    if channel:
        return channel
    entity = BusinessEntity.objects.filter(company=company).order_by("cdate").first()
    extra = {"business_entity": entity} if entity else {}
    return MarketplaceConnectionFactory(company=company, display_name=name, **extra)  # type: ignore[no-untyped-call,return-value]


class SalesOrderFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SalesOrder

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    warehouse = factory.SubFactory(WarehouseFactory)  # type: ignore[no-untyped-call]
    order_date = factory.LazyFunction(lambda: timezone.now())  # type: ignore[no-untyped-call]
    status = SalesOrder.OrderStatus.PENDING
    order_number = factory.Sequence(lambda n: f"SO-TEST-{n:04d}")  # type: ignore[no-untyped-call]
    sales_channel = factory.LazyAttribute(lambda o: _default_channel(o.company))  # type: ignore[no-untyped-call]


class SalesOrderItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SalesOrderItem

    company = factory.LazyAttribute(lambda o: o.sales_order.company)  # type: ignore[no-untyped-call]
    sales_order = factory.SubFactory(SalesOrderFactory)  # type: ignore[no-untyped-call]
    product_variant = factory.SubFactory(ProductVariantFactory)  # type: ignore[no-untyped-call]
    quantity = 1
    selling_price = 100000
    line_total = factory.LazyAttribute(lambda o: o.selling_price * o.quantity)  # type: ignore[no-untyped-call]


class SalesOrderCogsDetailFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SalesOrderCogsDetail

    company = factory.LazyAttribute(lambda o: o.sales_order_item.company)  # type: ignore[no-untyped-call]
    sales_order_item = factory.SubFactory(SalesOrderItemFactory)  # type: ignore[no-untyped-call]
    product_cogs = factory.SubFactory(ProductCogsFactory)  # type: ignore[no-untyped-call]
    quantity_consumed = 1
    cogs_per_unit = 50000
    total_cogs = factory.LazyAttribute(lambda o: o.cogs_per_unit * o.quantity_consumed)  # type: ignore[no-untyped-call]


class SalesReturnFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SalesReturn

    company = factory.LazyAttribute(lambda o: o.sales_order.company)  # type: ignore[no-untyped-call]
    sales_order = factory.SubFactory(SalesOrderFactory)  # type: ignore[no-untyped-call]
    status = SalesReturn.ReturnStatus.REQUESTED
    return_number = factory.Sequence(lambda n: f"RET-TEST-{n:04d}")  # type: ignore[no-untyped-call]


class SalesReturnItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SalesReturnItem

    company = factory.LazyAttribute(lambda o: o.sales_return.company)  # type: ignore[no-untyped-call]
    sales_return = factory.SubFactory(SalesReturnFactory)  # type: ignore[no-untyped-call]
    sales_order_item = factory.SubFactory(SalesOrderItemFactory)  # type: ignore[no-untyped-call]
    product_variant = factory.LazyAttribute(lambda o: o.sales_order_item.product_variant)  # type: ignore[no-untyped-call]
    quantity = 1
