import logging
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Sum,
    When,
)
from django.db.models.functions import Abs, Coalesce
from django.utils import timezone
from django_ulid.models import ULIDField

logger = logging.getLogger(__name__)

from apps.catalog.models import ProductVariant
from apps.catalog.selectors import refuse_mirror_variants
from apps.finance.models import PeriodClose
from apps.finance.services.period_service import (
    COMPANY_TZ,
    PeriodClosed,
    action_time,
    assert_periods_open,
    closed_period_q,
    day_start,
    lock_company_entities,
    period_for,
)
from apps.inventory.models import (
    MAX_ADJUSTMENT_NOTE_LENGTH,
    MAX_STOCK_QUANTITY,
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
    StockValueEntry,
    Warehouse,
)
from apps.inventory.services.stock_value_service import (
    LayerValue,
    StockChange,
    layer_value,
    stock_change,
    write_stock_values,
)
from apps.marketplace.models import BusinessEntity
from apps.purchasing.models import (
    PurchaseOrder,
    PurchaseOrderDetail,
    PurchaseOrderFreightAdjustment,
)
from core.models import Company

PO_FEE_FIELDS = ("allocated_shipping_fee", "allocated_delivery_fee", "allocated_commission_fee")
MAX_PO_LAYER_VALUE = Decimal("9999999999999999.99")


def allocate_largest_remainder(total: int, weights: list[Decimal]) -> list[int]:
    if not weights:
        return []

    weight_sum = sum(weights)
    if weight_sum <= 0:
        return [0] * len(weights)

    exact_shares = [Decimal(total) * weight / weight_sum for weight in weights]
    base_shares = [int(share.to_integral_value(rounding=ROUND_FLOOR)) for share in exact_shares]
    remainders = [share - base for share, base in zip(exact_shares, base_shares)]

    residue = total - sum(base_shares)
    distribution_order = sorted(range(len(weights)), key=lambda i: (-remainders[i], i))

    shares = list(base_shares)
    for i in distribution_order[:residue]:
        shares[i] += 1

    return shares


