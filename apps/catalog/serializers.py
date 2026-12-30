from decimal import Decimal
from typing import Any
from urllib.parse import quote

from django.conf import settings
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from apps.catalog.models import (
    Category,
    Product,
    ProductPhoto,
    ProductVariant,
    ProductVariantMarketplace,
)
from apps.catalog.photos import catalog_photo_url, variant_catalog_photo_url
from apps.catalog.services.product_service import (
    DEFAULT_SKU_SUFFIX,
    MAX_PRODUCT_PHOTOS,
    SKU_MAX_LENGTH,
    VARIANT_SKU_SUFFIX,
    EntityClearRefusedError,
    MirrorRefusedError,
    PhotoSource,
    ProductService,
    SkuClashError,
)
from apps.inventory.services.inventory_service import InventoryService
from apps.marketplace.models import BusinessEntity
from apps.marketplace.selectors import (
    ENTITY_SWITCHED_OFF_MESSAGE,
    get_company_entity,
    is_switched_off_choice,
)
from core.models import Company
from core.serializers import require_own


class CategorySerializer(serializers.ModelSerializer):
    company = serializers.UUIDField(source="company.id", read_only=True)

    class Meta:
        model = Category
        # '__all__' includes all fields: id, name, category_code, description, is_active
        fields = "__all__"


class ProductPhotoSerializer(serializers.ModelSerializer):
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = ProductPhoto
        fields = ["id", "image_url", "order", "is_primary"]

    def get_image_url(self, obj: ProductPhoto) -> str | None:
        return catalog_photo_url(
            obj.image, str(getattr(obj, "product_id")), PhotoSource.GALLERY, str(obj.id)
        )


class ReorderPhotosSerializer(serializers.Serializer):
    photo_ids = serializers.ListField(child=serializers.CharField(), max_length=MAX_PRODUCT_PHOTOS)

    def validate_photo_ids(self, value: list[str]) -> list[ProductPhoto]:
        photos = {
            str(p.id): p for p in ProductPhoto.objects.filter(product=self.context["product"])
        }
        if len(set(value)) != len(value) or not set(value) <= photos.keys():
            raise serializers.ValidationError("Photo not found")
        return [photos[photo_id] for photo_id in value]


class VariantMarketplaceSerializer(serializers.ModelSerializer):
    marketplace_id = serializers.UUIDField(source="marketplace.id", read_only=True)

    class Meta:
        model = ProductVariantMarketplace
        fields = ["marketplace_id", "selling_price", "discounted_price", "is_active"]


class VariantSerializer(serializers.ModelSerializer):
    # Nest the marketplace pricing inside the variant
    marketplace_listings = VariantMarketplaceSerializer(many=True)
    photo_url = serializers.SerializerMethodField()
    current_cogs = serializers.DecimalField(
        source="stock_variant.current_cogs", max_digits=18, decimal_places=2, read_only=True
    )
    total_available_qty = serializers.IntegerField(
        source="stock_variant.total_available_qty", read_only=True
    )
    total_incoming_qty = serializers.IntegerField(
        source="stock_variant.total_incoming_qty", read_only=True
    )
    unit_stock_cost = serializers.SerializerMethodField()
    stock_cost_total = serializers.SerializerMethodField()

    class Meta:
        model = ProductVariant
        fields = [
            "id",
            "name",
            "sku_variant_code",
            "variant_values",
            "base_price",
            "current_cogs",
            "unit_stock_cost",
            "stock_cost_total",
            "total_available_qty",
            "total_incoming_qty",
            "marketplace_listings",
            "is_active",
            "photo_url",
        ]

    def get_unit_stock_cost(self, obj: ProductVariant) -> str:
        return format(InventoryService.stock_cost(obj)[0], ".2f")

    def get_stock_cost_total(self, obj: ProductVariant) -> str:
        return format(InventoryService.stock_cost(obj)[1], ".2f")

    def get_photo_url(self, obj: ProductVariant) -> str | None:
        return catalog_photo_url(
            obj.photo, str(getattr(obj, "product_id")), PhotoSource.VARIANT, str(obj.id)
        )


def _mirror_link(product: Product) -> dict[str, Any]:
    entity = product.business_entity
    assert entity is not None  # both ends of a mirror link keep their entity
    return {
        "id": str(product.id),
        "business_entity": str(entity.id),
        "business_entity_name": entity.name,
    }


def _choosable_entity(
    serializer: serializers.Serializer, value: str, stored_id: object = None
) -> BusinessEntity:
    company = serializer.context["request"].user.profile.company
    entity = get_company_entity(company, value)
    if is_switched_off_choice(entity, stored_id):
        raise serializers.ValidationError(ENTITY_SWITCHED_OFF_MESSAGE)
    return entity


