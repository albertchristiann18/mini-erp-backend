import mimetypes
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Type

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.db import models, transaction
from django.db.models import Prefetch, QuerySet
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer

from apps.catalog.constants.categories import MASTER_CATEGORY
from apps.catalog.models import (
    Category,
    Product,
    ProductPhoto,
    ProductVariant,
    ProductVariantMarketplace,
)
from apps.catalog.photos import catalog_photo_url
from apps.catalog.serializers import (
    BulkProductCreateSerializer,
    CategorySerializer,
    CreateMirrorSerializer,
    ProductCreateSerializer,
    ProductPhotoSerializer,
    ProductSerializer,
    ProductVariantStockSerializer,
    ReorderPhotosSerializer,
    UpdateMirrorSerializer,
    UpdatePriceItemSerializer,
    UpdateVariantPriceSerializer,
)
from apps.catalog.services import product_service
from apps.catalog.services.product_service import PhotoSource
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.services.stock_value_service import assert_no_stock_layers
from core.permissions import IsStaffOrReadOnly
from core.private_media import local_file_response
from core.utils import active_unless_asked


def _prepare_uploaded_photo(upload: UploadedFile) -> None:
    try:
        product_service.prepare_catalog_photo_upload(upload)
    except ValueError as exc:
        raise ValidationError({"error": str(exc)}) from exc


@contextmanager
def _refusal_as_400() -> Iterator[None]:
    try:
        yield
    except (product_service.SkuClashError, product_service.MirrorRefusedError) as err:
        raise ValidationError({"error": str(err)}) from err


