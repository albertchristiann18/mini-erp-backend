from django.contrib import admin
from django.http import HttpRequest

from apps.marketplace.models import (
    Brand,
    Marketplace,
    MarketplaceConnection,
    ProductEntityConflict,
    SkippedSyncOrder,
)


@admin.register(Marketplace)
class MarketplaceAdmin(admin.ModelAdmin):
    list_display = ["name", "is_active"]


@admin.register(MarketplaceConnection)
class MarketplaceConnectionAdmin(admin.ModelAdmin):
    list_display = ["company", "platform", "display_name", "is_active"]
    list_filter = ["platform", "is_active"]


@admin.register(Brand)
class BrandAdmin(admin.ModelAdmin):
    list_display = ["name", "company", "is_active"]
    list_filter = ["is_active"]


@admin.register(ProductEntityConflict)
class ProductEntityConflictAdmin(admin.ModelAdmin):
    list_display = ["product", "company", "reason", "resolved_at"]
    list_filter = ["reason"]


@admin.register(SkippedSyncOrder)
class SkippedSyncOrderAdmin(admin.ModelAdmin):
    list_display = [
        "marketplace_order_id",
        "platform",
        "shop_id",
        "company",
        "reason",
        "cdate",
        "udate",
    ]
    list_filter = ["platform", "company"]
    search_fields = ["marketplace_order_id", "shop_id"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: SkippedSyncOrder | None = None
    ) -> bool:
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: SkippedSyncOrder | None = None
    ) -> bool:
        return False
