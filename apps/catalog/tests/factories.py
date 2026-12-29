from collections.abc import Callable
from typing import Any

import factory

from apps.catalog.models import (
    Category,
    Product,
    ProductDimensionImage,
    ProductPhoto,
    ProductVariant,
    ProductVariantMarketplace,
)
from apps.catalog.services.product_service import ProductService
from apps.finance.services.period_service import lock_company_entities
from apps.marketplace.models import BusinessEntity
from core.factories import CompanyFactory
from core.models import Company


class CategoryFactory(factory.django.DjangoModelFactory):
    """Factory for creating test Category instances"""

    class Meta:
        model = Category

    name = factory.Sequence(lambda n: f"Test Category {n}")  # type: ignore[no-untyped-call]
    category_code = factory.Sequence(lambda n: f"CAT-{n:04d}")  # type: ignore[no-untyped-call]
    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]


class ProductFactory(factory.django.DjangoModelFactory):
    """Factory for creating test Product instances"""

    class Meta:
        model = Product

    name = "Test Product"
    category = factory.SubFactory("apps.catalog.tests.factories.CategoryFactory")  # type: ignore[no-untyped-call]
    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]


class ProductVariantFactory(factory.django.DjangoModelFactory):
    """Factory for creating test ProductVariant instances"""

    class Meta:
        model = ProductVariant

    name = "Test Product Variant"
    product = factory.SubFactory(ProductFactory)  # type: ignore[no-untyped-call]
    company = factory.LazyAttribute(lambda o: o.product.company if o.product else None)  # type: ignore[attr-defined,no-untyped-call]
    variant_values = {}
    sku_variant_code = factory.Sequence(lambda n: f"SKU-VAR-{n:04d}")  # type: ignore[no-untyped-call]


class ProductPhotoFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ProductPhoto

    product = factory.SubFactory(ProductFactory)  # type: ignore[no-untyped-call]
    company = factory.LazyAttribute(lambda o: o.product.company if o.product else None)  # type: ignore[attr-defined,no-untyped-call]
    image = factory.django.FileField(data=b"x", filename="test_photo.jpg")  # type: ignore[no-untyped-call]
    order = 0
    is_primary = False


class ProductVariantMarketplaceFactory(factory.django.DjangoModelFactory):
    """Factory for creating test ProductVariantMarketplace instances"""

    class Meta:
        model = ProductVariantMarketplace

    product_variant = factory.SubFactory(ProductVariantFactory)  # type: ignore[no-untyped-call]
    marketplace = factory.SubFactory("apps.marketplace.tests.factories.MarketplaceFactory")  # type: ignore[no-untyped-call]
    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    selling_price = 10000
    is_active = True


class ProductDimensionImageFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ProductDimensionImage

    product = factory.SubFactory(ProductFactory)  # type: ignore[no-untyped-call]
    company = factory.LazyAttribute(lambda o: o.product.company if o.product else None)  # type: ignore[attr-defined,no-untyped-call]
    dim_key = "Warna"
    dim_value = "White"
    photo = factory.django.FileField(data=b"x", filename="test_dim_image.jpg")  # type: ignore[no-untyped-call]


def create_mirror_of(product: Product, entity: BusinessEntity) -> Product:
    """A mirror made the way the API makes it, so links and copies are real."""
    return ProductService().create_mirror(
        str(product.id), entity.id, str(getattr(product, "company_id"))
    )


def move_product(product: Product, entity_id: object) -> None:
    """The entity change the product form makes; on an entity with a mirror it swaps."""
    ProductService().update_product(
        str(product.pk), str(getattr(product, "company_id")), {"business_entity_id": entity_id}
    )


def before_entity_lock(action: Callable[[], object]) -> Callable[..., list[Any]]:
    """A side_effect for a patched `lock_company_entities`: runs `action` once, as a change
    that lands while the caller waits for the lock."""
    done = False

    def lock(company: Company, *entity_ids: Any) -> list[Any]:
        nonlocal done
        if not done:
            done = True  # first: the action may take this lock too
            action()
        return lock_company_entities(company, *entity_ids)

    return lock
