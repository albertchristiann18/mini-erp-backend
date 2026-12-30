import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import ulid
from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, QuerySet, Subquery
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

SKU_MAX_LENGTH = 100
VARIANT_SKU_SUFFIX = "-VAR"
DEFAULT_SKU_SUFFIX = "-DEFAULT"
MAX_PRODUCT_PHOTOS = 9
MAX_CATALOG_PHOTO_BYTES = 10 * 1024 * 1024
MAX_CATALOG_PHOTO_PIXELS = 25_000_000
_STOCK_FIGURES = (
    "total_incoming_qty",
    "total_outgoing_qty",
    "total_available_qty",
    "current_cogs",
)
_PURCHASE_PRICE_FIELDS = (
    "last_unit_price_foreign",
    "last_currency",
    "last_discounted_unit_price_foreign",
    "price_updated_at",
)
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


class MirrorRefusedError(ValueError):
    """A rule of mirrored products refuses the change; `field` names the input at fault."""

    def __init__(self, message: str, field: str = "error") -> None:
        super().__init__(message)
        self.field = field


_SIZE_FIELDS = ("variant_options", "dim1_key", "dim2_key", "dim1_options", "dim2_options")
_FOLLOWS_SOURCE = "Sizes and colours follow the source product"


def _refuse_mirror_size_change(product: Product, changes: dict[str, Any]) -> None:
    for name in _SIZE_FIELDS:
        if name in changes and (changes[name] or None) != (getattr(product, name) or None):
            raise MirrorRefusedError(_FOLLOWS_SOURCE)


def _check_mirror_codes_free(new: list[ProductVariant]) -> None:
    """Refuse a (business entity, code) pair wanted twice or already held by a variant."""
    wanted = Counter(
        (str(getattr(v.product, "business_entity_id")), v.sku_variant_code) for v in new
    )
    taken = next((code for (_, code), count in wanted.items() if count > 1), None)
    if taken is None:
        held = ProductVariant.objects.filter(
            business_entity_id__in={entity for entity, _ in wanted},
            sku_variant_code__in={code for _, code in wanted},
        ).values_list("business_entity_id", "sku_variant_code")
        taken = next((code for entity, code in held if (str(entity), code) in wanted), None)
    if taken is not None:
        raise SkuClashError(f"SKU code '{taken}' is already used in this business entity")


def sync_mirror_variants(sources: Iterable[Product]) -> list[ProductVariant]:
    """Give every mirror its source's sizes and colours; returns the variants created.
    The caller holds the source products' row locks."""
    by_id = {str(source.pk): source for source in sources}
    mirrors = list(
        Product.objects.select_for_update().filter(mirror_of__in=list(by_id)).order_by("pk")
    )
    if not mirrors:
        return []
    # Re-read: the database may have filled codes the source rows were saved without.
    source_variants: defaultdict[str, list[ProductVariant]] = defaultdict(list)
    for original in ProductVariant.objects.filter(product__in=list(by_id)).order_by("pk"):
        source_variants[str(getattr(original, "product_id"))].append(original)
    existing = {
        (getattr(v, "product_id"), getattr(v, "mirror_of_id")): v
        for v in ProductVariant.objects.filter(product__in=mirrors, mirror_of__isnull=False)
    }
    now = timezone.now()
    created: list[ProductVariant] = []
    changed: list[ProductVariant] = []
    for mirror in mirrors:
        source_id = str(getattr(mirror, "mirror_of_id"))
        source = by_id[source_id]
        for original in source_variants[source_id]:
            variant = existing.get((mirror.pk, original.pk))
            if variant is None:
                created.append(
                    ProductVariant(
                        product=mirror,
                        company_id=getattr(source, "company_id"),
                        mirror_of=original,
                        name=original.name,
                        variant_values=original.variant_values,
                        sku_variant_code=original.sku_variant_code,
                        base_price=original.base_price,
                        is_active=original.is_active,
                    )
                )
            elif (variant.name, variant.variant_values, variant.is_active) != (
                original.name,
                original.variant_values,
                original.is_active,
            ):
                variant.name = original.name
                variant.variant_values = original.variant_values
                variant.is_active = original.is_active
                variant.udate = now  # bulk_update skips auto_now
                changed.append(variant)
        for name in _SIZE_FIELDS:
            setattr(mirror, name, getattr(source, name))
        mirror.udate = now
    if created:
        _check_mirror_codes_free(created)
    Product.objects.bulk_update(mirrors, [*_SIZE_FIELDS, "udate"])
    ProductVariant.objects.bulk_create(created)
    ProductVariant.objects.bulk_update(changed, ["name", "variant_values", "is_active", "udate"])
    return created