class ProductSerializer(serializers.ModelSerializer):
    company_id = serializers.UUIDField(source="company.id", read_only=True)
    category_id = serializers.UUIDField(source="category.id", read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True)
    master_category_key = serializers.CharField(
        source="category.master_category_key", read_only=True
    )

    variants = serializers.SerializerMethodField()
    photos = ProductPhotoSerializer(many=True, read_only=True)

    dim1_key = serializers.CharField(required=False, allow_blank=True, default="")
    dim2_key = serializers.CharField(required=False, allow_blank=True, default="")
    dim1_options = serializers.JSONField(required=False, default=list)
    dim2_options = serializers.JSONField(required=False, default=list)
    dimension_images = serializers.SerializerMethodField()
    business_entity = serializers.CharField(
        source="business_entity_id", required=False, allow_null=True
    )
    total_qty = serializers.IntegerField(source="stock_product.total_qty", read_only=True)
    total_cogs = serializers.IntegerField(source="stock_product.total_cogs", read_only=True)
    mirror_of = serializers.SerializerMethodField()
    mirrors = serializers.SerializerMethodField()

    def get_mirror_of(self, obj: Product) -> dict[str, Any] | None:
        return _mirror_link(obj.mirror_of) if obj.mirror_of else None

    def get_mirrors(self, obj: Product) -> list[dict[str, Any]]:
        return [
            {**_mirror_link(mirror), "is_active": mirror.is_active} for mirror in obj.mirrors.all()
        ]

    def validate_business_entity(self, value: str | None) -> str | None:
        if value is None:
            return None
        stored_id = getattr(self.instance, "business_entity_id", None)
        return str(_choosable_entity(self, value, stored_id).id)

    def update(self, instance: Product, validated_data: dict[str, Any]) -> Product:
        try:
            return ProductService().update_product(
                product_id=str(instance.id),
                company_id=str(getattr(instance, "company_id")),
                changes=validated_data,
            )
        except (EntityClearRefusedError, SkuClashError) as err:
            raise serializers.ValidationError({"business_entity": str(err)}) from err
        except MirrorRefusedError as err:
            raise serializers.ValidationError({err.field: str(err)}) from err

    def get_variants(self, obj: Product) -> Any:
        variants = obj.variants.all()
        # Re-querying would drop the view's prefetch and cost queries per product.
        if not all(hasattr(v, "layer_qty") for v in variants):
            variants = InventoryService.with_stock_cost(variants)
        return VariantSerializer(variants, many=True, context=self.context).data

    def get_dimension_images(self, obj: Product) -> list[dict]:
        request = self.context.get("request")
        results = []
        for di in obj.dimension_images.all():
            if settings.MEDIA_STORAGE == "local":
                proxy_url = catalog_photo_url(
                    di.photo, str(obj.id), PhotoSource.DIMENSION, str(di.id)
                )
                if proxy_url and request is not None:
                    proxy_url = request.build_absolute_uri(proxy_url)
            elif request is not None:
                proxy_url = request.build_absolute_uri(
                    f"/product/{obj.id}/photo-proxy/"
                    f"?dim_key={quote(di.dim_key)}&dim_value={quote(di.dim_value)}"
                )
            else:
                proxy_url = di.photo.url if di.photo else None
            results.append(
                {
                    "dim_key": di.dim_key,
                    "dim_value": di.dim_value,
                    "photo_url": proxy_url,
                }
            )
        return results

    class Meta:
        model = Product
        fields = [
            "id",
            "company_id",
            "category_id",
            "category_name",
            "business_entity",
            "mirror_of",
            "mirrors",
            "name",
            "description",
            "sku_code",
            "total_qty",
            "total_cogs",
            "variant_options",
            "dim1_key",
            "dim2_key",
            "dim1_options",
            "dim2_options",
            "dimension_images",
            "specifications",
            "weight",
            "length",
            "width",
            "height",
            "is_active",
            "master_category_key",
            "variants",
            "photos",
        ]


class UpdateVariantPriceSerializer(serializers.Serializer):
    base_price = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=0)


class UpdatePriceItemSerializer(serializers.Serializer):
    variant_id = serializers.CharField()
    marketplace_id = serializers.CharField()
    selling_price = serializers.DecimalField(max_digits=18, decimal_places=2)
    discounted_price = serializers.DecimalField(
        max_digits=18, decimal_places=2, required=False, allow_null=True
    )


class SaveVariantItemSerializer(serializers.Serializer):
    id = serializers.CharField(required=False, allow_blank=True, allow_null=True, default="")
    variant_values = serializers.DictField(
        child=serializers.CharField(allow_blank=True), default=dict
    )
    sku_variant_code = serializers.CharField(required=False, allow_blank=True, default="")
    base_price = serializers.DecimalField(
        max_digits=18, decimal_places=2, min_value=0, default=Decimal("0")
    )


class SaveVariantsSerializer(serializers.Serializer):
    variant_options = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()), default=dict
    )
    variants = SaveVariantItemSerializer(many=True)


class CreateMirrorSerializer(serializers.Serializer):
    business_entity = serializers.CharField()

    def validate_business_entity(self, value: str) -> Any:
        return _choosable_entity(self, value).id


class UpdateMirrorSerializer(serializers.Serializer):
    is_active = serializers.BooleanField()


class OwnCompanyId:
    """Field default: the signed-in user's company id, never one sent by the client."""

    requires_context = True

    def __call__(self, field: serializers.Field) -> str:
        return str(_own_company(field).id)


