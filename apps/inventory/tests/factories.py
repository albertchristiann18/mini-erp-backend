from decimal import Decimal
from typing import cast

import factory

from apps.catalog.models import Product
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory, create_mirror_of
from apps.inventory.models import (
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
    StockValueEntry,
    Warehouse,
)
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import CompanyFactory, WarehouseFactory
from core.models import Company
from core.utils import generate_ulid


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


class StockValueEntryFactory(factory.django.DjangoModelFactory):
    """One stock value row, for owner periods that real flows cannot produce in a test."""

    class Meta:
        model = StockValueEntry

    company = factory.SelfAttribute("owner.company")  # type: ignore[no-untyped-call]
    layer_id = factory.LazyFunction(generate_ulid)  # type: ignore[no-untyped-call]
    quantity = 1
    remaining_cost = Decimal("100.00")
    received_cost = Decimal("100.00")
    cause = StockValueEntry.Cause.STARTING_BALANCE


def create_mirrored_stock(
    company: Company, warehouse: Warehouse, seller: BusinessEntity
) -> tuple[ProductVariantWarehouse, Product]:
    """Another entity's SHIRT-S with 5 units and one cost layer, mirrored to the seller."""
    owner = BusinessEntityFactory(company=company)  # type: ignore[no-untyped-call]
    product = cast(
        Product,
        ProductFactory(company=company, category__company=company, business_entity=owner),  # type: ignore[no-untyped-call]
    )
    variant = ProductVariantFactory(  # type: ignore[no-untyped-call]
        product=product, sku_variant_code="SHIRT-S", total_available_qty=5
    )
    stock = cast(
        ProductVariantWarehouse,
        ProductVariantWarehouseFactory(  # type: ignore[no-untyped-call]
            product_variant=variant, warehouse=warehouse, physical_qty=5
        ),
    )
    ProductCogsFactory(  # type: ignore[no-untyped-call]
        company=company,
        product_variant=variant,
        warehouse=warehouse,
        buying_entity=owner,
        original_qty=5,
        remaining_qty=5,
    )
    return stock, create_mirror_of(product, seller)
