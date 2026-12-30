from rest_framework import serializers

from apps.inventory.models import Warehouse
from apps.marketplace.shopee.models import ShopeeShop, ShopeeSyncLog, ShopeeWebhookLog
from core.serializers import CompanyPrimaryKeyRelatedField


class ShopeeShopSerializer(serializers.ModelSerializer):
    is_token_expired = serializers.SerializerMethodField()
    default_warehouse = CompanyPrimaryKeyRelatedField(
        queryset=Warehouse.objects.all(),
        pk_field=serializers.CharField(),
        required=False,
        allow_null=True,
        error_messages={"does_not_exist": "Warehouse not found for your company"},
    )

    class Meta:
        model = ShopeeShop
        fields = [
            "id",
            "shop_id",
            "shop_name",
            "partner_id",
            "partner_key",
            "is_sandbox",
            "is_active",
            "marketplace",
            "default_warehouse",
            "token_expires_at",
            "is_token_expired",
            "last_order_sync_at",
            "last_product_sync_at",
            "last_stock_sync_at",
            "cdate",
            "udate",
        ]
        extra_kwargs = {
            "partner_key": {"write_only": True},
        }

    def get_is_token_expired(self, obj: ShopeeShop) -> bool:
        return obj.is_token_expired()


class ShopeeWebhookLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShopeeWebhookLog
        fields = [
            "id",
            "shop_id",
            "event_code",
            "payload",
            "processed",
            "error_message",
            "cdate",
        ]


class ShopeeSyncLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShopeeSyncLog
        fields = [
            "id",
            "shop",
            "sync_type",
            "status",
            "records_synced",
            "error_message",
            "started_at",
            "finished_at",
        ]
