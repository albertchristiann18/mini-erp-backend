from decimal import Decimal

from django.db import models
from django.utils import timezone
from django_ulid.models import ULIDField

from apps.catalog.models import ProductVariant
from core.models import DefaultModel
from core.utils import generate_ulid

MAX_STOCK_QUANTITY = 2**31 - 1
MAX_ADJUSTMENT_NOTE_LENGTH = 2000


class Warehouse(DefaultModel):
    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="warehouse_id"
    )

    name = models.CharField(max_length=255)
    address = models.TextField(blank=True, null=True)
    is_marketplace_visible = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "master_warehouse"


class ProductVariantWarehouse(DefaultModel):
    """Stock of each variant in each warehouse"""

    id = ULIDField(
        primary_key=True,
        default=generate_ulid,
        editable=False,
        db_column="product_variant_warehouse_id",
    )
    product_variant = models.ForeignKey(
        ProductVariant, on_delete=models.CASCADE, related_name="warehouse_stocks"
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.CASCADE, related_name="variant_stocks"
    )

    incoming_qty = models.IntegerField(default=0)
    outgoing_qty = models.IntegerField(default=0)
    physical_qty = models.IntegerField(default=0)
    checkout_qty = models.IntegerField(default=0)

    @property
    def available_qty(self) -> int:
        """Stock available for sale"""
        return self.physical_qty - self.checkout_qty

    class Meta:
        unique_together = ["product_variant", "warehouse"]
        indexes = [
            models.Index(fields=["product_variant", "warehouse"]),
        ]


class ProductCogs(DefaultModel):
    """FIFO inventory layers per variant per warehouse."""

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="product_cogs_id"
    )
    product_variant = models.ForeignKey(ProductVariant, on_delete=models.CASCADE)
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE)
    purchase_order_detail = models.ForeignKey(
        "purchasing.PurchaseOrderDetail", on_delete=models.SET_NULL, null=True, blank=True
    )
    buying_entity = models.ForeignKey(
        "marketplace.BusinessEntity", on_delete=models.PROTECT, null=True, blank=True
    )
    reference_number = models.CharField(
        max_length=100,
        default="",
        blank=True,
        db_index=True,
        help_text="Source document reference (e.g., PO purchase_order_number)",
    )

    transaction_date = models.DateField(help_text="Date the stock was received")
    price_rmb = models.DecimalField(
        max_digits=15, decimal_places=4, help_text="Unit price in RMB (unit_price_foreign)"
    )
    # 3 decimal places here vs. 2 on cogs_amount/allocated_*_fee below is deliberate,
    # not an oversight: this field is a multiplicand (it's multiplied into price_rmb to
    # derive unit_price_idr), so truncating/rounding it too coarsely amplifies error
    # across every unit it prices. The money fields below are payable IDR amounts —
    # rupiah has no circulating subunit, so 2dp is already exact for them. Do not
    # unify the two precisions.
    exchange_rate = models.DecimalField(
        max_digits=10,
        decimal_places=3,
        help_text="Exchange rate from PO at time of delivery (matches PurchaseOrder.exchange_rate precision)",
    )
    cogs_amount = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        help_text="Unit price in IDR = price_rmb * exchange_rate",
    )
    original_cost = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    remaining_cost = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    allocated_shipping_fee = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        default=0,
        help_text="Shipping fee allocated per unit (IDR)",
    )
    allocated_delivery_fee = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        default=0,
        help_text="Delivery fee allocated per unit (IDR)",
    )
    allocated_commission_fee = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        default=0,
        help_text="Commission fee allocated per item total (IDR)",
    )

    original_qty = models.IntegerField(
        default=0,
        help_text="Total quantity that came in from PO (accumulates with each delivery)",
    )
    remaining_qty = models.IntegerField(
        default=0,
        help_text="Current available quantity. Only decreases on actual sales/outbound.",
    )
    is_manually_costed = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    @property
    def inventory_cost(self) -> Decimal:
        if self.remaining_cost is not None:
            return self.remaining_cost
        return self.cogs_amount * self.remaining_qty

    @property
    def received_cost(self) -> Decimal:
        if self.original_cost is not None:
            return self.original_cost
        return self.cogs_amount * self.original_qty

    @staticmethod
    def cost_of_first_units(total: Decimal, units: int, quantity: int) -> Decimal:
        # Assign residual cents to the last units so a full allocation always recovers total.
        unit_cents, residual = divmod(int(total.scaleb(2)), units)
        return Decimal(unit_cents * quantity + max(0, residual - (units - quantity))).scaleb(-2)

    def take_cost(self, quantity: int) -> Decimal:
        cost = self.cogs_amount * quantity
        if self.remaining_cost is not None:
            cost = self.cost_of_first_units(self.remaining_cost, self.remaining_qty, quantity)
            self.remaining_cost -= cost
        self.remaining_qty -= quantity
        return cost

    class Meta:
        ordering = ["-transaction_date"]
        indexes = [
            models.Index(fields=["product_variant", "warehouse", "reference_number"]),
        ]


