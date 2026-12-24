from typing import Any

from django.shortcuts import get_object_or_404
from rest_framework import serializers

from apps.finance.selectors import get_company_cash_account
from apps.inventory.models import Warehouse
from apps.marketplace.models import (
    Brand,
    BusinessEntity,
    CompanyMarketplace,
    Marketplace,
    MarketplaceConnection,
    ProductBusinessEntity,
)


class MarketplaceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Marketplace
        fields = "__all__"


class MarketplaceConnectionSerializer(serializers.ModelSerializer):
    company = serializers.CharField(source="company_id", read_only=True)
    business_entity_id = serializers.PrimaryKeyRelatedField(
        source="business_entity",
        queryset=BusinessEntity.objects.all(),
        pk_field=serializers.CharField(),
    )

    cash_account_id = serializers.CharField(required=False, allow_null=True)
    default_warehouse_id = serializers.CharField(required=False, allow_null=True)

    def validate_default_warehouse_id(self, value: str | None) -> str | None:
        if value is not None:
            warehouse = get_object_or_404(
                Warehouse, company=self.context["request"].user.profile.company, pk=value
            )
            if not warehouse.is_active:
                raise serializers.ValidationError("Warehouse must be active")
        return value

    def validate_business_entity_id(self, value: BusinessEntity) -> BusinessEntity:
        profile = getattr(self.context["request"].user, "profile", None)
        if profile is None or value.company.id != profile.company_id:
            raise serializers.ValidationError("Business entity not found for your company")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """The channel's cash account (given or already attached) must sit on its entity."""
        instance = self.instance
        account_id = attrs.get("cash_account_id", instance.cash_account_id if instance else None)
        if account_id is None:
            return attrs
        entity_id = attrs["business_entity"].id if "business_entity" in attrs else None
        if entity_id is None and instance is not None:
            entity_id = instance.business_entity_id
        company = self.context["request"].user.profile.company
        account = get_company_cash_account(company, account_id)
        if account.business_entity.id != entity_id:
            raise serializers.ValidationError(
                {"cash_account_id": "Cash account must belong to the channel's business entity"}
            )
        return attrs

    class Meta:
        model = MarketplaceConnection
        fields = [
            "id",
            "company",
            "platform",
            "display_name",
            "is_active",
            "business_entity_id",
            "cash_account_id",
            "default_warehouse_id",
            "shopee_seller_username",
            "shopee_shop_id",
            "tiktok_shop_id",
            "cdate",
            "udate",
        ]


class CompanyMarketplaceSerializer(serializers.ModelSerializer):
    company_id = serializers.CharField(source="company.id", read_only=True)

    class Meta:
        model = CompanyMarketplace
        fields = ["id", "company_id", "name", "is_active", "cdate", "udate"]
        read_only_fields = ["id", "company_id", "cdate", "udate"]


class CompanyMarketplaceWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    is_active = serializers.BooleanField(default=True)


class BrandSerializer(serializers.ModelSerializer):
    company_id = serializers.CharField(source="company.id", read_only=True)
    # allow_null: without it DRF drops the key when there is no marketplace
    marketplace_id = serializers.CharField(source="marketplace.id", read_only=True, allow_null=True)
    marketplace_name = serializers.CharField(
        source="marketplace.name", read_only=True, allow_null=True
    )

    class Meta:
        model = Brand
        fields = [
            "id",
            "company_id",
            "name",
            "marketplace_id",
            "marketplace_name",
            "is_active",
            "cdate",
            "udate",
        ]
        read_only_fields = ["id", "company_id", "cdate", "udate"]


class BrandWriteSerializer(serializers.ModelSerializer):
    marketplace_id = serializers.CharField(write_only=True, required=False)

    class Meta:
        model = Brand
        fields = ["name", "marketplace_id", "is_active"]


class ProductBusinessEntitySerializer(serializers.ModelSerializer):
    product_id = serializers.CharField(source="product.id", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_sku = serializers.CharField(source="product.sku_code", read_only=True)
    business_entity_id = serializers.CharField(source="business_entity.id", read_only=True)
    business_entity_name = serializers.CharField(source="business_entity.name", read_only=True)
    marketplace_id = serializers.CharField(
        source="business_entity.marketplace.id", read_only=True, allow_null=True
    )
    marketplace_name = serializers.CharField(
        source="business_entity.marketplace.name", read_only=True, allow_null=True
    )

    class Meta:
        model = ProductBusinessEntity
        fields = [
            "id",
            "product_id",
            "product_name",
            "product_sku",
            "business_entity_id",
            "business_entity_name",
            "marketplace_id",
            "marketplace_name",
            "cdate",
        ]
        read_only_fields = fields