def _own_company(field: serializers.Field) -> Company:
    profile = getattr(field.context["request"].user, "profile", None)
    if profile is None:
        raise PermissionDenied("User has no company profile")
    company: Company = profile.company
    return company


class ProductCreateSerializer(serializers.ModelSerializer):
    company_id = serializers.HiddenField(default=OwnCompanyId())
    category_id = serializers.CharField(write_only=True)
    master_category_key = serializers.CharField(
        source="category.master_category_key", read_only=True
    )
    variant_options = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()), required=False, default=dict
    )
    variants = SaveVariantItemSerializer(many=True, required=False, default=list)
    description = serializers.CharField(required=True, min_length=25, max_length=5000)
    supplier_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None, write_only=True
    )
    supplier_link = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None, write_only=True
    )

    class Meta:
        model = Product
        fields = [
            "company_id",
            "category_id",
            "name",
            "description",
            "variant_options",
            "specifications",
            "weight",
            "length",
            "width",
            "height",
            "master_category_key",
            "variants",
            "supplier_id",
            "supplier_link",
        ]

    def validate_supplier_id(self, value: str | None) -> str | None:
        if not value:
            return None
        from apps.purchasing.models import Supplier

        return require_own(_own_company(self), Supplier.objects.all(), value, "Supplier not found")

    def validate_category_id(self, value: str) -> str:
        return require_own(_own_company(self), Category.objects.all(), value, "Category not found")


class BulkVariantItemSerializer(SaveVariantItemSerializer):
    sku_variant_code = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=SKU_MAX_LENGTH,
        trim_whitespace=False,
    )


class BulkProductCreateSerializer(ProductCreateSerializer):
    """Bulk Import only: keeps the submitted SKU codes exactly."""

    sku = serializers.CharField(
        source="sku_code",
        required=False,
        allow_blank=True,
        allow_null=True,
        write_only=True,
        max_length=SKU_MAX_LENGTH,
        trim_whitespace=False,
    )
    variants = BulkVariantItemSerializer(many=True, required=False, default=list)

    class Meta(ProductCreateSerializer.Meta):
        fields = ProductCreateSerializer.Meta.fields + ["sku"]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        sku = attrs["sku_code"] = attrs.get("sku_code") or ""  # null means missing
        variants = attrs.get("variants", [])
        suffix = VARIANT_SKU_SUFFIX if variants else DEFAULT_SKU_SUFFIX
        if not variants or any(not v["sku_variant_code"] for v in variants):
            if len(sku) + len(suffix) > SKU_MAX_LENGTH:
                raise serializers.ValidationError(
                    {"sku": f"SKU is too long for the generated {suffix} variant SKU."}
                )
        return attrs


class ProductVariantStockSerializer(serializers.ModelSerializer):
    product = serializers.CharField(source="product.id", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_sku = serializers.CharField(source="product.sku_code", read_only=True)
    category_name = serializers.CharField(source="product.category.name", read_only=True)
    total_available_qty = serializers.IntegerField(
        source="stock_variant.total_available_qty", read_only=True
    )
    physical_qty = serializers.SerializerMethodField()
    product_supplier_link = serializers.SerializerMethodField()
    product_photo_url = serializers.SerializerMethodField()
    mirror_of = serializers.SerializerMethodField()

    class Meta:
        model = ProductVariant
        fields = [
            "id",
            "name",
            "sku_variant_code",
            "product",
            "product_name",
            "product_sku",
            "category_name",
            "base_price",
            "total_available_qty",
            "physical_qty",
            "product_supplier_link",
            "product_photo_url",
            "is_active",
            "last_unit_price_foreign",
            "last_currency",
            "last_discounted_unit_price_foreign",
            "mirror_of",
        ]

    def get_mirror_of(self, obj: ProductVariant) -> dict[str, Any] | None:
        source = obj.product.mirror_of
        return _mirror_link(source) if source else None

    def get_product_supplier_link(self, obj: ProductVariant) -> str | None:
        req = self.context.get("request")
        params = getattr(req, "query_params", None) or getattr(req, "GET", {})
        supplier_id = params.get("supplier_id")
        qs = obj.product.product_suppliers
        if supplier_id:
            ps = qs.filter(supplier_id=supplier_id).first()
        else:
            ps = qs.first()
        return ps.supplier_link if ps else None

    def get_product_photo_url(self, obj: ProductVariant) -> str | None:
        return variant_catalog_photo_url(obj)

    def get_physical_qty(self, obj: ProductVariant) -> int:
        req = self.context.get("request")
        # DRF wraps the request with .query_params; plain WSGIRequest uses .GET
        params = getattr(req, "query_params", None) or getattr(req, "GET", {})
        warehouse_id = params.get("warehouse")
        if warehouse_id:
            stock = obj.stock_variant.warehouse_stocks.filter(warehouse_id=warehouse_id).first()
            return stock.physical_qty if stock else 0
        from django.db.models import Sum

        result = obj.stock_variant.warehouse_stocks.aggregate(total=Sum("physical_qty"))
        return result["total"] or 0