class CategoryViewSet(viewsets.ModelViewSet):
    serializer_class = CategorySerializer
    permission_classes = [IsStaffOrReadOnly]

    def perform_create(self, serializer: Serializer) -> None:
        serializer.save(company=self.request.user.profile.company)

    def get_queryset(self) -> QuerySet["Category"]:
        qs = active_unless_asked(
            Category.objects.filter(company=self.request.user.profile.company), self
        )
        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(name__icontains=search)
        return qs.order_by("name")

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        linked_products = list(Product.objects.filter(category=instance).values("name", "sku_code"))
        if linked_products:
            return Response(
                {
                    "error": "Cannot delete category — products are linked",
                    "products": linked_products,
                },
                status=status.HTTP_409_CONFLICT,
            )
        self.perform_destroy(instance)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.none()
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet[Product]:
        profile = getattr(self.request.user, "profile", None)
        if profile is None:
            return Product.objects.none()
        qs = Product.objects.filter(company=profile.company)
        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(models.Q(name__icontains=search) | models.Q(sku_code__icontains=search))
        category_id = self.request.query_params.get("category")
        if category_id:
            qs = qs.filter(category_id=category_id)
        ordering = self.request.query_params.get("ordering")
        ALLOWED_ORDERINGS = {"name", "-name", "sku_code", "-sku_code"}
        sort = [ordering] if ordering in ALLOWED_ORDERINGS else []
        qs = qs.order_by(*sort, "pk")
        return qs.select_related(
            "company", "category", "mirror_of__business_entity"
        ).prefetch_related(
            "dimension_images",
            "photos",
            Prefetch(
                "variants",
                queryset=InventoryService.with_stock_cost(
                    ProductVariant.objects.select_related("mirror_of").prefetch_related(
                        "marketplace_listings__marketplace"
                    )
                ),
            ),
            Prefetch(
                "mirrors",
                queryset=Product.objects.select_related("business_entity").order_by("pk"),
            ),
        )

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if self.get_object().mirrors.exists():
            return Response(
                {"error": "Cannot delete product — it has mirrored products"},
                status=status.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="mirrors")
    def mirrors(self, request: Request, pk: str | None = None) -> Response:
        product = self.get_object()
        serializer = CreateMirrorSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        with _refusal_as_400():
            mirror = product_service.ProductService().create_mirror(
                source_id=str(product.id),
                business_entity_id=serializer.validated_data["business_entity"],
                company_id=str(product.company_id),
            )
        data = self.get_serializer(self.get_queryset().get(pk=mirror.pk)).data
        return Response(data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["patch"], url_path="mirror")
    def mirror(self, request: Request, pk: str | None = None) -> Response:
        product = self.get_object()
        serializer = UpdateMirrorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        service = product_service.ProductService()
        product_id = str(product.id)
        with _refusal_as_400():
            service.set_mirror_active(
                product_id, str(product.company_id), serializer.validated_data["is_active"]
            )
        transaction.on_commit(lambda: service._trigger_shopee_product_update(product_id))
        return Response(self.get_serializer(self.get_object()).data)

    def get_serializer_class(self) -> Type[Serializer]:
        if self.action == "create":
            return ProductCreateSerializer
        return ProductSerializer

    def perform_destroy(self, instance: Product) -> None:
        assert_no_stock_layers("product", product_variant__product=instance)
        super().perform_destroy(instance)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        from apps.catalog.services.product_service import ProductService

        current = self.get_object()
        old_dim1_key = current.dim1_key
        old_dim2_key = current.dim2_key
        _product_id = str(current.id)

        response = super().update(request, *args, **kwargs)

        transaction.on_commit(lambda: ProductService()._trigger_shopee_product_update(_product_id))
        transaction.on_commit(
            lambda: ProductService().cleanup_orphan_dimension_images(
                _product_id, old_dim1_key, old_dim2_key
            )
        )
        return response

    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    @action(detail=True, methods=["patch"], url_path="update_prices")
    def update_prices(self, request: Request, pk: str | None = None) -> Response:
        from apps.catalog.services.product_service import ProductService

        product = self.get_object()
        price_updates = request.data
        if not isinstance(price_updates, list):
            return Response({"error": "Expected JSON array"}, status=status.HTTP_400_BAD_REQUEST)

        updated_listing_ids: list[str] = []
        errors: list[str] = []

        for item in price_updates:
            item_serializer = UpdatePriceItemSerializer(data=item)
            if not item_serializer.is_valid():
                errors.append(f"Missing or invalid fields in: {item}")
                continue

            validated = item_serializer.validated_data
            variant_id = validated["variant_id"]
            marketplace_id = validated["marketplace_id"]

            update_fields: dict = {"selling_price": validated["selling_price"]}
            if "discounted_price" in validated and validated["discounted_price"] is not None:
                update_fields["discounted_price"] = validated["discounted_price"]

            qs = ProductVariantMarketplace.objects.filter(
                product_variant_id=variant_id,
                marketplace_id=marketplace_id,
                product_variant__product=product,
                product_variant__company=product.company,
            )
            updated = qs.update(**update_fields)
            if updated:
                listing = qs.first()
                if listing:
                    updated_listing_ids.append(str(listing.id))
            else:
                errors.append(
                    f"No listing found for variant_id={variant_id} marketplace_id={marketplace_id}"
                )

        if updated_listing_ids:
            _ids = updated_listing_ids
            _company_id = str(product.company_id)
            transaction.on_commit(
                lambda: ProductService()._trigger_shopee_price_update(_ids, _company_id)
            )

        return Response(
            {
                "updated": len(updated_listing_ids),
                "errors": errors,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["patch"], url_path=r"update_variant_price/(?P<variant_id>[^/.]+)")
    def update_variant_price(
        self, request: Request, pk: str | None = None, variant_id: str | None = None
    ) -> Response:
        product = self.get_object()
        try:
            variant = ProductVariant.objects.get(
                id=variant_id, product=product, company=product.company
            )
        except ProductVariant.DoesNotExist:
            return Response({"error": "Variant not found"}, status=status.HTTP_404_NOT_FOUND)

        price_serializer = UpdateVariantPriceSerializer(data=request.data)
        if not price_serializer.is_valid():
            return Response(
                {"error": "base_price is required and must be a non-negative number"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        base_price = price_serializer.validated_data["base_price"]

        from apps.catalog.services.product_service import ProductService

        result = ProductService().update_variant_base_price(str(variant.id), base_price)
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="save_variants")
    def save_variants(self, request: Request, pk: str | None = None) -> Response:
        product = self.get_object()
        from apps.catalog.serializers import SaveVariantsSerializer
        from apps.catalog.services.product_service import ProductService

        serializer = SaveVariantsSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        with _refusal_as_400():
            result = ProductService().save_variants(
                product_id=str(product.id),
                company_id=str(product.company_id),
                variant_options=serializer.validated_data["variant_options"],
                variants=list(serializer.validated_data["variants"]),
            )
        return Response(result, status=status.HTTP_200_OK)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        is_many = isinstance(request.data, list)
        serializer = self.get_serializer(data=request.data, many=is_many)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        services = product_service.ProductService()
        with _refusal_as_400():
            created = services.create_product_with_variants(validated_data)

        if is_many:
            return Response(created, status=status.HTTP_201_CREATED)
        else:
            return Response(created[0] if created else {}, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["post"],
        url_path="photos",
        parser_classes=[MultiPartParser, FormParser],
    )
    def upload_photo(self, request: Request, pk: str | None = None) -> Response:
        product = self.get_object()
        if product.photos.count() >= product_service.MAX_PRODUCT_PHOTOS:
            return Response({"error": "Maximum 9 photos allowed"}, status=400)
        image = request.FILES.get("image")
        if not image:
            return Response({"error": "No image provided"}, status=400)
        _prepare_uploaded_photo(image)
        order = product.photos.count()
        is_primary = order == 0
        photo = ProductPhoto.objects.create(
            product=product,
            company=product.company,
            image=image,
            order=order,
            is_primary=is_primary,
        )
        return Response(ProductPhotoSerializer(photo).data, status=201)

    @action(detail=True, methods=["delete"], url_path=r"photos/(?P<photo_id>[^/.]+)")
    def delete_photo(
        self, request: Request, pk: str | None = None, photo_id: str | None = None
    ) -> Response:
        product = self.get_object()
        photo = get_object_or_404(ProductPhoto, id=photo_id, product=product)
        product_service.ProductService().delete_photo(product, photo)
        return Response(status=204)

    @action(detail=True, methods=["patch"], url_path=r"photos/(?P<photo_id>[^/.]+)/reorder")
    def reorder_photos(
        self, request: Request, pk: str | None = None, photo_id: str | None = None
    ) -> Response:
        product = self.get_object()
        serializer = ReorderPhotosSerializer(data=request.data, context={"product": product})
        serializer.is_valid(raise_exception=True)
        product_service.ProductService().reorder_photos(serializer.validated_data["photo_ids"])
        photos = ProductPhoto.objects.filter(product=product).order_by("order")
        return Response(ProductPhotoSerializer(photos, many=True).data)

    @action(detail=False, methods=["post"], url_path="bulk_create")
    def bulk_create_products(self, request: Request) -> Response:
        if not isinstance(request.data, list):
            return Response({"error": "Expected JSON array"}, status=400)
        serializer = BulkProductCreateSerializer(
            data=request.data, many=True, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        services = product_service.ProductService()
        with _refusal_as_400():
            services.create_product_with_variants(
                serializer.validated_data, literal_variant_skus=True
            )
        return Response({"created": len(request.data), "errors": []}, status=201)

    @action(
        detail=True,
        methods=["post", "delete"],
        url_path=r"variants/(?P<variant_id>[^/.]+)/photo",
        parser_classes=[MultiPartParser, FormParser],
    )
    def manage_variant_photo(
        self, request: Request, pk: str | None = None, variant_id: str | None = None
    ) -> Response:
        product = self.get_object()
        variant = get_object_or_404(
            ProductVariant, id=variant_id, product=product, company=product.company
        )
        if request.method == "DELETE":
            if variant.photo:
                variant.photo.delete(save=False)
                variant.save(update_fields=["photo", "udate"])
            return Response(status=204)
        image = request.FILES.get("image")
        if not image:
            return Response({"error": "No image provided"}, status=400)
        _prepare_uploaded_photo(image)
        if variant.photo:
            variant.photo.delete(save=False)
        variant.photo = image
        variant.save(update_fields=["photo", "udate"])
        photo_url = catalog_photo_url(
            variant.photo, str(product.id), PhotoSource.VARIANT, str(variant.id)
        )
        return Response({"photo_url": photo_url}, status=200)

    @action(
        detail=True,
        methods=["post", "delete"],
        url_path="dimension-image",
        parser_classes=[MultiPartParser, FormParser, JSONParser],
    )
    def manage_dimension_image(self, request: Request, pk: str | None = None) -> Response:
        product = self.get_object()
        if request.method == "DELETE":
            dim_key = (request.data.get("dim_key") or "").strip()
            dim_value = (request.data.get("dim_value") or "").strip()

            if not dim_key:
                return Response(
                    {"error": "dim_key is required"}, status=status.HTTP_400_BAD_REQUEST
                )
            if not dim_value:
                return Response(
                    {"error": "dim_value is required"}, status=status.HTTP_400_BAD_REQUEST
                )

            from apps.catalog.services.product_service import ProductService

            try:
                ProductService().delete_dimension_image(product, dim_key, dim_value)
            except ValueError:
                return Response(
                    {"error": "Dimension image not found"}, status=status.HTTP_404_NOT_FOUND
                )
            return Response(status=status.HTTP_204_NO_CONTENT)

        # POST
        dim_key = request.data.get("dim_key", "").strip()
        dim_value = request.data.get("dim_value", "").strip()
        photo_file = request.FILES.get("photo")

        if not dim_key:
            return Response({"error": "dim_key is required"}, status=status.HTTP_400_BAD_REQUEST)
        if not dim_value:
            return Response({"error": "dim_value is required"}, status=status.HTTP_400_BAD_REQUEST)
        if not photo_file:
            return Response({"error": "photo is required"}, status=status.HTTP_400_BAD_REQUEST)

        from apps.catalog.services.product_service import ProductService

        try:
            dim_img = ProductService().upsert_dimension_image(
                product, dim_key, dim_value, photo_file
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "id": str(dim_img.id),
                "dim_key": dim_img.dim_key,
                "dim_value": dim_img.dim_value,
                "photo_url": catalog_photo_url(
                    dim_img.photo, str(product.id), PhotoSource.DIMENSION, str(dim_img.id)
                ),
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="photo-proxy")
    def photo_proxy(
        self, request: Request, pk: str | None = None
    ) -> Response | HttpResponse | FileResponse:
        product = self.get_object()
        params = request.query_params
        dim_key = params.get("dim_key", "").strip()
        dim_value = params.get("dim_value", "").strip()
        local = settings.MEDIA_STORAGE == "local"
        source = file_id = ""
        if local:
            source = params.get("source", "").strip()
            file_id = params.get("id", "").strip()
            source_needs_id = source in {
                PhotoSource.GALLERY,
                PhotoSource.VARIANT,
                PhotoSource.DIMENSION,
            }
            if (
                any(
                    key in params and (len(params.getlist(key)) != 1 or not params[key].strip())
                    for key in ("source", "id", "dim_key", "dim_value")
                )
                or (source and source != PhotoSource.PRODUCT and not source_needs_id)
                or source_needs_id != bool(file_id)
                or bool(dim_key) != bool(dim_value)
                or (source and dim_key)
            ):
                return Response(
                    {"error": "Invalid photo selector"}, status=status.HTTP_400_BAD_REQUEST
                )

        photo_file = product_service.select_product_photo(
            product, source=source, file_id=file_id, dim_key=dim_key, dim_value=dim_value
        )
        if not photo_file:
            return Response(status=status.HTTP_404_NOT_FOUND)

        content_type = mimetypes.guess_type(photo_file.name or "")[0] or "image/jpeg"
        if local:
            try:
                return local_file_response(
                    photo_file, as_attachment=False, content_type=content_type
                )
            except Http404:
                return Response(status=status.HTTP_404_NOT_FOUND)

        photo_file.open("rb")
        data: bytes = photo_file.read()
        photo_file.close()
        http_response = HttpResponse(data, content_type=content_type)
        http_response["Cache-Control"] = "private, max-age=3600"
        return http_response


class ProductVariantStockViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Returns variants with their stock per warehouse.
    Query params:
      - warehouse: warehouse ID (optional) — if provided, returns physical_qty for that warehouse
      - search: filter by variant name, sku_variant_code, or parent product name
    """

    permission_classes = [IsStaffOrReadOnly]
    serializer_class = ProductVariantStockSerializer

    def get_queryset(self) -> QuerySet:
        if not self.request.user.is_authenticated:
            return ProductVariant.objects.none()
        qs = (
            ProductVariant.objects.filter(is_active=True, company=self.request.user.profile.company)
            .select_related(
                "product",
                "product__category",
                "product__mirror_of__business_entity",
                "mirror_of",
            )
            .prefetch_related("product__product_suppliers", "product__photos")
        )
        search = self.request.query_params.get("search")
        if search:
            from django.db import models as db_models

            qs = qs.filter(
                db_models.Q(name__icontains=search)
                | db_models.Q(sku_variant_code__icontains=search)
                | db_models.Q(product__name__icontains=search)
            )
        supplier_id = self.request.query_params.get("supplier_id")
        if supplier_id:
            qs = qs.filter(product__product_suppliers__supplier__id=supplier_id).distinct()
        return qs.order_by("product__name", "name", "pk")


class MasterCategoryViewSet(viewsets.ViewSet):
    permission_classes = [AllowAny]

    def list(self, request: Request) -> Response:
        return Response(MASTER_CATEGORY)
