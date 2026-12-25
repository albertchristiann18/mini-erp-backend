from decimal import Decimal

from rest_framework import serializers

from apps.finance.serializers import OccurredAtSerializer
from apps.inventory.models import (
    MAX_ADJUSTMENT_NOTE_LENGTH,
    MAX_STOCK_QUANTITY,
    StockMovement,
    Warehouse,
)
from apps.purchasing.models import ProductSupplier, Supplier

ULID_PATTERN = r"\A[0-7][0-9A-HJKMNP-TV-Z]{25}\Z"


class PlainStockAdjustmentSerializer(OccurredAtSerializer):
    variant_id = serializers.RegexField(ULID_PATTERN)
    warehouse_id = serializers.RegexField(ULID_PATTERN)
    qty = serializers.IntegerField(min_value=0, max_value=MAX_STOCK_QUANTITY)
    type = serializers.ChoiceField(choices=("replace", "set", "add", "min"), required=False)


class WarehouseSerializer(serializers.ModelSerializer):
    company = serializers.UUIDField(source="company.id", read_only=True)

    class Meta:
        model = Warehouse
        fields = "__all__"


class StockMovementSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    company = serializers.UUIDField(source="company.id", read_only=True)
    product_variant = serializers.UUIDField(source="product_variant.id", read_only=True)
    product_variant_name = serializers.CharField(source="product_variant.name", read_only=True)
    warehouse = serializers.UUIDField(source="warehouse.id", read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    movement_type = serializers.SerializerMethodField()

    class Meta:
        model = StockMovement
        fields = [
            "id",
            "company",
            "product_variant",
            "product_variant_name",
            "warehouse",
            "warehouse_name",
            "movement_type",
            "quantity",
            "reference_number",
            "note",
            "reason",
            "inventory_value",
            "valuation_by_entity",
            "balance_before",
            "balance_after",
            "cdate",
        ]
        read_only_fields = fields

    def get_movement_type(self, obj: StockMovement) -> str:
        return StockMovement.MovementType(obj.movement_type).name


class CostedStockAdjustmentSerializer(OccurredAtSerializer):
    variant_id = serializers.RegexField(ULID_PATTERN)
    warehouse_id = serializers.RegexField(ULID_PATTERN)
    type = serializers.ChoiceField(choices=("add", "min", "set"))
    qty = serializers.IntegerField(min_value=0, max_value=MAX_STOCK_QUANTITY)
    unit_cost = serializers.DecimalField(
        max_digits=18, decimal_places=2, min_value=Decimal(0), required=False
    )
    reason = serializers.ChoiceField(choices=StockMovement.AdjustmentReason.choices, required=False)
    note = serializers.CharField(
        max_length=MAX_ADJUSTMENT_NOTE_LENGTH,
        required=False,
        allow_blank=True,
        trim_whitespace=False,
    )
    received_date = serializers.DateField(required=False)


class StockClosingQuerySerializer(serializers.Serializer):
    month = serializers.DateField(input_formats=["%Y-%m"])
    warehouse = serializers.ModelField(model_field=Warehouse._meta.pk, required=False)


class SupplierSerializer(serializers.ModelSerializer):
    company_id = serializers.CharField(source="company.id", read_only=True)

    class Meta:
        model = Supplier
        fields = [
            "id",
            "company_id",
            "name",
            "contact_name",
            "phone",
            "country",
            "notes",
            "supplier_link",
            "is_active",
            "cdate",
            "udate",
        ]
        read_only_fields = ["id", "cdate", "udate"]


class ProductSupplierSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    product_id = serializers.CharField(write_only=True)
    supplier_id = serializers.CharField(write_only=True)

    class Meta:
        model = ProductSupplier
        fields = [
            "id",
            "product_id",
            "supplier_id",
            "supplier_name",
            "supplier_link",
            "cdate",
            "udate",
        ]
        read_only_fields = ["id", "cdate", "udate"]

    def create(self, validated_data: dict) -> "ProductSupplier":
        company = self.context["request"].user.profile.company
        return ProductSupplier.objects.create(company=company, **validated_data)
