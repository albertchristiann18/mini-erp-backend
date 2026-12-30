from typing import Any

from django.shortcuts import get_object_or_404
from rest_framework import serializers

from apps.finance.selectors import get_company_cash_account
from apps.inventory.models import Warehouse
from apps.marketplace.models import (
    Brand,
    BusinessEntity,
    Marketplace,
    MarketplaceConnection,
)
from apps.marketplace.selectors import ENTITY_SWITCHED_OFF_MESSAGE, is_switched_off_choice
from core.serializers import CompanyPrimaryKeyRelatedField


class MarketplaceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Marketplace
        fields = "__all__"


class MarketplaceConnectionSerializer(serializers.ModelSerializer):
    company = serializers.CharField(source="company_id", read_only=True)
    business_entity_id = CompanyPrimaryKeyRelatedField(
        source="business_entity",
        queryset=BusinessEntity.objects.all(),
        pk_field=serializers.CharField(),
        error_messages={"does_not_exist": "Business entity not found for your company"},
    )

    cash_account_id = serializers.CharField(required=False, allow_null=True)
    default_warehouse_id = serializers.CharField(required=False, allow_null=True)

    def validate_business_entity_id(self, value: BusinessEntity) -> BusinessEntity:
        if is_switched_off_choice(value, getattr(self.instance, "business_entity_id", None)):
            raise serializers.ValidationError(ENTITY_SWITCHED_OFF_MESSAGE)
        return value

    def validate_platform(self, value: str) -> str:
        # Order type is read live from the channel, so a change would reclassify past orders.
        if self.instance is not None and value != self.instance.platform:
            raise serializers.ValidationError("Platform cannot be changed after creation")
        return value

    def validate_default_warehouse_id(self, value: str | None) -> str | None:
        if value is not None:
            warehouse = get_object_or_404(
                Warehouse, company=self.context["request"].user.profile.company, pk=value
            )
            if not warehouse.is_active:
                raise serializers.ValidationError("Warehouse must be active")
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


class BrandSerializer(serializers.ModelSerializer):
    company_id = serializers.CharField(source="company.id", read_only=True)

    class Meta:
        model = Brand
        fields = [
            "id",
            "company_id",
            "name",
            "is_active",
            "cdate",
            "udate",
        ]
        read_only_fields = ["id", "company_id", "cdate", "udate"]


class BrandWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Brand
        fields = ["name", "is_active"]


class BusinessEntitySerializer(serializers.ModelSerializer):
    brand_id = serializers.CharField(read_only=True)
    brand_name = serializers.CharField(source="brand.name", read_only=True)

    class Meta:
        model = BusinessEntity
        fields = ["id", "name", "brand_id", "brand_name", "is_active", "cdate", "udate"]


class BusinessEntityCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    brand_id = serializers.CharField()


class BusinessEntityUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False)
    brand_id = serializers.CharField(required=False)
    is_active = serializers.BooleanField(required=False)
