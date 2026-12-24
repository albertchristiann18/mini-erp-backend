import factory

from apps.marketplace.models import (
    Brand,
    BusinessEntity,
    Marketplace,
    MarketplaceConnection,
    ProductEntityConflict,
    SkippedSyncOrder,
)
from core.factories import CompanyFactory


class MarketplaceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Marketplace

    name = "Default Marketplace"


class MarketplaceConnectionFactory(factory.django.DjangoModelFactory):
    """Factory for creating test MarketplaceConnection instances"""

    class Meta:
        model = MarketplaceConnection

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    platform = "SHOPEE"
    display_name = "Test Shopee Connection"
    is_active = True
    business_entity = factory.SubFactory(
        "apps.marketplace.tests.factories.BusinessEntityFactory",
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )


class BrandFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Brand

    name = factory.Sequence(lambda n: f"Brand {n}")  # type: ignore[no-untyped-call]
    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    is_active = True


class BusinessEntityFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = BusinessEntity

    name = factory.Sequence(lambda n: f"Business Entity {n}")  # type: ignore[no-untyped-call]
    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    brand = factory.SubFactory(
        BrandFactory,
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )
    is_active = True


class ProductEntityConflictFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ProductEntityConflict

    product = factory.SubFactory("apps.catalog.tests.factories.ProductFactory")  # type: ignore[no-untyped-call]
    company = factory.LazyAttribute(lambda o: o.product.company)  # type: ignore[no-untyped-call]
    reason = ProductEntityConflict.Reason.DIRECT_MISMATCH


class SkippedSyncOrderFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SkippedSyncOrder

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    platform = "SHOPEE"
    shop_id = "1000000"
    marketplace_order_id = factory.Sequence(lambda n: f"SKIPPED-{n}")  # type: ignore[no-untyped-call]
    reason = "Shop has no usable sales channel"
