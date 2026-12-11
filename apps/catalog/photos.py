from urllib.parse import urlencode

from django.conf import settings
from django.db.models.fields.files import FieldFile
from django.urls import reverse

from apps.catalog.models import ProductVariant
from apps.catalog.services.product_service import PhotoSource, select_variant_cover


def catalog_photo_url(
    photo: FieldFile, product_id: str, source: PhotoSource, file_id: str | None = None
) -> str | None:
    if not photo:
        return None
    if settings.MEDIA_STORAGE != "local":
        return photo.url

    query = {"source": source.value}
    if file_id is not None:
        query["id"] = file_id
    path = reverse("product-photo-proxy", kwargs={"pk": product_id})
    return f"{path}?{urlencode(query)}"


def variant_catalog_photo_url(variant: ProductVariant) -> str | None:
    photo, source, file_id = select_variant_cover(variant)
    return catalog_photo_url(photo, str(getattr(variant, "product_id")), source, file_id)