class StockMovement(DefaultModel):
    class AdjustmentReason(models.TextChoices):
        ADJUSTMENT = "adjustment", "Adjustment"
        ENDORSE = "endorse", "Endorse"

    class MovementType(models.TextChoices):
        PURCHASE = "PUR", "Purchase Order"
        INBOUND = "IN", "Inbound (Purchase/Restock)"
        OUTBOUND = "OUT", "Outbound (Sales)"
        ADJUSTMENT = "ADJ", "Stock Adjustment (Manual)"
        TRANSFER = "TRF", "Warehouse Transfer"
        RETURN = "RET", "Customer Return"
        MARKETPLACE_SYNC = "MPS", "Marketplace Stock Reconciliation"

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="stock_movement_id"
    )
    product_variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT)
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT)
    movement_type = models.CharField(max_length=3, choices=MovementType.choices)
    field_change = models.CharField(max_length=100, default="")
    quantity = models.IntegerField()
    reference_number = models.CharField(max_length=100, blank=True, null=True)
    note = models.TextField(blank=True, null=True)
    reason = models.CharField(max_length=10, choices=AdjustmentReason.choices, blank=True)
    inventory_value = models.DecimalField(max_digits=28, decimal_places=2, null=True)
    valuation_by_entity = models.JSONField(default=list, blank=True)
    balance_before = models.IntegerField()
    balance_after = models.IntegerField()
    # When the movement happened; cdate is when it was entered.
    occurred_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-cdate"]


class StockValueEntry(DefaultModel):
    """One change of a FIFO layer. Append-only: never edited or deleted; a correction adds a row."""

    class Cause(models.TextChoices):
        STARTING_BALANCE = "starting_balance", "Starting balance"
        OPENING_STOCK = "opening_stock", "Opening stock"
        RECEIPT = "receipt", "Receipt"
        RECEIPT_CORRECTION = "receipt_correction", "Receipt correction"
        ADJUSTMENT = "adjustment", "Adjustment"
        SALE = "sale", "Sale"
        CANCEL = "cancel", "Cancel"
        RETURN = "return", "Return"
        GOODS_SETTLEMENT = "goods_settlement", "Goods settlement"
        FREIGHT_SETTLEMENT = "freight_settlement", "Freight settlement"
        IMPORT_REVERSAL = "import_reversal", "Import reversal"

    id = ULIDField(
        primary_key=True,
        default=generate_ulid,
        editable=False,
        db_column="stock_value_entry_id",
    )
    # Not a foreign key: rows must survive when an import deletes and recreates layers.
    layer_id = models.CharField(max_length=26)
    owner = models.ForeignKey(
        "marketplace.BusinessEntity",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    purchase_order_detail = models.ForeignKey(
        "purchasing.PurchaseOrderDetail",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Sale, cancel, return: sales order item id. Adjustment: stock movement id.
    source_id = models.CharField(max_length=26, blank=True, default="")
    quantity = models.IntegerField()
    remaining_cost = models.DecimalField(max_digits=18, decimal_places=2)
    received_cost = models.DecimalField(max_digits=18, decimal_places=2)
    occurred_at = models.DateTimeField()
    owner_period = models.CharField(max_length=7)
    cause = models.CharField(max_length=20, choices=Cause.choices)

    class Meta:
        indexes = [
            models.Index(fields=["company", "owner", "owner_period"]),
            models.Index(fields=["layer_id"]),
        ]
