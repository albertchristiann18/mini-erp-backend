from decimal import Decimal

import factory

from apps.catalog.tests.factories import ProductVariantFactory
from apps.inventory.models import (
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
)
from core.factories import CompanyFactory, WarehouseFactory


class ProductCogsFactory(factory.django.DjangoModelFactory):
    """Factory for creating test ProductCogs instances"""

    class Meta:
        model = ProductCogs

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    product_variant = factory.SubFactory(ProductVariantFactory)  # type: ignore[no-untyped-call]
    warehouse = factory.SubFactory(WarehouseFactory)  # type: ignore[no-untyped-call]
    reference_number = "PO-TEST-001"
    transaction_date = "2026-03-01"
    price_rmb = Decimal("1000.0000")
    exchange_rate = 2200
    cogs_amount = factory.LazyAttribute(lambda o: int(o.price_rmb * o.exchange_rate))  # type: ignore[no-untyped-call]
    original_qty = 50
    remaining_qty = 50


class ProductVariantWarehouseFactory(factory.django.DjangoModelFactory):
    """Factory for creating test ProductVariantWarehouse instances"""

    class Meta:
        model = ProductVariantWarehouse

    product_variant = factory.SubFactory(ProductVariantFactory)  # type: ignore[no-untyped-call]
    warehouse = factory.SubFactory(WarehouseFactory)  # type: ignore[no-untyped-call]
    company = factory.SelfAttribute("warehouse.company")  # type: ignore[no-untyped-call]
    incoming_qty = 0
    outgoing_qty = 0
    physical_qty = 0
    checkout_qty = 0


class StockMovementFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = StockMovement

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    product_variant = factory.SubFactory(ProductVariantFactory)  # type: ignore[no-untyped-call]
    warehouse = factory.SubFactory(WarehouseFactory)  # type: ignore[no-untyped-call]
    movement_type = StockMovement.MovementType.INBOUND
    field_change = ""
    quantity = 10
    balance_before = 0
    balance_after = 10
    reference_number = ""
    note = ""