class InventoryService:
    def stock_closing_report(
        self, company_id: str, month: date, warehouse_id: str | None = None
    ) -> list[dict[str, str | int]]:
        """Summarize physical stock for variants with movements in the selected month."""
        first_day = month.replace(day=1)
        last_day = month.replace(day=monthrange(month.year, month.month)[1])
        stock_scope = Q(company_id=company_id, warehouse__company_id=company_id)
        if warehouse_id is not None:
            stock_scope &= Q(warehouse_id=warehouse_id)

        movements = StockMovement.objects.filter(
            stock_scope,
            product_variant__company_id=company_id,
            product_variant__product__company_id=company_id,
        )
        movement_type = StockMovement.MovementType
        inbound = Q(movement_type=movement_type.INBOUND)
        outbound = Q(movement_type=movement_type.OUTBOUND)
        physical = Q(field_change__in=("", "physical_qty")) & ~Q(
            movement_type=movement_type.PURCHASE
        )

        def stock_at_cutoff(existing_stock: Q, later_movements: Q) -> Coalesce:
            # Sales may record positive outbound quantities and variant-wide balances.
            physical_delta = Case(When(outbound, then=-Abs("quantity")), default=F("quantity"))
            delta_since_cutoff = (
                movements.filter(
                    physical,
                    later_movements,
                    product_variant_id=OuterRef("product_variant_id"),
                    warehouse_id=OuterRef("warehouse_id"),
                )
                .order_by()
                .values("product_variant_id", "warehouse_id")
                .annotate(total=Sum(physical_delta))
                .values("total")
            )
            # Rewind each warehouse from its own physical stock, including warehouses with no
            # movements in the report month. A stock row counts at a cutoff if it existed then,
            # or a physical movement dated before its creation proves the stock did.
            backdated = Exists(
                movements.filter(
                    physical,
                    product_variant_id=OuterRef("product_variant_id"),
                    warehouse_id=OuterRef("warehouse_id"),
                    occurred_at__date__lt=OuterRef("cdate__date"),
                    occurred_at__date__lte=last_day,
                )
            )
            cutoff_total = (
                ProductVariantWarehouse.objects.filter(
                    stock_scope,
                    existing_stock | Q(backdated),
                    product_variant_id=OuterRef("product_variant_id"),
                )
                .order_by()
                .values("product_variant_id")
                .annotate(total=Sum(F("physical_qty") - Coalesce(Subquery(delta_since_cutoff), 0)))
                .values("total")
            )
            return Coalesce(Subquery(cutoff_total), 0)

        rows = (
            movements.filter(occurred_at__date__range=(first_day, last_day))
            .values(
                variant_id=F("product_variant_id"),
                sku_variant_code=F("product_variant__sku_variant_code"),
                variant_name=F("product_variant__name"),
            )
            .annotate(
                beginning_qty=stock_at_cutoff(
                    Q(cdate__date__lt=first_day), Q(occurred_at__date__gte=first_day)
                ),
                in_qty=Sum("quantity", filter=physical & inbound, default=0),
                out_qty=Sum(Abs("quantity"), filter=physical & outbound, default=0),
                adj_qty=Sum("quantity", filter=physical & ~(inbound | outbound), default=0),
                after_qty=stock_at_cutoff(
                    Q(cdate__date__lte=last_day), Q(occurred_at__date__gt=last_day)
                ),
            )
            .order_by("variant_name", "variant_id")
        )
        # `__date` lookups compile in the active timezone, so evaluate under the company's.
        with timezone.override(COMPANY_TZ):
            return [{**row, "variant_id": str(row["variant_id"])} for row in rows]

    @transaction.atomic
    def record_single_stock_movement(
        self,
        variant_id: int,
        warehouse_id: int,
        qty: int,  # need to be absolute value (not negative)
        movement_type: str,
        reference_number: str | None = None,
        note: str | None = None,
    ) -> None:
        """
        Args:
            variant_id (int): product_variant_id
            warehouse (Warehouse): the warehouse where this movement happens
            qty (int): quantity
            reference_number (str, optional): reference number can refer to po_number, or invoice_number etc.
            note (str, optional): notes / remarks for each movement

        Notes:
            - for movement_type = ADJUSTMENT, qty can be inpputed positive or negative
            - for movement_type = TRANSFER, handled outside this method
        """
        if movement_type == StockMovement.MovementType.TRANSFER:
            return  # skip transfer type

        variant = (
            ProductVariant.objects.select_for_update()
            .only("id", "total_available_qty", "company_id")
            .get(id=variant_id)
        )
        pvw = (
            ProductVariantWarehouse.objects.select_for_update()
            .filter(product_variant=variant, warehouse_id=warehouse_id)
            .only(
                "id",
                "incoming_qty",
                "physical_qty",
                "product_variant_id",
                "warehouse_id",
                "company_id",
            )
            .last()
        )
        if not pvw:
            pvw = ProductVariantWarehouse.objects.create(
                product_variant=variant,
                warehouse_id=warehouse_id,
            )

        company_id = variant.company_id  # type: ignore[attr-defined]

        if movement_type == StockMovement.MovementType.PURCHASE:
            pvw.incoming_qty += qty
            pvw.save(update_fields=["incoming_qty"])
        elif movement_type in (
            StockMovement.MovementType.OUTBOUND,
            StockMovement.MovementType.INBOUND,
            StockMovement.MovementType.ADJUSTMENT,
        ):
            if movement_type == StockMovement.MovementType.OUTBOUND:
                if pvw.available_qty < qty:
                    raise ValidationError(
                        f"Insufficient stock for variant {variant_id}. "
                        f"Available: {pvw.available_qty}, requested: {qty}"
                    )
                stock_qty = -qty
                bal_before = pvw.physical_qty
                pvw.physical_qty -= qty
            else:
                stock_qty = qty
                bal_before = pvw.physical_qty
                pvw.physical_qty += qty
            pvw.save(update_fields=["physical_qty"])
            StockMovement.objects.create(
                company_id=company_id,
                product_variant=variant,
                warehouse_id=warehouse_id,
                movement_type=movement_type,
                quantity=stock_qty,
                reference_number=reference_number or "",
                note=note or "",
                balance_before=bal_before,
                balance_after=pvw.physical_qty,
                field_change="physical_qty",
            )
        self._trigger_shopee_sync(str(variant.id), str(company_id))

    def get_avg_sales_per_day(
        self,
        variant_ids: list[str],
        days: int,
        company_id: str,
    ) -> list[dict]:
        from datetime import timedelta

        from django.db.models import Sum
        from django.utils import timezone

        from apps.catalog.models import ProductVariant
        from apps.sales.models import SalesOrder, SalesOrderItem

        date_from = timezone.localdate(timezone=COMPANY_TZ) - timedelta(days=days)
        start = datetime.combine(date_from, time.min, tzinfo=COMPANY_TZ)

        valid_statuses = [
            SalesOrder.OrderStatus.CONFIRMED,
            SalesOrder.OrderStatus.SHIPPING,
            SalesOrder.OrderStatus.DELIVERED,
            SalesOrder.OrderStatus.COMPLETED,
        ]

        items = (
            SalesOrderItem.objects.filter(
                product_variant_id__in=variant_ids,
                sales_order__company_id=company_id,
                sales_order__status__in=valid_statuses,
                sales_order__order_date__gte=start,
            )
            .values("product_variant_id")
            .annotate(total_qty=Sum("quantity"))
        )
        qty_map: dict[str, int] = {
            str(item["product_variant_id"]): item["total_qty"] for item in items
        }

        variants = ProductVariant.objects.filter(id__in=variant_ids, company_id=company_id).values(
            "id", "sku_variant_code", "name"
        )

        result = []
        for variant in variants:
            vid = str(variant["id"])
            total_qty = qty_map.get(vid, 0)
            avg = round(total_qty / days, 3) if days > 0 else 0.0
            result.append(
                {
                    "variant_id": vid,
                    "sku_variant_code": variant["sku_variant_code"],
                    "variant_name": variant["name"],
                    "avg_sales_per_day": avg,
                    "total_qty_sold": total_qty,
                    "days": days,
                }
            )

        id_order = {vid: i for i, vid in enumerate(variant_ids)}
        result.sort(key=lambda r: id_order.get(str(r["variant_id"]), 9999))
        return result

    def _trigger_shopee_sync(self, variant_id: str, company_id: str) -> None:
        from apps.marketplace.models import MarketplaceConnection
        from apps.marketplace.shopee.stock_sync import ShopeeStockSyncService

        connections = MarketplaceConnection.objects.filter(
            platform="SHOPEE",
            is_active=True,
            company_id=company_id,
        ).select_related("shopee_shop")

        if not connections.exists():
            return

        service = ShopeeStockSyncService()
        for connection in connections:
            if connection.shopee_shop:
                try:
                    service.sync_single_variant(variant_id, connection.shopee_shop)
                except Exception:
                    logger.warning(
                        "Shopee sync trigger failed for variant %s on shop %s",
                        variant_id,
                        connection.shopee_shop.shop_id,
                        exc_info=True,
                    )

    @transaction.atomic
    def record_multiple_stock_movements(
        self,
        warehouse_id: str,
        company_id: str,
        data: list[dict],
        map_product_variant: dict,
        reference_number: str | None = None,
        movement_type: str | None = None,
        occurred_at: datetime | None = None,
    ) -> list[StockMovement]:
        """Create stock movement records.

        Args:
            warehouse_id: The warehouse ID
            data: List of dicts with product_variant_id, qty, note, field_change, qty_before
                and optionally occurred_at, which overrides the call's value
            map_product_variant: Dict mapping id -> ProductVariant.
            reference_number: Optional reference (e.g., PO number)
            movement_type: Type of movement (PURCHASE, INBOUND, etc.).
            occurred_at: When the movement happened; defaults to now.
        """
        occurred_at = occurred_at or timezone.now()
        stock_movements: list[StockMovement] = []
        for item in data:
            product_variant_id = item.get("product_variant_id")
            pv = map_product_variant.get(product_variant_id)
            if not pv:
                pv = map_product_variant.get(str(product_variant_id))
            if not pv:
                pv_id = ULIDField().to_python(product_variant_id)
                pv = map_product_variant.get(pv_id)
            if not pv:
                pv = map_product_variant.get(str(pv_id))
            if not pv:
                raise ValidationError(f"ProductVariant with id {product_variant_id} not found")

            qty = item.get("qty", 0)
            field_change = item.get("field_change") or ""
            balance_before = item.get("qty_before", 0)
            balance_after = balance_before + qty

            stock_movements.append(
                StockMovement(
                    company_id=company_id,
                    product_variant_id=product_variant_id,
                    warehouse_id=warehouse_id,
                    quantity=qty,
                    field_change=field_change,
                    movement_type=movement_type or "",
                    balance_before=balance_before,
                    balance_after=balance_after,
                    reference_number=reference_number or "",
                    note=item.get("note"),
                    reason=item.get("reason", ""),
                    inventory_value=item.get("inventory_value"),
                    valuation_by_entity=item.get("valuation_by_entity", []),
                    occurred_at=item.get("occurred_at") or occurred_at,
                )
            )

        return StockMovement.objects.bulk_create(stock_movements, batch_size=100)

    @staticmethod
    def _received_day(item: dict[str, Any], po: PurchaseOrder) -> date:
        return (
            item.get("received_date") or po.delivery_date or timezone.localdate(timezone=COMPANY_TZ)
        )

    @staticmethod
    def po_layers_q(po: PurchaseOrder) -> Q:
        """The order's cost layers, including older ones linked only by its number."""
        return Q(company=po.company) & (
            Q(purchase_order_detail__in=po.order_details.all())
            | Q(
                purchase_order_detail__isnull=True,
                reference_number=po.purchase_order_number,
                warehouse=po.warehouse,
                product_variant_id__in=po.order_details.values("product_variant_id"),
            )
        )

    @transaction.atomic
    def update_stock_on_po(
        self,
        po: PurchaseOrder,
        new_status: str,
        data: list[dict],
        occurred_at: datetime | None = None,
    ) -> None:
        """Update stock/inventory when PO status changes.

        For PURCHASE (ORDERED):
        - ProductVariantWarehouse.incoming_qty += ordered_qty
        - ProductVariant.total_incoming_qty += ordered_qty
        - a later line change on an ordered PO passes the signed difference as ordered_qty

        For INBOUND (DELIVERED), apply the difference between the submitted and processed
        receipt quantities. Incoming changes are capped to this PO's outstanding units.

        Args:
            po: PurchaseOrder instance (must have warehouse.id attribute)
            new_status: Target status (ORDERED or DELIVERED)
            data: List of dicts with product_variant_id, ordered_qty, received_qty, updated_qty
            occurred_at: Date of every movement except added receipts, which use their
                received_date; defaults to now.
        """
        if not data:
            return
        now = timezone.now()

        if getattr(po.warehouse, "company_id") != po.company.pk:
            raise ValidationError("Warehouse does not belong to this company.")
        product_variant_ids = [item.get("product_variant_id") for item in data]
        product_variants = list(
            ProductVariant.objects.select_for_update()
            .only("id", "total_incoming_qty", "total_available_qty", "company_id", "udate")
            .filter(id__in=product_variant_ids, company=po.company)
        )
        product_variant_warehouses = list(
            ProductVariantWarehouse.objects.select_for_update()
            .only(
                "id",
                "incoming_qty",
                "physical_qty",
                "product_variant_id",
                "warehouse_id",
                "company_id",
                "udate",
            )
            .filter(
                product_variant__in=product_variants, warehouse=po.warehouse, company=po.company
            )
        )

        map_product_variant = {str(pv.id): pv for pv in product_variants}
        map_product_warehouse = {
            str(pvw.product_variant.id): pvw for pvw in product_variant_warehouses
        }

        new_pvws: list[ProductVariantWarehouse] = []
        update_pvws: list[ProductVariantWarehouse] = []
        update_pv: list[ProductVariant] = []
        update_fields_pvw = set()
        update_fields_pv = set()
        movements: list[dict] = []

        for item in data:
            product_variant_id = item.get("product_variant_id")
            ordered_qty = item.get("ordered_qty", 0)
            received_qty = item.get("received_qty", 0)
            already_processed = item.get("updated_qty", 0) or 0
            qty_diff = received_qty - already_processed
            if new_status == PurchaseOrder.POStatus.DELIVERED and not qty_diff:
                continue

            pv = map_product_variant.get(str(product_variant_id))
            if not pv:
                raise ValidationError("A product variant does not belong to this company.")

            pvw = map_product_warehouse.get(str(product_variant_id))
            created_pvw = False
            if not pvw:
                pvw = ProductVariantWarehouse(
                    company=po.company,
                    product_variant=pv,
                    warehouse_id=po.warehouse.id,
                    incoming_qty=0,
                    physical_qty=0,
                )
                new_pvws.append(pvw)
                map_product_warehouse[str(product_variant_id)] = pvw
                created_pvw = True
            else:
                update_pvws.append(pvw)

            if new_status == PurchaseOrder.POStatus.ORDERED:
                # Negative when an ordered PO is reduced; incoming never drops below 0.
                change = max(ordered_qty, -pvw.incoming_qty)
                pvw.incoming_qty += change
                update_fields_pvw.add("incoming_qty")

                pv.total_incoming_qty = max(0, pv.total_incoming_qty + change)
                update_fields_pv.add("total_incoming_qty")

                movements.append(
                    {
                        "product_variant_id": product_variant_id,
                        "qty": change,
                        "field_change": "incoming_qty",
                        "qty_before": pvw.incoming_qty - change,
                        "note": item.get("note"),
                    }
                )

            elif new_status == PurchaseOrder.POStatus.DELIVERED:
                if pvw.physical_qty + qty_diff < 0:
                    raise ValidationError(
                        f"Cannot decrease received_qty for {pv}: physical stock is insufficient."
                    )
                physical_before = pvw.physical_qty
                incoming_before = pvw.incoming_qty
                outstanding_change = max(0, ordered_qty - received_qty) - max(
                    0, ordered_qty - already_processed
                )
                pvw.incoming_qty = max(0, incoming_before + outstanding_change)
                pvw.physical_qty += qty_diff
                incoming_change = pvw.incoming_qty - incoming_before
                if not created_pvw:
                    update_fields_pvw.update(["incoming_qty", "physical_qty"])
                pv.total_incoming_qty = (
                    max(0, pv.total_incoming_qty + incoming_change)
                    if pv.total_incoming_qty
                    else pvw.incoming_qty
                )
                pv.total_available_qty += qty_diff
                update_fields_pv.update(["total_incoming_qty", "total_available_qty"])
                if incoming_change:
                    movements.append(
                        {
                            "product_variant_id": product_variant_id,
                            "qty": incoming_change,
                            "field_change": "incoming_qty",
                            "qty_before": incoming_before,
                            "note": item.get("note"),
                        }
                    )
                received_at = None
                if qty_diff > 0:
                    received_at = day_start(
                        self._received_day(item, po),
                        now,
                    )
                movements.append(
                    {
                        "product_variant_id": product_variant_id,
                        "qty": qty_diff,
                        "field_change": "physical_qty",
                        "qty_before": physical_before,
                        "note": item.get("note"),
                        "occurred_at": received_at,
                    }
                )

            elif new_status == PurchaseOrder.POStatus.COMPLETED:
                remaining_qty = (item.get("ordered_qty") or 0) - (item.get("received_qty") or 0)
                if remaining_qty > 0 and pvw.incoming_qty > 0:
                    incoming_qty_before = pvw.incoming_qty
                    incoming_change = min(incoming_qty_before, remaining_qty)
                    pvw.incoming_qty -= incoming_change
                    update_fields_pvw.add("incoming_qty")

                    pv.total_incoming_qty = max(0, pv.total_incoming_qty - incoming_change)
                    update_fields_pv.add("total_incoming_qty")

                    movements.append(
                        {
                            "product_variant_id": product_variant_id,
                            "qty": -incoming_change,
                            "field_change": "incoming_qty",
                            "qty_before": incoming_qty_before,
                            "note": item.get("note"),
                        }
                    )

            pvw.udate = timezone.now()
            pv.udate = timezone.now()
            update_fields_pvw.add("udate")
            update_fields_pv.add("udate")
            update_pv.append(pv)

        if movements:
            movement_type = (
                StockMovement.MovementType.PURCHASE
                if new_status == PurchaseOrder.POStatus.ORDERED
                else StockMovement.MovementType.INBOUND
            )
            self.record_multiple_stock_movements(
                warehouse_id=po.warehouse.id,
                company_id=po.company.id,
                data=movements,
                map_product_variant=map_product_variant,
                reference_number=po.purchase_order_number,
                movement_type=movement_type,
                occurred_at=occurred_at,
            )

        ProductVariantWarehouse.objects.bulk_create(new_pvws, batch_size=100)
        if update_pvws:
            ProductVariantWarehouse.objects.bulk_update(
                update_pvws, fields=list(update_fields_pvw), batch_size=100
            )
        if update_pv:
            ProductVariant.objects.bulk_update(
                update_pv, fields=list(update_fields_pv), batch_size=100
            )

    @staticmethod
    def active_variants_with_unit_cost(company: Company) -> QuerySet[ProductVariant]:
        latest_layer = (
            ProductCogs.objects.filter(
                product_variant_id=OuterRef("pk"),
                company=company,
                warehouse__company=company,
                is_active=True,
                original_qty__gt=0,
            )
            .filter(
                Q(buying_entity__isnull=True)
                | Q(buying_entity__company=company, buying_entity__brand__company=company)
            )
            .order_by("-transaction_date", "-cdate", "-pk")
        )
        return ProductVariant.objects.filter(is_active=True, company=company).annotate(
            latest_layer_unit_cost=Subquery(latest_layer.values("cogs_amount")[:1])
        )

    @staticmethod
    def inventory_cost_expression() -> Coalesce:
        """SQL form of ProductCogs.inventory_cost, for aggregates."""
        money: DecimalField = DecimalField(max_digits=28, decimal_places=2)
        return Coalesce(
            "remaining_cost",
            ExpressionWrapper(F("cogs_amount") * F("remaining_qty"), output_field=money),
            output_field=money,
        )

    @staticmethod
    def with_stock_cost(variants: QuerySet[ProductVariant]) -> QuerySet[ProductVariant]:
        """Annotate what stock_cost() needs, so a list of variants costs one query."""
        # A mirror variant holds no stock of its own: read its source's.
        stock_pk = Coalesce(OuterRef("mirror_of_id"), OuterRef("pk"), output_field=ULIDField())
        layers = (
            ProductCogs.objects.filter(
                product_variant_id=stock_pk,
                company_id=OuterRef("company_id"),
                warehouse__company_id=OuterRef("company_id"),
                is_active=True,
                remaining_qty__gt=0,
            )
            .order_by()
            .values("product_variant_id")
        )
        stocks = (
            ProductVariantWarehouse.objects.filter(product_variant_id=stock_pk)
            .order_by()
            .values("product_variant_id")
        )
        return variants.annotate(
            layer_cost=Subquery(
                layers.annotate(total=Sum(InventoryService.inventory_cost_expression())).values(
                    "total"
                )
            ),
            layer_qty=Subquery(layers.annotate(total=Sum("remaining_qty")).values("total")),
            stock_qty=Subquery(stocks.annotate(total=Sum("physical_qty")).values("total")),
        )

    @staticmethod
    def stock_cost(variant: ProductVariant) -> tuple[Decimal, Decimal]:
        """(unit cost, total cost) of the variant's stock, from its remaining FIFO layers.

        Without remaining layers, falls back to current_cogs.
        The variant must come from with_stock_cost().
        """
        layer_qty: int | None = getattr(variant, "layer_qty")
        if layer_qty:
            total: Decimal = getattr(variant, "layer_cost")
            unit = (total / layer_qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            return unit, total
        stock_qty: int = getattr(variant, "stock_qty") or 0
        current_cogs = variant.stock_variant.current_cogs
        return current_cogs, current_cogs * stock_qty

    def _create_missing_stock_records(
        self, updates: list[dict], *, company_id: str, warehouse_id: str
    ) -> None:
        raised_variant_ids = [
            u.get("variant_id") for u in updates if u.get("type") != "min" and u.get("qty")
        ]
        if (
            not raised_variant_ids
            or not Warehouse.objects.filter(
                pk=warehouse_id, company_id=company_id, is_active=True
            ).exists()
        ):
            return
        # ignore_conflicts keeps existing rows and concurrent first entries safe;
        # ordered so overlapping batches insert in the same order.
        ProductVariantWarehouse.objects.bulk_create(
            [
                ProductVariantWarehouse(
                    company_id=company_id,
                    product_variant=variant,
                    warehouse_id=warehouse_id,
                )
                for variant in ProductVariant.objects.filter(
                    pk__in=raised_variant_ids,
                    company_id=company_id,
                    is_active=True,
                    product__company_id=company_id,
                    product__is_active=True,
                ).order_by("pk")
            ],
            ignore_conflicts=True,
        )

    @transaction.atomic
    def adjust_stock_batch(
        self, updates: list[dict], *, company_id: str, costed: bool = False
    ) -> dict:
        results: list[dict] = []
        errors: list[dict] = []
        pvws_to_update: dict[str, ProductVariantWarehouse] = {}
        movements: list[dict] = []
        movement_changes: list[list[StockChange]] = []
        layers_by_variant: dict[str, list[ProductCogs]] = defaultdict(list)
        new_layers: dict[str, ProductCogs] = {}
        consumed_layers: dict[str, ProductCogs] = {}
        active_entity_ids: list[str] = []
        default_entity_id: str | None = None

        if not updates:
            return {
                "results": results,
                "errors": errors,
                "summary": {"total": 0, "successful": 0, "failed": 0},
            }

        warehouse_id = updates[0].get("warehouse_id")
        if not warehouse_id or any(
            str(u.get("warehouse_id")) != str(warehouse_id) for u in updates
        ):
            raise ValidationError("All items in a batch adjustment must target the same warehouse.")
        variant_ids = [u.get("variant_id") for u in updates]
        now = timezone.now()
        today = timezone.localdate(now, timezone=COMPANY_TZ)
        moments = [action_time(u.get("occurred_at"), now) for u in updates]
        company = Company.objects.get(pk=company_id)
        # Before any stock lock: sales lock entities, then stock.
        entity_ids = {str(pk) for pk in lock_company_entities(company)}
        # After the lock: a role swap holds it while turning a source into a mirror.
        refuse_mirror_variants(company_id, [v for v in variant_ids if v])

        if costed:
            self._create_missing_stock_records(
                updates, company_id=company_id, warehouse_id=warehouse_id
            )

        company_stocks = ProductVariantWarehouse.objects.filter(
            company_id=company_id,
            product_variant__company_id=company_id,
            warehouse__company_id=company_id,
        )
        if costed:
            company_stocks = company_stocks.filter(product_variant__product__company_id=company_id)
        adjustment_stocks = company_stocks
        if costed:
            adjustment_stocks = adjustment_stocks.filter(
                product_variant__is_active=True,
                product_variant__product__is_active=True,
                warehouse__is_active=True,
            )
        locked = ["self", "product_variant", "warehouse"]
        if costed:
            locked.append("product_variant__product")
        pvws = list(
            adjustment_stocks.select_for_update(of=locked)
            .filter(
                product_variant_id__in=variant_ids,
                warehouse_id=warehouse_id,
            )
            .select_related("product_variant__product", "warehouse")
            .order_by("product_variant_id")
        )
        pvw_map = {str(pvw.product_variant.id): pvw for pvw in pvws}
        if pvws:
            entities = dict(
                BusinessEntity.objects.filter(
                    company_id=company_id, brand__company_id=company_id
                ).values_list("pk", "is_active")
            )
            active_entity_ids = [str(entity_id) for entity_id, active in entities.items() if active]
            if len(active_entity_ids) == 1:
                default_entity_id = active_entity_ids[0]
        if costed and pvws:
            layers = (
                ProductCogs.objects.select_for_update(of=("self",))
                .filter(
                    company_id=company_id,
                    warehouse_id=warehouse_id,
                    product_variant_id__in=pvw_map,
                )
                .filter(Q(buying_entity__isnull=True) | Q(buying_entity_id__in=entities))
                .order_by("product_variant_id", "transaction_date", "cdate", "pk")
            )
            for layer in layers:
                layers_by_variant[str(getattr(layer, "product_variant_id"))].append(layer)

        owners_by_period: dict[str, set[str]] = defaultdict(set)
        for update, occurred_at in zip(updates, moments):
            variant_id = update.get("variant_id")
            raw_qty = update.get("qty", 0)
            update_type = update.get("type", "replace")
            if costed and (
                type(raw_qty) is not int
                or not 0 <= raw_qty <= MAX_STOCK_QUANTITY
                or update_type not in ("add", "min", "set")
            ):
                raise ValidationError("Use add, min or set with a nonnegative whole quantity.")
            qty = int(raw_qty)

            pvw = pvw_map.get(str(variant_id))
            if not pvw:
                errors.append(
                    {
                        "variant_id": variant_id,
                        "warehouse_id": warehouse_id,
                        "error": "Stock record not found. Create a warehouse stock entry first.",
                    }
                )
                continue

            balance_before = pvw.physical_qty

            if update_type in ("replace", "set"):
                new_qty = qty
                if new_qty < 0:
                    errors.append(
                        {
                            "variant_id": variant_id,
                            "warehouse_id": warehouse_id,
                            "error": f"Result would be negative stock ({new_qty}). Operation rejected.",
                        }
                    )
                    continue
            elif update_type == "add":
                new_qty = pvw.physical_qty + qty
                if new_qty < 0:
                    errors.append(
                        {
                            "variant_id": variant_id,
                            "warehouse_id": warehouse_id,
                            "error": f"Result would be negative stock ({new_qty}). Operation rejected.",
                        }
                    )
                    continue
            elif update_type == "min":
                new_qty = pvw.physical_qty - qty
                if new_qty < 0:
                    errors.append(
                        {
                            "variant_id": variant_id,
                            "warehouse_id": warehouse_id,
                            "error": f"Insufficient stock. Current: {pvw.physical_qty}, requested reduction: {qty}",
                        }
                    )
                    continue
            else:
                errors.append(
                    {
                        "variant_id": variant_id,
                        "warehouse_id": warehouse_id,
                        "error": f"Invalid type: {update_type}",
                    }
                )
                continue

            delta = new_qty - balance_before
            changes: list[StockChange] = []
            movement = {
                "product_variant_id": variant_id,
                "qty": delta,
                "field_change": "physical_qty",
                "qty_before": balance_before,
                "note": f"Bulk {update_type}: {qty}",
                "occurred_at": occurred_at,
            }
            if costed:
                if new_qty > MAX_STOCK_QUANTITY or abs(delta) > MAX_STOCK_QUANTITY:
                    raise ValidationError("The resulting stock quantity is too large.")

                note = update.get("note", "")
                if not isinstance(note, str) or len(note) > MAX_ADJUSTMENT_NOTE_LENGTH:
                    raise ValidationError("Adjustment notes are too long or are invalid.")
                reason = update.get("reason")
                unit_cost = update.get("unit_cost")
                received_date = update.get("received_date")
                variant_layers = layers_by_variant[str(variant_id)]
                valuation: dict[str | None, tuple[int, Decimal]] = {}
                if delta > 0:
                    if (
                        not isinstance(unit_cost, Decimal)
                        or not unit_cost.is_finite()
                        or not 0 <= unit_cost < 10**16
                        or unit_cost != unit_cost.quantize(Decimal("0.01"))
                    ):
                        raise ValidationError(
                            "Enter a nonnegative unit cost with up to two decimals."
                        )
                    if reason is not None:
                        raise ValidationError(
                            "A reduction reason applies only when stock decreases."
                        )
                    entity_id = getattr(pvw.product_variant.product, "business_entity_id")
                    owner_id = str(entity_id) if entity_id is not None else default_entity_id
                    if owner_id not in active_entity_ids:
                        raise ValidationError(
                            "Assign an active company business entity to the product."
                        )
                    earliest = variant_layers[0].transaction_date if variant_layers else None
                    if received_date is None:
                        if earliest == date.min:
                            raise ValidationError(
                                "Unable to date the manual layer before existing stock."
                            )
                        received_date = (
                            earliest - timedelta(days=1)
                            if earliest
                            else timezone.localdate(occurred_at, timezone=COMPANY_TZ)
                        )
                    if (
                        type(received_date) is not date
                        or received_date > today
                        or (earliest is not None and received_date >= earliest)
                    ):
                        raise ValidationError(
                            "Use a received date before existing layers and no later than today."
                        )
                    value = (unit_cost or Decimal("0.00")) * delta
                    if value >= 10**16:
                        raise ValidationError("The total cost of the new stock is too large.")
                    layer = ProductCogs(
                        company_id=company_id,
                        warehouse_id=warehouse_id,
                        product_variant_id=variant_id,
                        buying_entity_id=owner_id,
                        transaction_date=received_date,
                        price_rmb=Decimal(0),
                        exchange_rate=Decimal(0),
                        cogs_amount=unit_cost,
                        original_qty=delta,
                        remaining_qty=delta,
                        original_cost=value,
                        remaining_cost=value,
                        is_manually_costed=True,
                    )
                    new_layers[str(layer.pk)] = layer
                    variant_layers.insert(0, layer)
                    changes.append(stock_change(layer, LayerValue(), occurred_at))
                    valuation[owner_id] = (delta, value)
                    reason = StockMovement.AdjustmentReason.ADJUSTMENT
                else:
                    if unit_cost is not None or received_date is not None:
                        raise ValidationError(
                            "Unit cost and received date apply only when stock increases."
                        )
                    if delta < 0:
                        if reason not in StockMovement.AdjustmentReason.values:
                            raise ValidationError("Choose a stock reduction reason.")
                        remaining = -delta
                        for layer in variant_layers:
                            if not layer.is_active or layer.remaining_qty <= 0:
                                continue
                            quantity = min(remaining, layer.remaining_qty)
                            before = layer_value(layer)
                            value = layer.take_cost(quantity)
                            changes.append(stock_change(layer, before, occurred_at))
                            if str(layer.pk) not in new_layers:
                                consumed_layers[str(layer.pk)] = layer
                            buyer_id = getattr(layer, "buying_entity_id")
                            owner_id = str(buyer_id) if buyer_id is not None else None
                            owner_qty, owner_value = valuation.get(owner_id, (0, Decimal(0)))
                            valuation[owner_id] = (owner_qty - quantity, owner_value - value)
                            remaining -= quantity
                            if remaining == 0:
                                break
                        if remaining:
                            raise ValidationError("Insufficient costed stock for this reduction.")

                movement.update(
                    note=note,
                    reason=reason,
                    inventory_value=sum((amount for _, amount in valuation.values()), Decimal(0)),
                    valuation_by_entity=[
                        {"entity_id": owner_id, "quantity": qty, "amount": format(amount, ".2f")}
                        for owner_id, (qty, amount) in valuation.items()
                    ],
                )

            if delta or not costed:
                pvw.physical_qty = new_qty
                pvws_to_update[str(variant_id)] = pvw
                movements.append(movement)
                movement_changes.append(changes)
                if costed:
                    owners = set(valuation)
                else:
                    entity_id = getattr(pvw.product_variant.product, "business_entity_id")
                    owners = {str(entity_id) if entity_id is not None else default_entity_id}
                # Any part with no known owner answers to every entity's month close.
                owned = {owner for owner in owners if owner is not None}
                owners_by_period[period_for(company, occurred_at)] |= (
                    entity_ids if None in owners else owned
                )

            results.append(
                {
                    "variant_id": variant_id,
                    "warehouse_id": warehouse_id,
                    "old_qty": balance_before,
                    "new_qty": new_qty,
                }
            )

        if costed and errors:
            raise ValidationError(errors[0]["error"])
        if owners_by_period:
            closed = Q()
            for period, period_owners in owners_by_period.items():
                closed |= Q(business_entity_id__in=period_owners) & closed_period_q(period)
            if PeriodClose.objects.filter(closed, company_id=company_id).exists():
                raise PeriodClosed()
        if costed and movements:
            ProductCogs.objects.bulk_create(new_layers.values(), batch_size=100)
            ProductCogs.objects.bulk_update(
                consumed_layers.values(), ["remaining_qty", "remaining_cost"], batch_size=100
            )

        if pvws_to_update:
            ProductVariantWarehouse.objects.bulk_update(
                pvws_to_update.values(), ["physical_qty"], batch_size=100
            )

            variants = list(
                ProductVariant.objects.select_for_update()
                .filter(id__in=pvws_to_update, company_id=company_id)
                .prefetch_related(Prefetch("warehouse_stocks", queryset=company_stocks))
            )

            for variant in variants:
                variant.total_available_qty = sum(
                    w.physical_qty - w.checkout_qty for w in variant.warehouse_stocks.all()
                )
                if costed and abs(variant.total_available_qty) > MAX_STOCK_QUANTITY:
                    raise ValidationError("The resulting available stock quantity is too large.")

            ProductVariant.objects.bulk_update(variants, ["total_available_qty"], batch_size=100)

            map_product_variant = {str(v.id): v for v in variants}

            if movements:
                created = self.record_multiple_stock_movements(
                    warehouse_id=warehouse_id,
                    company_id=company_id,
                    data=movements,
                    map_product_variant=map_product_variant,
                    reference_number="BULK_ADJ",
                    movement_type=StockMovement.MovementType.ADJUSTMENT,
                )
                for stock_movement, changes in zip(created, movement_changes):
                    for change in changes:
                        change.source_id = str(stock_movement.pk)
                write_stock_values(
                    company,
                    StockValueEntry.Cause.ADJUSTMENT,
                    [change for changes in movement_changes for change in changes],
                )

        return {
            "results": results,
            "errors": errors,
            "summary": {"total": len(updates), "successful": len(results), "failed": len(errors)},
        }

    @staticmethod
    def _freight_weights(units: list[tuple[ProductVariant, int]]) -> list[Decimal]:
        return [
            Decimal(max(0, variant.product.length or 0))
            * Decimal(max(0, variant.product.width or 0))
            * Decimal(max(0, variant.product.height or 0))
            * quantity
            for variant, quantity in units
        ]

    @staticmethod
    def _allocate_fee_cents(
        amount: Decimal, weights: list[Decimal], quantities: list[int]
    ) -> list[Decimal]:
        if not any(weights):
            weights = [Decimal(quantity) for quantity in quantities]
        shares = allocate_largest_remainder(int(amount.scaleb(2)), weights)
        return [Decimal(cents).scaleb(-2) for cents in shares]

    @staticmethod
    def _receipt_value_weight(item: dict[str, Any], quantity: int) -> Decimal:
        ordered = item.get("ordered_qty") or 0
        value = item.get("discounted_total_price_base")
        if value is not None and ordered:
            unit_value = Decimal(str(value)) / ordered
        else:
            unit_value = Decimal(str(item.get("unit_price_base") or 0))
        return max(Decimal(0), unit_value) * quantity

    @staticmethod
    def _po_freight_layers(po: PurchaseOrder) -> list[tuple[ProductCogs, PurchaseOrderDetail]]:
        details = {detail.pk: detail for detail in po.order_details.all()}
        variants = [getattr(detail, "product_variant_id") for detail in details.values()]
        details_by_variant = dict(zip(variants, details.values()))
        variant_counts = Counter(variants)
        layers = list(
            ProductCogs.objects.select_for_update(of=("self",))
            .filter(InventoryService.po_layers_q(po), warehouse=po.warehouse, original_qty__gt=0)
            .select_related("product_variant__product")
            .order_by("transaction_date", "cdate", "id")
        )
        legacy_variants = {
            layer.product_variant.pk
            for layer in layers
            if not getattr(layer, "purchase_order_detail_id")
        }
        ambiguous_variants = set(
            PurchaseOrderDetail.objects.filter(
                purchase_order__company=po.company,
                purchase_order__warehouse=po.warehouse,
                purchase_order__purchase_order_number=po.purchase_order_number,
                product_variant_id__in=legacy_variants,
            )
            .exclude(purchase_order=po)
            .values_list("product_variant_id", flat=True)
        )
        matched = []
        for layer in layers:
            variant = layer.product_variant
            detail_id = getattr(layer, "purchase_order_detail_id")
            if (
                getattr(variant, "company_id") != po.company.pk
                or getattr(variant.product, "company_id") != po.company.pk
                or getattr(layer, "buying_entity_id") not in (None, getattr(po, "buying_entity_id"))
                or (
                    detail_id is not None
                    and getattr(details[detail_id], "product_variant_id") != variant.pk
                )
                or (
                    detail_id is None
                    and (variant_counts[variant.pk] != 1 or variant.pk in ambiguous_variants)
                )
            ):
                raise ValidationError(f"Cannot attribute historical freight for PO {po.pk}.")
            matched.append(
                (layer, details[detail_id] if detail_id else details_by_variant[variant.pk])
            )
        return matched

    def _settle_remaining_freight(
        self,
        po: PurchaseOrder,
        variances: list[Decimal],
        has_discount: bool,
        occurred_at: datetime,
    ) -> list[Decimal]:
        capitalized = [Decimal("0.00")] * len(variances)
        buyers = lock_company_entities(po.company, getattr(po, "buying_entity_id"))
        assert_periods_open(po.company, buyers, occurred_at)
        layers = self._po_freight_layers(po)
        remaining = [
            (layer, detail)
            for layer, detail in layers
            if layer.is_active and layer.remaining_qty > 0
        ]
        if remaining:
            before = [layer_value(layer) for layer, _ in remaining]
            quantities = [layer.remaining_qty for layer, _ in remaining]
            value_weights = [
                self._receipt_value_weight(
                    {
                        "ordered_qty": detail.ordered_qty,
                        "discounted_total_price_base": (
                            detail.discounted_total_price_base
                            if has_discount and detail.discounted_total_price_base is not None
                            else detail.total_price_base
                        ),
                        "unit_price_base": detail.unit_price_base,
                    },
                    layer.remaining_qty,
                )
                for layer, detail in remaining
            ]
            capitalized = [variances[0], *(max(Decimal("0.00"), v) for v in variances[1:])]
            frozen = [
                layer.cost_of_first_units(
                    layer.allocated_shipping_fee,
                    layer.original_qty,
                    layer.original_qty - layer.remaining_qty,
                )
                for layer, _ in remaining
            ]
            target = sum(layer.allocated_shipping_fee for layer, _ in layers) + variances[0]
            target -= sum(frozen)
            target -= sum(
                layer.allocated_shipping_fee
                for layer, _ in layers
                if not layer.is_active or layer.remaining_qty <= 0
            )
            freight_targets = self._allocate_fee_cents(target, [], quantities)
            freight_shares = [
                value + sold - layer.allocated_shipping_fee
                for (layer, _), sold, value in zip(remaining, frozen, freight_targets)
            ]
            shares = [
                self._allocate_fee_cents(amount, weights, quantities)
                for amount, weights in zip(capitalized[1:], [value_weights, value_weights])
            ]
            for (layer, _), fees in zip(remaining, zip(freight_shares, *shares)):
                added = sum(fees, Decimal("0.00"))
                if not any(fees):
                    continue
                for field, fee in zip(PO_FEE_FIELDS, fees):
                    setattr(layer, field, getattr(layer, field) + fee)
                self._adjust_remaining_layer_cost(
                    layer, added, f"Landed inventory value is too large for PO {po.pk}."
                )
            ProductCogs.objects.bulk_update(
                [layer for layer, _ in remaining],
                [*PO_FEE_FIELDS, "original_cost", "remaining_cost", "cogs_amount"],
            )
            write_stock_values(
                po.company,
                StockValueEntry.Cause.FREIGHT_SETTLEMENT,
                [
                    stock_change(layer, value, occurred_at)
                    for (layer, _), value in zip(remaining, before)
                ],
            )

        adjustment = sum(
            (variance - value for variance, value in zip(variances, capitalized)), Decimal("0.00")
        )
        if adjustment:
            if abs(adjustment) > MAX_PO_LAYER_VALUE:
                raise ValidationError(f"Freight adjustment is too large for PO {po.pk}.")
            PurchaseOrderFreightAdjustment.objects.create(
                purchase_order=po,
                company=po.company,
                occurred_at=occurred_at,
                amount=adjustment,
            )
        return capitalized

    @staticmethod
    def _adjust_remaining_layer_cost(
        layer: ProductCogs, adjustment: Decimal, limit_error: str
    ) -> None:
        layer.original_cost = layer.received_cost + adjustment
        layer.remaining_cost = layer.inventory_cost + adjustment
        if max(abs(layer.original_cost), abs(layer.remaining_cost)) > MAX_PO_LAYER_VALUE:
            raise ValidationError(limit_error)
        layer.cogs_amount = (layer.remaining_cost / layer.remaining_qty).quantize(
            Decimal("0.01"), rounding=ROUND_FLOOR
        )

    @transaction.atomic
    def settle_po_goods_cost(
        self, po: PurchaseOrder, paid_targets: dict[str, Decimal], occurred_at: datetime
    ) -> dict[str, Decimal]:
        if not paid_targets:
            return {}
        layers_by_detail: dict[str, list[ProductCogs]] = defaultdict(list)
        for layer, detail in self._po_freight_layers(po):
            layers_by_detail[str(detail.pk)].append(layer)
        adjustments = {}
        changed = []
        before = []
        for detail_id, paid in paid_targets.items():
            original_goods = Decimal("0.00")
            remaining = []
            remaining_goods = []
            for layer in layers_by_detail[detail_id]:
                gross = layer.received_cost
                goods = max(
                    Decimal("0.00"), gross - sum(getattr(layer, key) for key in PO_FEE_FIELDS)
                )
                original_goods += goods
                if layer.is_active and layer.remaining_qty > 0:
                    previously_removed = layer.original_qty - layer.remaining_qty
                    removed = layer.cost_of_first_units(
                        goods, layer.original_qty, previously_removed
                    )
                    remaining.append(layer)
                    remaining_goods.append(min(goods - removed, layer.inventory_cost))

            if not remaining:
                continue
            change = max(paid - original_goods, -sum(remaining_goods, Decimal("0.00")))
            if not change:
                adjustments[detail_id] = Decimal("0.00")
                continue
            weights = (
                [Decimal(layer.remaining_qty) for layer in remaining]
                if change > 0
                else remaining_goods
            )
            shares = allocate_largest_remainder(int(change.scaleb(2)), weights)
            for layer, cents in zip(remaining, shares):
                before.append(layer_value(layer))
                self._adjust_remaining_layer_cost(
                    layer,
                    Decimal(cents).scaleb(-2),
                    f"Goods inventory value is too large for PO {po.pk}.",
                )
                changed.append(layer)
            adjustments[detail_id] = change
        if changed:
            ProductCogs.objects.bulk_update(
                changed, ["original_cost", "remaining_cost", "cogs_amount"]
            )
            write_stock_values(
                po.company,
                StockValueEntry.Cause.GOODS_SETTLEMENT,
                [stock_change(layer, value, occurred_at) for layer, value in zip(changed, before)],
            )
        return adjustments

    @transaction.atomic
    def update_cogs_on_po(
        self,
        po: PurchaseOrder,
        new_status: str,
        data: list[dict],
        *,
        freight_bill: Decimal | None = None,
        value_fee_bills: tuple[Decimal, Decimal] | None = None,
        has_discount: bool | None = None,
        closing_at: datetime | None = None,
    ) -> None:
        """Update COGS when PO status changes.

        Each positive receipt delta creates a separately dated layer.
        Reductions correct only the newest unsold receipt units.

        Args:
            po: PurchaseOrder instance (must have warehouse.id attribute)
            new_status: Target status (DELIVERED or COMPLETED)
            data: List of dicts with product_variant_id, ordered_qty, received_qty, updated_qty
            freight_bill: Estimate on receipt, or net actual bill on completion
            value_fee_bills: PO delivery and commission totals when edited in this request
            has_discount: Effective discount setting when edited during settlement
            closing_at: Shared posting timestamp when the PO is explicitly settled
        """
        closing = new_status == PurchaseOrder.POStatus.COMPLETED
        if not closing and (new_status != PurchaseOrder.POStatus.DELIVERED or not data):
            return

        if getattr(po.warehouse, "company_id") != po.company.pk:
            raise ValidationError("Warehouse does not belong to this company.")
        product_variant_ids = [item.get("product_variant_id") for item in data]
        product_variants = list(
            ProductVariant.objects.filter(id__in=product_variant_ids, company=po.company)
            .select_related("product")
            .only(
                "id",
                "product_id",
                "company_id",
                "product__length",
                "product__width",
                "product__height",
            )
        )

        map_product_variant = {str(pv.id): pv for pv in product_variants}
        for item in data:
            if str(item.get("product_variant_id")) not in map_product_variant:
                raise ValidationError("A product variant does not belong to this company.")

        reference_number: str | None = getattr(po, "purchase_order_number", None)
        corrections = [
            item for item in data if item.get("received_qty", 0) < (item.get("updated_qty") or 0)
        ]
        newest_detail_cogs: dict[str, ProductCogs] = {}
        newest_legacy_cogs: dict[str, ProductCogs] = {}
        unique_variant_ids: set[str] = set()
        if corrections and reference_number:
            corrected_variant_ids = {item["product_variant_id"] for item in corrections}
            corrected_details = {
                item["purchase_order_detail"].pk
                for item in corrections
                if item.get("purchase_order_detail") is not None
            }
            unique_variant_ids = {
                str(variant_id)
                for variant_id in po.order_details.filter(
                    product_variant_id__in=corrected_variant_ids
                )
                .order_by()
                .values("product_variant_id")
                .annotate(detail_count=Count("id"))
                .filter(detail_count=1)
                .values_list("product_variant_id", flat=True)
            }
            ambiguous_variant_ids = {
                str(variant_id)
                for variant_id in PurchaseOrderDetail.objects.filter(
                    purchase_order__company=po.company,
                    purchase_order__warehouse=po.warehouse,
                    purchase_order__purchase_order_number=reference_number,
                    product_variant_id__in=corrected_variant_ids,
                )
                .exclude(purchase_order=po)
                .values_list("product_variant_id", flat=True)
                .distinct()
            }
            unique_variant_ids -= ambiguous_variant_ids
            legacy_variant_ids = unique_variant_ids | {
                str(item["product_variant_id"])
                for item in corrections
                if item.get("purchase_order_detail") is None
                and str(item["product_variant_id"]) not in ambiguous_variant_ids
            }
            for cogs in (
                ProductCogs.objects.select_for_update()
                .filter(
                    company=po.company,
                    product_variant_id__in=corrected_variant_ids,
                    warehouse=po.warehouse,
                    original_qty__gt=0,
                )
                .filter(
                    Q(purchase_order_detail_id__in=corrected_details)
                    | Q(
                        purchase_order_detail__isnull=True,
                        reference_number=reference_number,
                        product_variant_id__in=legacy_variant_ids,
                    )
                )
                .order_by("-transaction_date", "-cdate", "-id")
            ):
                detail_id = getattr(cogs, "purchase_order_detail_id")
                if detail_id is not None:
                    newest_detail_cogs.setdefault(str(detail_id), cogs)
                else:
                    newest_legacy_cogs.setdefault(str(getattr(cogs, "product_variant_id")), cogs)

        now = timezone.now()
        posted_at = closing_at or now
        released_fees = [Decimal("0.00")] * len(PO_FEE_FIELDS)
        corrected_layers = []
        # Two lines may correct one layer: keep its first snapshot only.
        corrected_before: dict[str, tuple[ProductCogs, LayerValue]] = {}
        for item in corrections:
            detail = item.get("purchase_order_detail")
            variant_id = str(item["product_variant_id"])
            removed = item["updated_qty"] - item["received_qty"]
            layer = newest_detail_cogs.get(str(detail.pk)) if detail is not None else None
            if detail is None or variant_id in unique_variant_ids:
                legacy = newest_legacy_cogs.get(variant_id)
                if legacy and (
                    layer is None
                    or (legacy.transaction_date, legacy.cdate, str(legacy.pk))
                    > (layer.transaction_date, layer.cdate, str(layer.pk))
                ):
                    layer = legacy
            if layer is None or layer.remaining_qty < removed:
                raise ValidationError(
                    "Cannot decrease received_qty: COGS remaining_qty on the newest receipt "
                    "is insufficient. This protects units already sold. Correct the receipt "
                    "batches separately or record a stock adjustment."
                )
            corrected_before.setdefault(str(layer.pk), (layer, layer_value(layer)))
            allocated_fees = [getattr(layer, field) for field in PO_FEE_FIELDS]
            if layer.remaining_cost is not None and layer.original_cost is not None:
                kept_cost = layer.cost_of_first_units(
                    layer.remaining_cost, layer.remaining_qty, layer.remaining_qty - removed
                )
                removed_cost = layer.remaining_cost - kept_cost
                goods_cost = (layer.original_cost - sum(allocated_fees)) / layer.original_qty
                removed_fees = removed_cost - goods_cost * removed
                released = self._allocate_fee_cents(
                    removed_fees, allocated_fees, [1] * len(allocated_fees)
                )
                layer.original_cost -= removed_cost
                layer.remaining_cost = kept_cost
            else:
                released = [
                    fee
                    - layer.cost_of_first_units(
                        fee, layer.original_qty, layer.original_qty - removed
                    )
                    for fee in allocated_fees
                ]
            for index, (field, fee, credit) in enumerate(
                zip(PO_FEE_FIELDS, allocated_fees, released)
            ):
                released_fees[index] += credit
                setattr(layer, field, fee - credit)
            layer.original_qty -= removed
            layer.remaining_qty -= removed
            corrected_layers.append(layer)
        if corrected_layers:
            ProductCogs.objects.bulk_update(
                corrected_layers,
                [
                    "original_qty",
                    "remaining_qty",
                    "original_cost",
                    "remaining_cost",
                    *PO_FEE_FIELDS,
                ],
            )
            write_stock_values(
                po.company,
                StockValueEntry.Cause.RECEIPT_CORRECTION,
                [
                    stock_change(layer, value, posted_at)
                    for layer, value in corrected_before.values()
                ],
            )

        new_receipts = [
            (item, item.get("received_qty", 0) - (item.get("updated_qty") or 0))
            for item in data
            if item.get("received_qty", 0) > (item.get("updated_qty") or 0)
        ]
        if freight_bill is None:
            freight_bill = Decimal(str(po.shipping_fee or 0))
            if closing and po.actual_shipping_fee is not None:
                freight_bill = po.actual_shipping_fee
        stored_fees = [getattr(po, field) for field in PO_FEE_FIELDS]
        layers = None
        if any(amount is None for amount in stored_fees):
            # Read historical layers once when starting to track freight already allocated.
            if closing or po.total_received_qty:
                layers = self._po_freight_layers(po)
            booked = [
                sum((getattr(layer, field) for layer, _ in layers or []), Decimal("0.00"))
                for field in PO_FEE_FIELDS
            ]
        else:
            booked = [amount - released for amount, released in zip(stored_fees, released_fees)]

        quantities = [quantity for _, quantity in new_receipts]
        freight_weights = (
            []
            if closing
            else self._freight_weights(
                [
                    (map_product_variant[str(item["product_variant_id"])], quantity)
                    for item, quantity in new_receipts
                ]
            )
        )
        exchange_rate = Decimal(str(po.exchange_rate or 1))
        total_item_amount = Decimal(str(po.total_item_amount or 0))
        if value_fee_bills is None:
            delivery_fee = Decimal(str(po.delivery_fee or 0))
            value_fee_bills = (
                Decimal(round(delivery_fee * Decimal(str(po.exchange_rate or 0)))),
                Decimal(str(po.commission_fee or 0)),
            )
        bills = [freight_bill, *value_fee_bills]
        value_weights = [
            self._receipt_value_weight(item, quantity) for item, quantity in new_receipts
        ]
        variances = [bill - amount for bill, amount in zip(bills, booked)]
        allocatable = [max(Decimal("0.00"), variance) for variance in variances]
        if closing:
            allocatable[0] = Decimal("0.00")
        if not closing:
            freight_fraction = (
                Decimal(sum(quantities)) / po.total_ordered_qty
                if po.total_ordered_qty
                else Decimal(0)
            )
            value_fraction = (
                sum(value_weights, Decimal(0)) / total_item_amount
                if total_item_amount > 0
                else Decimal(0)
            )
            allocatable = [
                min(
                    amount,
                    (max(Decimal(0), bill) * fraction).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    ),
                )
                for amount, bill, fraction in zip(
                    allocatable, bills, [freight_fraction, value_fraction, value_fraction]
                )
            ]
        fee_shares = [
            self._allocate_fee_cents(amount, weights, quantities)
            for amount, weights in zip(allocatable, [freight_weights, value_weights, value_weights])
        ]

        create_cogs_records: list[ProductCogs] = []
        for (item, qty_diff), fees in zip(new_receipts, zip(*fee_shares)):
            allocated_shipping, allocated_delivery, allocated_commission = fees
            product_variant_id = str(item["product_variant_id"])
            pv = map_product_variant[product_variant_id]
            unit_price_foreign = (
                item.get("discounted_unit_price_foreign") or item.get("unit_price_foreign") or 0
            )
            item_exchange_rate = Decimal(str(item.get("exchange_rate") or exchange_rate)).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            received_date = self._received_day(item, po)
            if unit_price_foreign and item_exchange_rate != 1:
                price_rmb = unit_price_foreign
                unit_price_idr = Decimal(str(unit_price_foreign)) * item_exchange_rate
            else:
                price_rmb = Decimal("0")
                unit_price_idr = Decimal(str(item.get("unit_price_base") or 0))
            extended_cost = unit_price_idr.to_integral_value(rounding=ROUND_FLOOR) * qty_diff + sum(
                fees
            )
            if abs(extended_cost) > MAX_PO_LAYER_VALUE:
                raise ValidationError(f"Landed inventory value is too large for PO {po.pk}.")
            cogs_amount = (extended_cost / qty_diff).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)

            assert reference_number is not None
            create_cogs_records.append(
                ProductCogs(
                    company=po.company,
                    product_variant=pv,
                    warehouse=po.warehouse,
                    purchase_order_detail=item.get("purchase_order_detail"),
                    buying_entity_id=getattr(po, "buying_entity_id"),
                    reference_number=reference_number,
                    transaction_date=received_date,
                    price_rmb=price_rmb,
                    exchange_rate=item_exchange_rate,
                    cogs_amount=cogs_amount,
                    original_cost=extended_cost,
                    remaining_cost=extended_cost,
                    allocated_shipping_fee=allocated_shipping,
                    allocated_delivery_fee=allocated_delivery,
                    allocated_commission_fee=allocated_commission,
                    original_qty=qty_diff,
                    remaining_qty=qty_diff,
                )
            )

        if create_cogs_records:
            ProductCogs.objects.bulk_create(create_cogs_records, batch_size=100)
            write_stock_values(
                po.company,
                StockValueEntry.Cause.RECEIPT,
                [
                    stock_change(layer, LayerValue(), day_start(layer.transaction_date, now))
                    for layer in create_cogs_records
                ],
            )

        capitalized = [sum(shares, Decimal("0.00")) for shares in fee_shares]
        if closing:
            outstanding = [variance - amount for variance, amount in zip(variances, capitalized)]
            settled = self._settle_remaining_freight(
                po,
                outstanding,
                po.has_discount if has_discount is None else has_discount,
                posted_at,
            )
            capitalized = [amount + extra for amount, extra in zip(capitalized, settled)]
        update_fields = []
        for field, prior, amount in zip(PO_FEE_FIELDS, booked, capitalized):
            total = prior + amount
            if abs(total) > MAX_PO_LAYER_VALUE:
                raise ValidationError(f"Total landed fees are too large for PO {po.pk}.")
            if getattr(po, field) != total:
                setattr(po, field, total)
                update_fields.append(field)
        if update_fields:
            po.save(update_fields=update_fields)

    @staticmethod
    def parse_marketplace_xlsx(file_obj: Any) -> list[dict]:
        """
        Parse an xlsx file and return list of {"sku": str, "qty": int}.
        Detects header row in first 5 rows.
        SKU column names (case-insensitive): sku reference no., seller sku, sku, sku_variant_code
        Stock column names (case-insensitive): current stock, normal stock, available stock, stock, quantity, qty
        Skips rows where SKU cell is empty or None.
        Returns [] if no valid SKU/stock columns found -- caller should handle this.
        """
        import io
        import re
        import zipfile

        import openpyxl

        from apps.finance.services.openings_upload_service import (
            MAX_UPLOAD_BYTES,
            exceeds_expanded_size,
        )

        raw = file_obj.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise ValidationError("The workbook exceeds 25 MB.")
        buf = io.BytesIO(raw)
        patched = io.BytesIO()
        with zipfile.ZipFile(buf, "r") as zin, zipfile.ZipFile(patched, "w") as zout:
            if exceeds_expanded_size(zin):
                raise ValidationError("The expanded workbook exceeds 200 MB.")
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename.startswith("xl/worksheets/") and info.filename.endswith(".xml"):
                    data = re.sub(rb' activePane="[^"]*"', b"", data)
                zout.writestr(info, data)
        patched.seek(0)
        wb = openpyxl.load_workbook(patched, data_only=True)
        ws = wb.active

        SKU_ALIASES = {"sku reference no.", "seller sku", "sku", "sku_variant_code"}
        STOCK_ALIASES = {
            "current stock",
            "normal stock",
            "available stock",
            "stock",
            "quantity",
            "qty",
            "stok",
        }
        PRODUCT_NAME_ALIASES = {"nama produk", "product name", "product", "nama"}
        VARIANT_NAME_ALIASES = {"nama variasi", "variation name", "variasi", "variant name"}

        rows = list(ws.iter_rows(values_only=True))

        header_row_idx = None
        sku_col_idx = None
        stock_col_idx = None
        product_name_col_idx = None
        variant_name_col_idx = None
        for i, row in enumerate(rows[:5]):
            for j, cell in enumerate(row):
                if cell is None:
                    continue
                cell_lower = str(cell).strip().lower()
                if cell_lower in SKU_ALIASES and sku_col_idx is None:
                    sku_col_idx = j
                if cell_lower in STOCK_ALIASES and stock_col_idx is None:
                    stock_col_idx = j
                if cell_lower in PRODUCT_NAME_ALIASES and product_name_col_idx is None:
                    product_name_col_idx = j
                if cell_lower in VARIANT_NAME_ALIASES and variant_name_col_idx is None:
                    variant_name_col_idx = j
            if sku_col_idx is not None and stock_col_idx is not None:
                header_row_idx = i
                break

        if header_row_idx is None or sku_col_idx is None or stock_col_idx is None:
            return []

        result = []
        for row in rows[header_row_idx + 1 :]:
            if not row or len(row) <= max(sku_col_idx, stock_col_idx):
                continue
            sku = row[sku_col_idx]
            qty_raw = row[stock_col_idx]
            if sku is None or str(sku).strip() == "":
                continue
            try:
                quantity = Decimal(str(qty_raw)) if qty_raw is not None else Decimal(0)
            except InvalidOperation:
                continue
            if quantity.is_nan():
                continue
            # checked before int(), which fails on infinity and stalls on huge exponents
            if not 0 <= quantity <= MAX_STOCK_QUANTITY:
                raise ValidationError(
                    f"Stock quantity for SKU {str(sku).strip()} "
                    f"must be between 0 and {MAX_STOCK_QUANTITY}."
                )
            qty = int(quantity)
            file_product_name = (
                str(row[product_name_col_idx]).strip()
                if product_name_col_idx is not None
                and product_name_col_idx < len(row)
                and row[product_name_col_idx] is not None
                else ""
            )
            file_variant_name = (
                str(row[variant_name_col_idx]).strip()
                if variant_name_col_idx is not None
                and variant_name_col_idx < len(row)
                and row[variant_name_col_idx] is not None
                else ""
            )
            result.append(
                {
                    "sku": str(sku).strip(),
                    "qty": qty,
                    "file_product_name": file_product_name,
                    "file_variant_name": file_variant_name,
                }
            )

        wb.close()
        return result

    @transaction.atomic
    def reconcile_marketplace_stock(
        self,
        rows: list[dict],
        warehouse_id: str,
        company_id: str,
        marketplace_name: str,
        dry_run: bool = False,
        business_entity_id: object = None,
    ) -> dict:
        """
        Reconcile stock from a marketplace file.
        rows: list of {"sku": str, "qty": int}
        For each row:
          - Find ProductVariant by sku_variant_code (company, and entity when given)
          - A code on more than one variant is listed in not_found with a reason
          - If not found: add to not_found list
          - If found: get or create ProductVariantWarehouse for the warehouse
          - If current physical_qty == target qty: add to skipped
          - If different: compute delta = target - current; update physical_qty; create MARKETPLACE_SYNC movement
        dry_run=True: compute all results but do NOT save anything.
        """
        from apps.catalog.models import ProductVariant
        from apps.catalog.selectors import MORE_THAN_ONE_ENTITY, variants_by_sku
        from apps.inventory.models import ProductVariantWarehouse, StockMovement

        reconciled = []
        skipped = []
        not_found = []
        errors = []

        if not rows:
            return {
                "reconciled": reconciled,
                "skipped": skipped,
                "not_found": not_found,
                "errors": errors,
                "summary": {"total": 0, "reconciled": 0, "skipped": 0, "not_found": 0},
            }

        skus = [r["sku"] for r in rows]
        # Before the mirror state is read: a role swap holds this lock while moving the stock.
        lock_company_entities(Company.objects.get(pk=company_id))
        variant_map, ambiguous = variants_by_sku(
            company_id, skus, business_entity_id=business_entity_id, active_only=True
        )
        # A mirror holds no stock: its codes are reported, and no stock row is made.
        mirrored = {sku for sku, v in variant_map.items() if getattr(v, "mirror_of_id")}
        variant_map = {sku: v for sku, v in variant_map.items() if sku not in mirrored}

        variant_ids = [v.id for v in variant_map.values()]
        pvws_qs = ProductVariantWarehouse.objects.select_for_update().filter(
            product_variant_id__in=variant_ids,
            warehouse_id=warehouse_id,
        )
        pvw_map: dict[str, ProductVariantWarehouse] = {
            str(pvw.product_variant_id): pvw  # type: ignore[attr-defined]
            for pvw in pvws_qs
        }

        movements_data: list[dict] = []
        pvws_to_update: list[ProductVariantWarehouse] = []
        pvws_to_create: list[ProductVariantWarehouse] = []

        reference_number = f"MKT-RECONCILE-{marketplace_name[:20].upper().replace(' ', '-')}"

        for row in rows:
            sku = row["sku"]
            target_qty = row["qty"]
            variant = variant_map.get(sku)

            if not variant:
                entry = {
                    "sku": sku,
                    "file_product_name": row.get("file_product_name", ""),
                    "file_variant_name": row.get("file_variant_name", ""),
                }
                if sku in ambiguous:
                    entry["reason"] = (
                        f"SKU code is in {MORE_THAN_ONE_ENTITY}; choose a sales channel"
                    )
                elif sku in mirrored:
                    entry["reason"] = "SKU code belongs to a mirrored product, which holds no stock"
                not_found.append(entry)
                continue

            variant_id_str = str(variant.id)
            pvw = pvw_map.get(variant_id_str)

            if pvw is None:
                pvw = ProductVariantWarehouse(
                    product_variant=variant,
                    warehouse_id=warehouse_id,
                    company_id=company_id,
                    physical_qty=0,
                    checkout_qty=0,
                )
                pvw_map[variant_id_str] = pvw
                pvws_to_create.append(pvw)

            current_qty = pvw.physical_qty
            if current_qty == target_qty:
                skipped.append(
                    {
                        "sku": sku,
                        "qty": target_qty,
                        "product_name": variant.product.name,
                        "variant_name": variant.name,
                    }
                )
                continue

            delta = target_qty - current_qty
            pvw.physical_qty = target_qty
            pvws_to_update.append(pvw)

            movements_data.append(
                {
                    "product_variant_id": str(variant.id),
                    "qty": delta,
                    "field_change": "physical_qty",
                    "qty_before": current_qty,
                    "note": f"Marketplace reconciliation: {marketplace_name}",
                }
            )
            reconciled.append(
                {
                    "sku": sku,
                    "variant_id": str(variant.id),
                    "before": current_qty,
                    "after": target_qty,
                    "delta": delta,
                    "product_name": variant.product.name,
                    "variant_name": variant.name,
                }
            )

        if not dry_run:
            if pvws_to_create:
                ProductVariantWarehouse.objects.bulk_create(pvws_to_create, ignore_conflicts=False)

            if pvws_to_update:
                changed_pvws = [p for p in pvws_to_update if p.pk]
                if changed_pvws:
                    ProductVariantWarehouse.objects.bulk_update(
                        changed_pvws, ["physical_qty"], batch_size=100
                    )

            all_changed_pvws = pvws_to_create + pvws_to_update
            if all_changed_pvws:
                changed_variant_ids = [str(pvw.product_variant_id) for pvw in all_changed_pvws]  # type: ignore[attr-defined]
                changed_variants = list(
                    ProductVariant.objects.filter(id__in=changed_variant_ids).prefetch_related(
                        "warehouse_stocks"
                    )
                )
                for v in changed_variants:
                    v.total_available_qty = sum(
                        w.physical_qty - w.checkout_qty for w in v.warehouse_stocks.all()
                    )
                ProductVariant.objects.bulk_update(
                    changed_variants, ["total_available_qty"], batch_size=100
                )

            if movements_data:
                stock_movements = []
                for item in movements_data:
                    pv_id = item["product_variant_id"]
                    delta = item["qty"]
                    qty_before = item["qty_before"]
                    stock_movements.append(
                        StockMovement(
                            company_id=company_id,
                            product_variant_id=pv_id,
                            warehouse_id=warehouse_id,
                            quantity=delta,
                            field_change=item["field_change"],
                            movement_type=StockMovement.MovementType.MARKETPLACE_SYNC,
                            balance_before=qty_before,
                            balance_after=qty_before + delta,
                            reference_number=reference_number,
                            note=item["note"],
                        )
                    )
                StockMovement.objects.bulk_create(stock_movements, batch_size=100)

        summary = {
            "total": len(rows),
            "reconciled": len(reconciled),
            "skipped": len(skipped),
            "not_found": len(not_found),
        }

        return {
            "reconciled": reconciled,
            "skipped": skipped,
            "not_found": not_found,
            "errors": errors,
            "summary": summary,
            "dry_run": dry_run,
        }
