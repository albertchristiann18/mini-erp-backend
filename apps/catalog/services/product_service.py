import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from enum import StrEnum
from typing import Any, cast
from uuid import uuid4

import ulid
from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from PIL import Image

from apps.catalog.models import (
    Product,
    ProductDimensionImage,
    ProductPhoto,
    ProductVariant,
)

logger = logging.getLogger(__name__)

MAX_PRODUCT_PHOTOS = 9
MAX_CATALOG_PHOTO_BYTES = 10 * 1024 * 1024
MAX_CATALOG_PHOTO_PIXELS = 25_000_000
CATALOG_PHOTO_EXTENSIONS = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp"}


class PhotoSource(StrEnum):
    PRODUCT = "product"
    GALLERY = "gallery"
    VARIANT = "variant"
    DIMENSION = "dimension"


def prepare_catalog_photo_upload(upload: UploadedFile) -> None:
    if settings.MEDIA_STORAGE != "local":
        return
    if upload.size is None or upload.size > MAX_CATALOG_PHOTO_BYTES:
        raise ValueError("Catalog images must be at most 10 MiB")
    try:
        with Image.open(upload, formats=list(CATALOG_PHOTO_EXTENSIONS)) as image:
            if image.width * image.height > MAX_CATALOG_PHOTO_PIXELS:
                raise ValueError("Image exceeds 25 megapixels")
            image.load()
            extension = CATALOG_PHOTO_EXTENSIONS[image.format or ""]
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(
            "Upload a valid JPEG, PNG, GIF, or WebP image up to 25 megapixels"
        ) from exc

    upload.seek(0)
    upload.name = f"{uuid4().hex}.{extension}"


def _first_gallery_photo(product: Product) -> ProductPhoto | None:
    company_id = getattr(product, "company_id")
    return min(
        (photo for photo in product.photos.all() if getattr(photo, "company_id") == company_id),
        key=lambda photo: photo.order,
        default=None,
    )


def select_variant_cover(variant: ProductVariant) -> tuple[FieldFile, PhotoSource, str | None]:
    if variant.photo:
        return variant.photo, PhotoSource.VARIANT, str(variant.id)

    product = variant.product
    gallery = _first_gallery_photo(product)
    if gallery is not None:
        return gallery.image, PhotoSource.GALLERY, str(gallery.id)
    return product.product_photo, PhotoSource.PRODUCT, None


def _build_variant_name(variant_values: dict[str, str]) -> str:
    return " / ".join(v for v in variant_values.values() if v) or "Default"


def select_product_photo(
    product: Product, *, source: str, file_id: str, dim_key: str, dim_value: str
) -> FieldFile | None:
    if source == PhotoSource.PRODUCT:
        return cast(FieldFile, product.product_photo)
    if file_id:
        try:
            file_id = str(ulid.parse(file_id))
        except ValueError:
            return None
    company_id = getattr(product, "company_id")
    if source == PhotoSource.GALLERY:
        photo = product.photos.filter(id=file_id, company_id=company_id).first()
        return photo.image if photo else None
    if source == PhotoSource.VARIANT:
        variant = product.variants.filter(id=file_id, company_id=company_id).first()
        return variant.photo if variant else None
    if source == PhotoSource.DIMENSION:
        dimension = product.dimension_images.filter(id=file_id, company_id=company_id).first()
        return dimension.photo if dimension else None

    if dim_key and dim_value:
        for image in product.dimension_images.all():
            if (
                getattr(image, "company_id") == company_id
                and image.dim_key == dim_key
                and image.dim_value == dim_value
            ):
                if image.photo:
                    return cast(FieldFile, image.photo)
                break

    gallery = _first_gallery_photo(product)
    return cast(FieldFile, gallery.image if gallery and gallery.image else product.product_photo)


class EntityClearRefusedError(ValueError):
    """The product's stock or open orders do not allow clearing its business entity."""


class SkuClashError(ValueError):
    """A SKU code is already used within the business entity."""


@contextmanager
def _sku_clash_as_error() -> Iterator[None]:
    """For clashes a pre-check cannot see: trigger-made codes, swapped codes, races."""
    try:
        yield
    except IntegrityError as err:
        if "_sku_unique_" not in str(err):
            raise
        raise SkuClashError("A SKU code is already used in this business entity") from err