def _copy_file(source: FieldFile, target: FieldFile) -> bool:
    """A real copy, for files that are deleted along with the row that replaces them.
    False when the source file is missing from storage."""
    try:
        content = source.open("rb")
    except FileNotFoundError:
        return False
    with content:
        target.save(f"{uuid4().hex}{Path(source.name or '').suffix}", content, save=False)
    return True


class ProductService:
    @_sku_clash_as_error()
    @transaction.atomic
    def create_mirror(self, source_id: str, business_entity_id: str, company_id: str) -> Product:
        """Create another business entity's mirrored copy of a product."""
        source = Product.objects.select_for_update().get(id=source_id, company_id=company_id)
        entity_id = getattr(source, "business_entity_id")
        if entity_id is None:
            raise MirrorRefusedError("Give the product a business entity before mirroring it")
        if getattr(source, "mirror_of_id") is not None:
            raise MirrorRefusedError("A mirrored product cannot be mirrored")
        if business_entity_id == entity_id:
            raise MirrorRefusedError("The product already belongs to this business entity")
        if source.mirrors.filter(business_entity_id=business_entity_id).exists():
            raise MirrorRefusedError("This business entity already has a mirror of the product")
        _check_codes_free(
            Product.objects.all(), "sku_code", [source.sku_code], company_id, business_entity_id
        )

        mirror = Product.objects.create(
            mirror_of=source,
            business_entity_id=business_entity_id,
            company_id=company_id,
            category_id=getattr(source, "category_id"),
            name=source.name,
            description=source.description,
            sku_code=source.sku_code,
            specifications=source.specifications,
            shipping_config=source.shipping_config,
            product_photo=source.product_photo.name,
            weight=source.weight,
            length=source.length,
            width=source.width,
            height=source.height,
            **{name: getattr(source, name) for name in _SIZE_FIELDS},
        )
        variants = sync_mirror_variants([source])
        # sync covers every mirror of the source; older mirrors have all variants already
        copied = []
        for variant in variants:
            copied_from = cast(ProductVariant, variant.mirror_of)
            if not copied_from.photo:
                continue
            if _copy_file(copied_from.photo, variant.photo):
                copied.append(variant)
            else:
                logger.warning(
                    "Mirror made without a missing photo: variant %s of product %s",
                    copied_from.pk,
                    source.pk,
                )
        ProductVariant.objects.bulk_update(copied, ["photo"])

        dimension_images = []
        for original in source.dimension_images.filter(company_id=company_id):
            image = ProductDimensionImage(
                product=mirror,
                company_id=company_id,
                dim_key=original.dim_key,
                dim_value=original.dim_value,
            )
            if original.photo and not _copy_file(original.photo, image.photo):
                logger.warning(
                    "Mirror made without a missing photo: dimension image %s of product %s",
                    original.pk,
                    source.pk,
                )
            dimension_images.append(image)
        ProductDimensionImage.objects.bulk_create(dimension_images)
        # Gallery files are shared: nothing deletes them.
        ProductPhoto.objects.bulk_create(
            [
                ProductPhoto(
                    product=mirror,
                    company_id=company_id,
                    image=photo.image.name,
                    order=photo.order,
                    is_primary=photo.is_primary,
                )
                for photo in source.photos.filter(company_id=company_id)
            ]
        )
        return mirror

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
    def create_product_with_variants(
        self, validated_data: list | dict, *, literal_variant_skus: bool = False
    ) -> list[dict]:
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
                sku_code=data.get("sku_code", ""),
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
        _check_codes_free(
            Product.objects.all(),
            "sku_code",
            [p.sku_code for p in products if p.sku_code],
            company_id,
            None,
        )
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
                        sku_variant_code=f"{sku_code}{DEFAULT_SKU_SUFFIX}",
                        variant_values={},
                        base_price=0,
                    )
                )
                variant_product_map.append(i)
            else:
                sku_code = sku_map.get(product_index_map[i], "SKU")
                for variant_data in variants_data:
                    variant_values = variant_data.get("variant_values", {})
                    submitted_code = variant_data.get("sku_variant_code", "")
                    if not submitted_code:
                        final_sku = f"{sku_code}{VARIANT_SKU_SUFFIX}"
                    elif literal_variant_skus:
                        final_sku = submitted_code
                    else:
                        final_sku = f"{sku_code}-{submitted_code}"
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
        if getattr(product, "mirror_of_id") is not None:
            return self._save_mirror_variants(product, variant_options, variants)
        product.variant_options = variant_options
        product.save(update_fields=["variant_options", "udate"])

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

        sync_mirror_variants([product])

        return {
            "product_id": str(product.id),
            "created": created_count,
            "updated": updated_count,
            "deactivated": deactivated,
            "kept_with_stock": kept_with_stock,
        }

    def _save_mirror_variants(
        self, product: Product, variant_options: dict[str, list[str]], variants: list[dict]
    ) -> dict[str, Any]:
        """A mirror's variants take a new price or SKU code and nothing else."""
        # A list (catalog import, Shopee push) cannot be sent here; nothing writes it below.
        if not (isinstance(product.variant_options, list) and product.variant_options):
            _refuse_mirror_size_change(product, {"variant_options": variant_options})
        current = {str(v.id): v for v in product.variants.select_for_update()}
        submitted = {(data.get("id") or "").strip(): data for data in variants}
        active_ids = {key for key, v in current.items() if v.is_active}
        if not active_ids <= submitted.keys() <= current.keys() or any(
            data.get("variant_values", {}) != current[key].variant_values
            for key, data in submitted.items()
        ):
            raise MirrorRefusedError(_FOLLOWS_SOURCE)

        now = timezone.now()
        for key, data in submitted.items():
            variant = current[key]
            variant.base_price = data.get("base_price", 0)
            variant.sku_variant_code = data.get("sku_variant_code") or variant.sku_variant_code
            variant.udate = now  # bulk_update skips auto_now
        ProductVariant.objects.bulk_update(
            [current[key] for key in submitted], ["base_price", "sku_variant_code", "udate"]
        )
        return {
            "product_id": str(product.id),
            "created": 0,
            "updated": len(submitted),
            "deactivated": [],
            "kept_with_stock": [],
        }

    @transaction.atomic
    def set_mirror_active(self, product_id: str, company_id: str, is_active: bool) -> None:
        """Stop or resume selling a mirrored product."""
        product = Product.objects.select_for_update().get(id=product_id, company_id=company_id)
        if getattr(product, "mirror_of_id") is None:
            raise MirrorRefusedError("Only a mirrored product can be stopped or resumed")
        product.is_active = is_active
        product.save(update_fields=["is_active", "udate"])
        self._push_mirror_stock(product, company_id)

    def _push_mirror_stock(self, product: Product, company_id: str) -> None:
        from apps.purchasing.services.purchasing_service import PurchaseOrderService

        # The product update sends no stock: push 0 when stopped, the source's figure when resumed.
        variant_ids = [str(pk) for pk in product.variants.values_list("id", flat=True)]
        transaction.on_commit(
            lambda: PurchaseOrderService()._trigger_shopee_sync_batch(variant_ids, company_id)
        )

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
            entity_id = fields.pop("business_entity_id")
            product = self.move_to_business_entity(product_id, entity_id, company_id)
            # Only a swap leaves the entity as it was; the form's is_active would undo its stop.
            if str(getattr(product, "business_entity_id")) != str(entity_id):
                fields.pop("is_active", None)
        else:
            product = Product.objects.select_for_update().get(id=product_id, company_id=company_id)
        is_mirror = getattr(product, "mirror_of_id") is not None
        if is_mirror:
            _refuse_mirror_size_change(product, fields)
        was_active = product.is_active
        for name, value in fields.items():
            setattr(product, name, value)
        product.save()
        if is_mirror and product.is_active != was_active:
            self._push_mirror_stock(product, company_id)
        if not is_mirror and fields.keys() & set(_SIZE_FIELDS):
            sync_mirror_variants([product])
        return product

    @_sku_clash_as_error()
    @transaction.atomic
    def move_to_business_entity(
        self, product_id: str, business_entity_id: str | None, company_id: str
    ) -> Product:
        from apps.marketplace.models import BusinessEntity, ProductEntityConflict
        from apps.purchasing.models import PurchaseOrderDetail

        # Unlocked first look: the form always sends the entity, so only a swap takes these locks.
        swap_expected = (
            business_entity_id is not None
            and Product.objects.filter(
                mirror_of_id=product_id,
                company_id=company_id,
                business_entity_id=business_entity_id,
            ).exists()
        )
        locked_order_ids = (
            self._lock_orders_and_entities(product_id, company_id) if swap_expected else []
        )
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
            if getattr(product, "mirror_of_id") is not None:
                raise MirrorRefusedError(
                    "A mirrored product's business entity cannot be changed", "business_entity"
                )
            if business_entity is None and product.mirrors.exists():
                raise MirrorRefusedError(
                    "Cannot clear the business entity of a mirrored product", "business_entity"
                )
            if (
                business_entity is not None
                and product.mirrors.filter(business_entity=business_entity).exists()
            ):
                if not swap_expected:
                    raise MirrorRefusedError(
                        "A mirror was just added for this business entity: save again",
                        "business_entity",
                    )
                # An order not locked above may have gained a line while we waited.
                lines = PurchaseOrderDetail.objects.filter(product_variant__product=product)
                if lines.exclude(purchase_order__in=locked_order_ids).exists():
                    raise MirrorRefusedError(
                        "An order line was just added for this product: save again",
                        "business_entity",
                    )
                return self._swap_with_mirror(product, business_entity.id, company_id)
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

    def _lock_orders_and_entities(self, product_id: str, company_id: str) -> list[Any]:
        """A swap's first locks: the orders with a line on the source, then the entities.
        Returns the locked order ids."""
        from apps.finance.services.period_service import lock_company_entities
        from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail
        from core.models import Company

        lines = PurchaseOrderDetail.objects.filter(product_variant__product_id=product_id)
        order_ids = list(
            PurchaseOrder.objects.select_for_update()
            .filter(company_id=company_id, pk__in=lines.values("purchase_order"))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        lock_company_entities(Company.objects.get(pk=company_id))
        return order_ids

    def _swap_with_mirror(self, source: Product, entity_id: Any, company_id: str) -> Product:
        """The mirror of `entity_id` becomes the source. Only links and stock rows change:
        ownership is stored on the rows, and each side keeps its codes and listings."""
        from apps.inventory.models import ProductCogs, ProductVariantWarehouse, StockMovement
        from apps.purchasing.models import ProductSupplier, PurchaseOrderDetail

        # Lock order matches order confirm: stock row, layer, variant.
        mirrors = list(Product.objects.select_for_update().filter(mirror_of=source).order_by("pk"))
        mirror = next(m for m in mirrors if getattr(m, "business_entity_id") == entity_id)
        list(
            ProductVariantWarehouse.objects.select_for_update(of=("self",))
            .filter(product_variant__product=source)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        list(
            ProductCogs.objects.select_for_update(of=("self",))
            .filter(product_variant__product=source)
            .order_by("transaction_date", "cdate", "pk")
            .values_list("pk", flat=True)
        )
        family = ProductVariant.objects.filter(product__in=[source, *mirrors]).order_by("pk")
        list(family.select_for_update().values_list("pk", flat=True))
        sync_mirror_variants([source])
        variants = list(family.all())
        # The mirror's variant for each source variant.
        partners = {
            getattr(v, "mirror_of_id"): v for v in variants if getattr(v, "product_id") == mirror.pk
        }
        source_variant_ids = list(partners)
        now = timezone.now()

        # While the mirror's links still say which variant replaces which.
        partner_id = Subquery(
            ProductVariant.objects.filter(
                product=mirror, mirror_of=OuterRef("product_variant")
            ).values("pk")
        )
        ProductVariantWarehouse.objects.filter(product_variant__in=source_variant_ids).update(
            product_variant=partner_id, udate=now
        )
        ProductCogs.objects.filter(product_variant__in=source_variant_ids).update(
            product_variant=partner_id, udate=now
        )
        StockMovement.objects.filter(product_variant__in=source_variant_ids).update(
            product_variant=partner_id, udate=now
        )
        PurchaseOrderDetail.objects.filter(product_variant__in=source_variant_ids).update(
            product_variant=partner_id, udate=now
        )

        for variant in variants:
            if getattr(variant, "product_id") == source.pk:
                partner = partners[variant.pk]
                for name in _STOCK_FIGURES:
                    setattr(partner, name, getattr(variant, name))
                    setattr(variant, name, 0)
                for name in _PURCHASE_PRICE_FIELDS:
                    setattr(partner, name, getattr(variant, name))
                    setattr(variant, name, None)
                variant.mirror_of = partner
            elif getattr(variant, "product_id") == mirror.pk:
                variant.mirror_of = None
            else:
                variant.mirror_of = partners[getattr(variant, "mirror_of_id")]
            variant.udate = now  # bulk_update skips auto_now
        ProductVariant.objects.bulk_update(
            variants, ["mirror_of", *_STOCK_FIGURES, *_PURCHASE_PRICE_FIELDS, "udate"]
        )

        # A stopped link stays stopped, on whichever side is not the buyer.
        mirror.is_active, source.is_active = source.is_active, mirror.is_active
        mirror.total_qty, mirror.total_cogs = source.total_qty, source.total_cogs
        source.total_qty = source.total_cogs = 0
        products = [source, *mirrors]
        for product in products:
            product.mirror_of = None if product.pk == mirror.pk else mirror
            product.udate = now
        Product.objects.bulk_update(
            products, ["mirror_of", "is_active", "total_qty", "total_cogs", "udate"]
        )

        ProductSupplier.objects.filter(product=source).exclude(
            supplier__in=ProductSupplier.objects.filter(product=mirror).values("supplier")
        ).update(product=mirror, udate=now)
        self._push_mirror_stock(mirror, company_id)
        logger.info("Product %s swapped roles with its mirror %s", source.pk, mirror.pk)
        return Product.objects.get(pk=source.pk)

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