def _check_codes_free(
    others: QuerySet,
    field: str,
    codes: list[str],
    company_id: str,
    business_entity_id: str | None,
) -> None:
    """Refuse codes listed twice, or held by `others` in the entity (or the no-entity pool)."""
    pool = (
        others.filter(business_entity_id=business_entity_id)
        if business_entity_id
        else others.filter(company_id=company_id, business_entity__isnull=True)
    )
    taken = next((code for code, count in Counter(codes).items() if count > 1), None)
    taken = taken or pool.filter(**{f"{field}__in": codes}).values_list(field, flat=True).first()
    if taken:
        raise SkuClashError(f"SKU code '{taken}' is already used in this business entity")


class ProductService:
    @transaction.atomic
    def delete_photo(self, product: Product, photo: ProductPhoto) -> None:
        photo.delete()
        self.reorder_photos(list(ProductPhoto.objects.filter(product=product).order_by("order")))

    @transaction.atomic
    def reorder_photos(self, photos: list[ProductPhoto]) -> None:
        """Number the photos as listed; the first becomes the primary one."""
        now = timezone.now()
        for i, photo in enumerate(photos):
            photo.order = i
            photo.is_primary = i == 0
            photo.udate = now  # bulk_update skips auto_now
        ProductPhoto.objects.bulk_update(photos, ["order", "is_primary", "udate"])

    @_sku_clash_as_error()
    @transaction.atomic
    def create_product_with_variants(self, validated_data: list | dict) -> list[dict]:
        if isinstance(validated_data, dict):
            data_list = [validated_data]
        else:
            data_list = list(validated_data)

        company_id = data_list[0].get("company_id", "")

        supplier_info: list[tuple[str | None, str | None]] = []
        for data in data_list:
            supplier_info.append((data.pop("supplier_id", None), data.pop("supplier_link", None)))

        products = [
            Product(
                company_id=company_id,
                category_id=data.get("category_id", ""),
                name=data.get("name", ""),
                description=data.get("description", ""),
                variant_options=data.get("variant_options", []),
                specifications=data.get("specifications", {}),
                weight=data.get("weight", 0),
                length=data.get("length", 0),
                width=data.get("width", 0),
                height=data.get("height", 0),
                dim1_key=data.get("dim1_key", ""),
                dim2_key=data.get("dim2_key", ""),
                dim1_options=data.get("dim1_options", []),
                dim2_options=data.get("dim2_options", []),
            )
            for data in data_list
        ]
        created_products = Product.objects.bulk_create(products, batch_size=100)
        product_index_map = {i: obj.id for i, obj in enumerate(created_products)}

        sku_map: dict[str, str] = dict(
            Product.objects.filter(id__in=[p.id for p in created_products]).values_list(
                "id", "sku_code"
            )
        )

        variant_product_map: list[int] = []
        variants: list[ProductVariant] = []
        for i, data in enumerate(data_list):
            variants_data = data.pop("variants", [])
            if not variants_data:
                sku_code = sku_map.get(product_index_map[i], "SKU")
                variants.append(
                    ProductVariant(
                        product_id=product_index_map[i],
                        company_id=company_id,
                        name="Default",
                        sku_variant_code=f"{sku_code}-DEFAULT",
                        variant_values={},
                        base_price=0,
                    )
                )
                variant_product_map.append(i)
            else:
                sku_code = sku_map.get(product_index_map[i], "SKU")
                for variant_data in variants_data:
                    variant_values = variant_data.get("variant_values", {})
                    raw_suffix = variant_data.get("sku_variant_code", "")
                    final_sku = f"{sku_code}-{raw_suffix}" if raw_suffix else f"{sku_code}-VAR"
                    variants.append(
                        ProductVariant(
                            product_id=product_index_map[i],
                            company_id=company_id,
                            name=_build_variant_name(variant_values),
                            sku_variant_code=final_sku,
                            variant_values=variant_values,
                            base_price=variant_data.get("base_price", 0),
                        )
                    )
                    variant_product_map.append(i)

        _check_codes_free(
            ProductVariant.objects.all(),
            "sku_variant_code",
            [v.sku_variant_code for v in variants],
            company_id,
            None,
        )
        created_variants = ProductVariant.objects.bulk_create(variants, batch_size=100)

        created_variants_by_product: dict[int, list[ProductVariant]] = {
            i: [] for i in range(len(data_list))
        }
        for j, variant in enumerate(created_variants):
            created_variants_by_product[variant_product_map[j]].append(variant)

        from apps.purchasing.models import ProductSupplier

        suppliers_to_create = []
        for i, (s_id, s_link) in enumerate(supplier_info):
            if s_id:
                suppliers_to_create.append(
                    ProductSupplier(
                        product_id=product_index_map[i],
                        supplier_id=s_id,
                        company_id=company_id,
                        supplier_link=s_link or None,
                    )
                )
        if suppliers_to_create:
            ProductSupplier.objects.bulk_create(suppliers_to_create, ignore_conflicts=True)

        return [
            {
                "id": str(product.id),
                "name": product.name,
                # Set by a DB trigger, so the instance is stale; use the re-read value.
                "sku_code": sku_map[product_index_map[i]],
                "variants": [
                    {
                        "id": str(v.id),
                        "name": v.name,
                        "sku_variant_code": v.sku_variant_code,
                    }
                    for v in created_variants_by_product[i]
                ],
            }
            for i, product in enumerate(created_products)
        ]

    @_sku_clash_as_error()
    @transaction.atomic
    def save_variants(
        self,
        product_id: str,
        company_id: str,
        variant_options: dict[str, list[str]],
        variants: list[dict],
    ) -> dict[str, Any]:
        product = Product.objects.select_for_update().get(id=product_id, company_id=company_id)
        product.variant_options = variant_options
        product.save(update_fields=["variant_options", "udate"])

        typed = [v for v in variants if v.get("sku_variant_code")]
        _check_codes_free(
            ProductVariant.objects.exclude(
                product_id=product_id, id__in=[v["id"].strip() for v in typed if v.get("id")]
            ),
            "sku_variant_code",
            [v["sku_variant_code"] for v in typed],
            company_id,
            getattr(product, "business_entity_id"),
        )

        incoming_ids: set[str] = set()
        created_count = 0
        updated_count = 0

        for v_data in variants:
            variant_id = (v_data.get("id") or "").strip()
            variant_values = v_data.get("variant_values", {})
            sku_variant_code = v_data.get("sku_variant_code", "")
            base_price = v_data.get("base_price", 0)
            name = _build_variant_name(variant_values)

            if variant_id:
                try:
                    variant = ProductVariant.objects.select_for_update().get(
                        id=variant_id, product_id=product_id, company_id=company_id
                    )
                    variant.name = name
                    variant.base_price = base_price
                    if sku_variant_code:
                        variant.sku_variant_code = sku_variant_code
                    variant.is_active = True
                    variant.save(
                        update_fields=[
                            "name",
                            "base_price",
                            "sku_variant_code",
                            "is_active",
                            "udate",
                        ]
                    )
                    incoming_ids.add(str(variant.id))
                    updated_count += 1
                except ProductVariant.DoesNotExist:
                    new_variant = ProductVariant.objects.create(
                        product_id=product_id,
                        company_id=company_id,
                        name=name,
                        variant_values=variant_values,
                        sku_variant_code=sku_variant_code,
                        base_price=base_price,
                    )
                    incoming_ids.add(str(new_variant.id))
                    created_count += 1
            else:
                new_variant = ProductVariant.objects.create(
                    product_id=product_id,
                    company_id=company_id,
                    name=name,
                    variant_values=variant_values,
                    sku_variant_code=sku_variant_code,
                    base_price=base_price,
                )
                incoming_ids.add(str(new_variant.id))
                created_count += 1

        stale_qs = ProductVariant.objects.filter(
            product_id=product_id, company_id=company_id, is_active=True
        ).exclude(id__in=list(incoming_ids))

        deactivated: list[str] = []
        kept_with_stock: list[str] = []
        for v in stale_qs.select_for_update():
            if v.total_incoming_qty == 0 and v.total_available_qty == 0:
                v.is_active = False
                v.save(update_fields=["is_active", "udate"])
                deactivated.append(str(v.id))
            else:
                kept_with_stock.append(str(v.id))

        return {
            "product_id": str(product.id),
            "created": created_count,
            "updated": updated_count,
            "deactivated": deactivated,
            "kept_with_stock": kept_with_stock,
        }

    def _trigger_shopee_product_update(self, product_id: str) -> None:
        from apps.catalog.models import Product
        from apps.marketplace.models import MarketplaceConnection
        from apps.marketplace.shopee.product_push import ShopeeProductPushService

        try:
            product = Product.objects.select_related("category").get(id=product_id)
        except Product.DoesNotExist:
            return

        connections = MarketplaceConnection.objects.filter(
            platform="SHOPEE",
            is_active=True,
            company=product.company,
        ).select_related("shopee_shop")

        if not connections.exists():
            return

        service = ShopeeProductPushService()
        for connection in connections:
            if not connection.shopee_shop:
                continue
            try:
                service.update_product(product, connection.shopee_shop)
            except Exception:
                logger.warning(
                    "Shopee product update trigger failed for product %s on shop %s",
                    product_id,
                    connection.shopee_shop.shop_id,
                    exc_info=True,
                )

    @transaction.atomic
    def update_product(self, product_id: str, company_id: str, changes: dict[str, Any]) -> Product:
        fields = dict(changes)
        if "business_entity_id" in fields:
            product = self.move_to_business_entity(
                product_id, fields.pop("business_entity_id"), company_id
            )
        else:
            product = Product.objects.select_for_update().get(id=product_id, company_id=company_id)
        for name, value in fields.items():
            setattr(product, name, value)
        product.save()
        return product

    @_sku_clash_as_error()
    @transaction.atomic
    def move_to_business_entity(
        self, product_id: str, business_entity_id: str | None, company_id: str
    ) -> Product:
        from apps.marketplace.models import BusinessEntity, ProductEntityConflict

        try:
            product = Product.objects.select_for_update().get(id=product_id, company_id=company_id)
            business_entity = (
                None
                if business_entity_id is None
                else BusinessEntity.objects.get(id=business_entity_id, company_id=company_id)
            )
        except (Product.DoesNotExist, BusinessEntity.DoesNotExist):
            raise ValueError("Product or business entity not found for this company")

        old_entity_id = getattr(product, "business_entity_id")
        new_entity_id = business_entity.id if business_entity else None
        if new_entity_id != old_entity_id:
            if business_entity is None and self._has_stock_or_open_orders(product):
                raise EntityClearRefusedError(
                    "Cannot clear the business entity while the product has stock "
                    "or open sales or purchase orders"
                )
            _check_codes_free(
                Product.objects.exclude(pk=product.pk),
                "sku_code",
                [product.sku_code],
                company_id,
                new_entity_id,
            )
            _check_codes_free(
                ProductVariant.objects.exclude(product=product),
                "sku_variant_code",
                list(product.variants.values_list("sku_variant_code", flat=True)),
                company_id,
                new_entity_id,
            )
            product.business_entity = business_entity
            product.save(update_fields=["business_entity", "udate"])
            if business_entity is not None:
                now = timezone.now()
                ProductEntityConflict.objects.filter(
                    product=product, resolved_at__isnull=True
                ).update(resolved_at=now, udate=now)
            logger.info(
                "Product %s moved from business entity %s to %s",
                product.id,
                old_entity_id,
                new_entity_id,
            )
        return product

    def _has_stock_or_open_orders(self, product: Product) -> bool:
        from apps.inventory.models import ProductCogs, ProductVariantWarehouse
        from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail
        from apps.sales.models import SalesOrder, SalesOrderItem

        closed_sales = [
            SalesOrder.OrderStatus.COMPLETED,
            SalesOrder.OrderStatus.CANCELLED,
            SalesOrder.OrderStatus.RETURNED,
        ]
        closed_purchases = [PurchaseOrder.POStatus.COMPLETED, PurchaseOrder.POStatus.CANCELLED]
        return (
            ProductVariantWarehouse.objects.filter(
                product_variant__product=product, physical_qty__gt=0
            ).exists()
            or ProductCogs.objects.filter(
                product_variant__product=product, is_active=True, remaining_qty__gt=0
            ).exists()
            or SalesOrderItem.objects.filter(product_variant__product=product)
            .exclude(sales_order__status__in=closed_sales)
            .exists()
            or PurchaseOrderDetail.objects.filter(product_variant__product=product)
            .exclude(purchase_order__status__in=closed_purchases)
            .exists()
        )

    def update_variant_base_price(
        self, variant_id: str, base_price: Decimal
    ) -> dict[str, str | Decimal]:
        from apps.catalog.models import ProductVariant

        variant = ProductVariant.objects.get(id=variant_id)
        variant.base_price = base_price
        variant.save(update_fields=["base_price", "udate"])
        return {"id": str(variant.id), "base_price": variant.base_price}

    def upsert_dimension_image(
        self,
        product: "Product",
        dim_key: str,
        dim_value: str,
        photo_file: Any,
    ) -> Any:
        allowed_keys = {k for k in [product.dim1_key, product.dim2_key] if k}
        if allowed_keys and dim_key not in allowed_keys:
            raise ValueError(
                f"dim_key '{dim_key}' is not a configured dimension for this product "
                f"(allowed: {', '.join(sorted(allowed_keys))})"
            )

        prepare_catalog_photo_upload(photo_file)
        existing = ProductDimensionImage.objects.filter(
            product=product, dim_key=dim_key, dim_value=dim_value
        ).first()
        if existing:
            if existing.photo:
                existing.photo.delete(save=False)
            existing.photo = photo_file
            existing.save(update_fields=["photo", "udate"])
            return existing
        return ProductDimensionImage.objects.create(
            product=product,
            company_id=product.company_id,  # type: ignore[attr-defined]
            dim_key=dim_key,
            dim_value=dim_value,
            photo=photo_file,
        )

    def delete_dimension_image(
        self,
        product: "Product",
        dim_key: str,
        dim_value: str,
    ) -> None:
        dim_img = ProductDimensionImage.objects.filter(
            product=product, dim_key=dim_key, dim_value=dim_value
        ).first()
        if dim_img is None:
            raise ValueError("Dimension image not found")
        if dim_img.photo:
            dim_img.photo.delete(save=False)
        dim_img.delete()

    def cleanup_orphan_dimension_images(
        self, product_id: str, old_dim1_key: str, old_dim2_key: str
    ) -> None:
        try:
            product = Product.objects.get(id=product_id)
        except Product.DoesNotExist:
            return

        keys_to_clean: set[str] = set()
        if old_dim1_key and old_dim1_key != product.dim1_key:
            keys_to_clean.add(old_dim1_key)
        if old_dim2_key and old_dim2_key != product.dim2_key:
            keys_to_clean.add(old_dim2_key)

        if not keys_to_clean:
            return

        orphans = list(
            ProductDimensionImage.objects.filter(product=product, dim_key__in=keys_to_clean)
        )
        for orphan in orphans:
            if orphan.photo:
                orphan.photo.delete(save=False)
        ProductDimensionImage.objects.filter(product=product, dim_key__in=keys_to_clean).delete()

    def _trigger_shopee_price_update(self, listing_ids: list[str], company_id: str) -> None:
        from apps.catalog.models import ProductVariantMarketplace
        from apps.marketplace.models import MarketplaceConnection
        from apps.marketplace.shopee.product_push import ShopeeProductPushService

        connections = MarketplaceConnection.objects.filter(
            platform="SHOPEE",
            is_active=True,
            company_id=company_id,
        ).select_related("shopee_shop")

        if not connections.exists():
            return

        service = ShopeeProductPushService()
        for connection in connections:
            if not connection.shopee_shop:
                continue
            listings = ProductVariantMarketplace.objects.filter(
                id__in=listing_ids,
                marketplace=connection.shopee_shop.marketplace,
                is_active=True,
                shopee_item_id__isnull=False,
                shopee_model_id__isnull=False,
            )
            for listing in listings:
                try:
                    service.update_price_for_listing(listing, connection.shopee_shop)
                except Exception:
                    logger.warning(
                        "Shopee price update trigger failed for listing %s on shop %s",
                        listing.id,
                        connection.shopee_shop.shop_id,
                        exc_info=True,
                    )
