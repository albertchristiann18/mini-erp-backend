import logging
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Dict, List

import ulid
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.catalog.models import Product, ProductVariant
from apps.catalog.selectors import mirror_variants
from apps.finance.services.period_service import (
    PeriodClosed,
    action_time,
    assert_period_open,
    assert_periods_open,
    lock_company_entities,
)
from apps.inventory.models import ProductVariantWarehouse, StockMovement, Warehouse
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.sales.models import (
    SalesOrder,
    SalesOrderCogsDetail,
    SalesOrderItem,
    SalesReturn,
    SalesReturnItem,
)
from apps.sales.services.cogs_consumption import CogsConsumptionService
from core.models import Company

logger = logging.getLogger(__name__)


def business_entity_ids_by_variant(
    variant_ids: Iterable[str], company_id: str
) -> dict[str, str | None]:
    """One query: variant id -> id of its product's business entity (snapshot source)."""
    rows = ProductVariant.objects.filter(
        id__in=list(variant_ids), company_id=company_id
    ).values_list("id", "product__business_entity_id")
    return {str(v): str(e) if e else None for v, e in rows}


def _action_moment(
    company: Company,
    occurred_at: datetime | None,
    seller_ids: Iterable[object],
    confirmed_date: datetime | None = None,
    order_date: datetime | None = None,
) -> datetime:
    """Date of a confirm, cancel or return (default now), checked against the sellers' months."""
    moment = action_time(occurred_at, timezone.now())
    if confirmed_date and moment < confirmed_date:
        raise ValidationError("Date cannot be before the order was confirmed.")
    if order_date and moment < order_date:
        raise ValidationError("Date cannot be before the sale.")
    assert_periods_open(company, seller_ids, moment)
    return moment


class DuplicateOrderNumber(APIException):
    status_code = 409

    def __init__(self, order: SalesOrder) -> None:
        super().__init__(
            {
                "code": "duplicate_order_number",
                "order_id": str(order.pk),
                "order_number": order.order_number,
            }
        )


class SalesOrderService:
    STATUS_TRANSITIONS: Dict[str, List[str]] = {
        "PENDING": ["CONFIRMED", "CANCELLED"],
        "CONFIRMED": ["SHIPPING", "CANCELLED"],
        "SHIPPING": ["DELIVERED"],
        "DELIVERED": ["COMPLETED", "RETURNED"],
        "COMPLETED": [],
        "CANCELLED": [],
        "RETURNED": [],
    }

    @transaction.atomic
    def create_manual_orders(self, data: dict, company: Company) -> list[SalesOrder]:
        company_id = str(company.pk)
        if data.get("company_id", company_id) != company_id:
            raise ValidationError({"company_id": "Invalid company."})
        try:
            ulid.parse(data["warehouse_id"])
        except ValueError:
            raise ValidationError({"warehouse_id": "Invalid warehouse."})
        if not Warehouse.objects.filter(pk=data["warehouse_id"], company_id=company_id).exists():
            raise ValidationError({"warehouse_id": "Invalid warehouse."})
        if data.get("marketplace_order_id"):
            raise ValidationError(
                {"marketplace_order_id": "Manual orders cannot have a marketplace order ID."}
            )
        items = data.pop("items")
        if not items:
            raise ValidationError({"items": "At least one item is required."})
        try:
            for item in items:
                item["product_variant_id"] = str(ulid.parse(item["product_variant_id"]))
        except ValueError:
            raise ValidationError({"items": "Invalid product variant or business entity."})
        variant_ids = [item["product_variant_id"] for item in items]
        list(
            Product.objects.select_for_update()
            .filter(variants__pk__in=variant_ids, company_id=company_id)
            .order_by("pk")
        )
        variants = (
            ProductVariant.objects.select_for_update(of=("self",))
            .filter(
                pk__in=variant_ids,
                company_id=company_id,
                product__company_id=company_id,
                product__business_entity__company_id=company_id,
            )
            .values_list("pk", "product__business_entity_id")
        )
        list(variants)
        list(
            Product.objects.select_for_update()
            .filter(variants__pk__in=variant_ids, company_id=company_id)
            .order_by("pk")
        )
        entities = {
            str(variant): str(entity)
            for variant, entity in ProductVariant.objects.filter(
                pk__in=variant_ids,
                company_id=company_id,
                product__company_id=company_id,
                product__business_entity__company_id=company_id,
            ).values_list("pk", "product__business_entity_id")
        }
        groups: dict[str, list] = {}
        for item in items:
            entity = entities.get(item["product_variant_id"])
            if not entity:
                raise ValidationError({"items": "Invalid product variant or business entity."})
            groups.setdefault(entity, []).append(item)
        if len(groups) > 1:
            for field in ("shipping_fee", "shipping_fee_seller"):
                if data.get(field):
                    raise ValidationError(
                        {field: "Shared shipping fees cannot be split across orders."}
                    )
        requested_channel = data.pop("sales_channel_id", None)
        # Locked so a concurrent POST cannot pass the duplicate check below.
        channels = (
            MarketplaceConnection.objects.select_for_update(of=("self",))
            .filter(
                company_id=company_id,
                platform="MANUAL",
                is_active=True,
                business_entity_id__in=groups,
            )
            .order_by("pk")
        )
        by_entity: dict[str, list] = {}
        for channel in channels:
            by_entity.setdefault(str(channel.business_entity.pk), []).append(channel)
        if requested_channel and not any(str(c.pk) == requested_channel for c in channels):
            raise ValidationError({"sales_channel_id": "Invalid manual channel."})
        chosen = []
        for entity, group in groups.items():
            candidates = by_entity.get(entity, [])
            selected = next((c for c in candidates if str(c.pk) == requested_channel), None)
            if selected is None and len(candidates) != 1:
                raise ValidationError(
                    {"sales_channel_id": "Each entity needs one unambiguous active manual channel."}
                )
            chosen.append((selected or candidates[0], group))
        existing = (
            SalesOrder.objects.filter(
                sales_channel__in=[channel for channel, _ in chosen],
                marketplace_order_number=data["marketplace_order_number"],
            )
            .order_by("pk")
            .first()
        )
        if existing:
            raise DuplicateOrderNumber(existing)
        return [
            self.create_sales_order(
                {**data, "company_id": company_id, "sales_channel_id": channel.pk, "items": group}
            )
            for channel, group in chosen
        ]

    @transaction.atomic
    def create_sales_order(self, data: dict) -> SalesOrder:
        """Create SO + items. Does NOT deduct stock (that happens on confirm)."""
        items_data = data.pop("items", [])
        warehouse_id = data.pop("warehouse_id")
        company_id = data.pop("company_id")

        # A marketplace sync sends a later status directly. A mirror's order starts pending and
        # is confirmed below, so that it takes the source's stock.
        sent_status = data.get("status")
        unsold = (None, SalesOrder.OrderStatus.PENDING, SalesOrder.OrderStatus.CANCELLED)
        held = (
            sent_status not in unsold
            and mirror_variants(company_id, [i["product_variant_id"] for i in items_data]).exists()
        )
        if held:
            data["status"] = SalesOrder.OrderStatus.PENDING

        so = SalesOrder.objects.create(
            warehouse_id=warehouse_id,
            company_id=company_id,
            **data,
        )
        if held:
            # Before the items: they reference the entities that the confirm locks.
            lock_company_entities(so.company)

        if items_data:
            entity_ids = business_entity_ids_by_variant(
                (i["product_variant_id"] for i in items_data), company_id
            )
            order_items = []
            for item_data in items_data:
                if item_data.get("quantity", 0) <= 0:
                    raise ValidationError({"items": "Item quantity must be greater than zero."})
                if item_data.get("selling_price", 0) < 0:
                    raise ValidationError({"items": "Selling price cannot be negative."})
                if item_data.get("commission_fee", 0) < 0 or item_data.get("service_fee", 0) < 0:
                    raise ValidationError({"items": "Fees cannot be negative."})
                product_variant_id = item_data.pop("product_variant_id")
                # Calculate line_total and total_marketplace_fee
                quantity = item_data.get("quantity", 0)
                selling_price = item_data.get("selling_price", 0)
                discount_amount = item_data.get("discount_amount", 0)
                commission_fee = item_data.get("commission_fee", 0)
                service_fee = item_data.get("service_fee", 0)

                item_data["line_total"] = (selling_price * quantity) - discount_amount
                item_data["total_marketplace_fee"] = commission_fee + service_fee

                order_items.append(
                    SalesOrderItem(
                        sales_order=so,
                        product_variant_id=product_variant_id,
                        business_entity_id=entity_ids.get(str(product_variant_id)),
                        company_id=company_id,
                        **item_data,
                    )
                )

            SalesOrderItem.objects.bulk_create(order_items, batch_size=100)

        self._recalculate_totals(so)
        if held and sent_status != SalesOrder.OrderStatus.RETURNED:
            return self._confirm_synced_order(so, str(sent_status))
        return so

    def _confirm_synced_order(self, so: SalesOrder, sent_status: str) -> SalesOrder:
        """Take the stock and give the order the shop's status; a refused one stays pending."""
        try:
            # Atomic, so a refusal rolls back to here and the caller's transaction goes on.
            confirmed = self.confirm_order_at(so, so.confirmed_date)
        except (ValidationError, PeriodClosed) as e:
            logger.warning(f"Could not confirm order {so.pk}, left pending: {e}")
            return so
        if sent_status != SalesOrder.OrderStatus.CONFIRMED:
            confirmed.status = sent_status
            confirmed.save(update_fields=["status", "udate"])
        return confirmed

    @transaction.atomic
    def update_sales_order(self, so: SalesOrder, data: dict) -> SalesOrder:
        """Update SO fields. If status changes, validate transition and call appropriate handler."""
        new_status = data.get("status")
        if new_status in (SalesOrder.OrderStatus.CONFIRMED, SalesOrder.OrderStatus.CANCELLED):
            lock_company_entities(so.company)  # must precede the order lock
        so = SalesOrder.objects.select_for_update().get(pk=so.pk)

        if new_status and new_status != so.status:
            self._validate_transition(so.status, new_status)

            if new_status == SalesOrder.OrderStatus.CONFIRMED:
                return self.confirm_order_at(so)
            elif new_status == SalesOrder.OrderStatus.CANCELLED:
                return self.cancel_order_at(so)
            elif new_status == SalesOrder.OrderStatus.SHIPPING:
                so.status = SalesOrder.OrderStatus.SHIPPING
                so.shipped_date = data.get("shipped_date") or timezone.now()
                so.courier_name = data.get("courier_name", so.courier_name)
                so.tracking_number = data.get("tracking_number", so.tracking_number)
                so.save()
                return so
            elif new_status == SalesOrder.OrderStatus.DELIVERED:
                so.status = SalesOrder.OrderStatus.DELIVERED
                so.delivered_date = data.get("delivered_date") or timezone.now()
                so.save()
                return so
            elif new_status == SalesOrder.OrderStatus.COMPLETED:
                if so.sales_channel.platform == "MANUAL":
                    raise ValidationError({"status": "Record payment to complete a manual order."})
                so.status = SalesOrder.OrderStatus.COMPLETED
                so.completed_date = data.get("completed_date") or timezone.now()
                so.save()

                # Create AccountsReceivable when SO moves to COMPLETED
                from apps.finance.services.accounts_payable_service import AccountsPayableService

                AccountsPayableService().create_receivable_from_so(so)

                return so
            elif new_status == SalesOrder.OrderStatus.RETURNED:
                so.status = SalesOrder.OrderStatus.RETURNED
                so.save()
                return so

        # Regular field update (no status change)
        update_fields = ["udate"]
        for attr, value in data.items():
            if attr not in ("id", "status", "items"):
                setattr(so, attr, value)
                update_fields.append(attr)
        so.save(update_fields=update_fields)
        return so

    def _validate_transition(self, current_status: str, new_status: str) -> None:
        allowed = self.STATUS_TRANSITIONS.get(current_status, [])
        if new_status not in allowed:
            raise ValidationError(
                {
                    "status": f"Cannot transition from {current_status} to {new_status}. "
                    f"Allowed transitions: {', '.join(allowed) if allowed else 'none'}"
                }
            )

    @transaction.atomic
    def confirm_order_at(self, so: SalesOrder, occurred_at: datetime | None = None) -> SalesOrder:
        """User-facing confirm: validates the date and the sellers' months."""
        so = self._lock_for_action(so, SalesOrder.OrderStatus.CONFIRMED)
        sellers = so.items.values_list("business_entity_id", flat=True)
        moment = _action_moment(so.company, occurred_at, sellers, order_date=so.order_date)
        return self.confirm_order(so, moment)

    @transaction.atomic
    def cancel_order_at(self, so: SalesOrder, occurred_at: datetime | None = None) -> SalesOrder:
        """User-facing cancel: validates the date and the sellers' months."""
        so = self._lock_for_action(so, SalesOrder.OrderStatus.CANCELLED)
        sellers = so.items.values_list("business_entity_id", flat=True)
        moment = _action_moment(so.company, occurred_at, sellers, so.confirmed_date)
        return self.cancel_order(so, moment)

    def _lock_for_action(self, so: SalesOrder, new_status: str) -> SalesOrder:
        lock_company_entities(so.company)
        so = SalesOrder.objects.select_for_update().get(pk=so.pk)
        self._validate_transition(so.status, new_status)
        return so

    @transaction.atomic
    def confirm_order(self, so: SalesOrder, occurred_at: datetime | None = None) -> SalesOrder:
        """
        PENDING → CONFIRMED
        Deducts stock, consumes FIFO COGS, creates stock movements.
        """
        # Lock the row for update, then refresh the passed-in object
        SalesOrder.objects.select_for_update().get(id=so.id)
        so.refresh_from_db()
        self._validate_transition(so.status, SalesOrder.OrderStatus.CONFIRMED)

        items = list(
            so.items.select_related("product_variant__product", "product_variant__mirror_of").all()
        )
        if not items:
            raise ValidationError({"items": "Cannot confirm an order with no items."})

        # A mirror and its source share one stock row, so quantities are checked together.
        required: Counter[str] = Counter()
        for item in items:
            if item.product_variant.is_stopped_mirror:
                raise ValidationError(
                    f"Selling '{item.product_variant.sku_variant_code}' is stopped: "
                    "it is a stopped mirrored product."
                )
            required[str(item.product_variant.stock_variant.pk)] += item.quantity

        # Lock and check stock
        pvw_map = {
            str(getattr(pvw, "product_variant_id")): pvw
            for pvw in ProductVariantWarehouse.objects.select_for_update()
            .filter(warehouse_id=so.warehouse.pk, product_variant_id__in=list(required))
            .order_by("pk")
        }

        for item in items:
            stock_id = str(item.product_variant.stock_variant.pk)
            pvw = pvw_map.get(stock_id)
            if not pvw:
                raise ValidationError(
                    f"No stock record found for variant {item.product_variant.pk} "
                    f"in warehouse {so.warehouse.pk}."
                )
            if pvw.available_qty < required[stock_id]:
                raise ValidationError(
                    f"Insufficient stock for variant {item.product_variant.name}. "
                    f"Available: {pvw.available_qty}, Required: {required[stock_id]}."
                )

        cogs_service = CogsConsumptionService()
        occurred_at = occurred_at or timezone.now()

        for item in items:
            # Consume FIFO COGS
            cogs_service.consume_fifo(item, so.warehouse.pk, occurred_at)

            # Deduct stock
            stock_id = item.product_variant.stock_variant.pk
            pvw = pvw_map[str(stock_id)]
            pvw.physical_qty -= item.quantity
            pvw.save(update_fields=["physical_qty", "udate"])

            # Update variant total
            variant = ProductVariant.objects.select_for_update().get(id=stock_id)
            variant.total_available_qty -= item.quantity
            variant.save(update_fields=["total_available_qty", "udate"])

            # Create stock movement
            StockMovement.objects.create(
                product_variant_id=stock_id,
                warehouse_id=so.warehouse.pk,
                company_id=so.company.pk,
                quantity=item.quantity,
                movement_type=StockMovement.MovementType.OUTBOUND,
                balance_before=variant.total_available_qty + item.quantity,
                balance_after=variant.total_available_qty,
                reference_number=so.order_number,
                note=f"Sales order {so.order_number} confirmed",
                occurred_at=occurred_at,
            )

        so.status = SalesOrder.OrderStatus.CONFIRMED
        so.confirmed_date = occurred_at
        so.save(update_fields=["status", "confirmed_date", "udate"])

        self._recalculate_totals(so)
        return so

    @transaction.atomic
    def cancel_order(self, so: SalesOrder, occurred_at: datetime | None = None) -> SalesOrder:
        """
        PENDING/CONFIRMED → CANCELLED
        If CONFIRMED: reverse stock deduction + reverse COGS consumption.
        """
        so = SalesOrder.objects.select_for_update().get(id=so.id)
        occurred_at = occurred_at or timezone.now()
        self._validate_transition(so.status, SalesOrder.OrderStatus.CANCELLED)

        if so.status == SalesOrder.OrderStatus.CONFIRMED:
            items = list(so.items.select_related("product_variant__mirror_of").all())
            cogs_service = CogsConsumptionService()

            if so.confirmed_date and any(item.business_entity for item in items):
                so.cancellation_cogs = [
                    {
                        "item_id": str(item_id),
                        "layer_id": str(layer_id),
                        "quantity": quantity,
                        "total_cost": str(total_cost),
                    }
                    for item_id, layer_id, quantity, total_cost in SalesOrderCogsDetail.objects.filter(
                        sales_order_item__sales_order=so
                    )
                    .order_by("sales_order_item_id", "product_cogs_id", "pk")
                    .values_list(
                        "sales_order_item_id", "product_cogs_id", "quantity_consumed", "total_cogs"
                    )
                ]
                so.cancelled_date = occurred_at

            for item in items:
                # Reverse COGS
                cogs_service.reverse_fifo(item, occurred_at)

                # Restore stock in warehouse
                stock_id = item.product_variant.stock_variant.pk
                pvw = ProductVariantWarehouse.objects.select_for_update().get(
                    warehouse_id=so.warehouse.pk,
                    product_variant_id=stock_id,
                )
                pvw.physical_qty += item.quantity
                pvw.save(update_fields=["physical_qty", "udate"])

                # Restore variant total
                variant = ProductVariant.objects.select_for_update().get(id=stock_id)
                variant.total_available_qty += item.quantity
                variant.save(update_fields=["total_available_qty", "udate"])

                # Create return stock movement
                StockMovement.objects.create(
                    product_variant_id=stock_id,
                    warehouse_id=so.warehouse.pk,
                    company_id=so.company.pk,
                    quantity=item.quantity,
                    movement_type=StockMovement.MovementType.RETURN,
                    balance_before=variant.total_available_qty - item.quantity,
                    balance_after=variant.total_available_qty,
                    reference_number=so.order_number,
                    note=f"Sales order {so.order_number} cancelled - stock restored",
                    occurred_at=occurred_at,
                )

        so.status = SalesOrder.OrderStatus.CANCELLED
        so.save(update_fields=["status", "cancelled_date", "cancellation_cogs", "udate"])

        self._recalculate_totals(so)
        return so

    def _recalculate_totals(self, so: SalesOrder) -> None:
        """Recalculate SO totals from items."""
        items = so.items.all()

        subtotal = Decimal("0")
        total_discount = Decimal("0")
        total_marketplace_fee = Decimal("0")
        total_cogs = Decimal("0")

        for item in items:
            subtotal += item.selling_price * item.quantity
            total_discount += item.discount_amount
            total_marketplace_fee += item.total_marketplace_fee
            total_cogs += item.actual_cogs_total

        so.subtotal = subtotal
        so.total_discount = total_discount
        so.total_marketplace_fee = total_marketplace_fee
        so.total_cogs = total_cogs
        so.net_revenue = subtotal - total_discount - total_marketplace_fee - so.shipping_fee_seller
        so.gross_profit = so.net_revenue - total_cogs
        so.save(
            update_fields=[
                "subtotal",
                "total_discount",
                "total_marketplace_fee",
                "total_cogs",
                "net_revenue",
                "gross_profit",
                "udate",
            ]
        )


class SalesReturnService:
    @transaction.atomic
    def correct_refund_date(self, sales_return: SalesReturn, refund_date: datetime) -> SalesReturn:
        sales_return = SalesReturn.objects.select_related(
            "sales_order__sales_channel__business_entity"
        ).get(pk=sales_return.pk)
        channel = sales_return.sales_order.sales_channel
        entity_ids = list(
            sales_return.sales_order.items.filter(company=sales_return.company)
            .exclude(business_entity_id=None)
            .values_list("business_entity_id", flat=True)
            .distinct()
        )
        if len(entity_ids) > 1:
            raise ValidationError("Imported return has multiple business entities.")
        if not entity_ids and (
            channel is None
            or channel.company != sales_return.company
            or channel.business_entity.company != sales_return.company
        ):
            raise ValidationError("Imported return has an invalid sales channel or entity.")
        entity = (
            BusinessEntity.objects.select_for_update()
            .filter(
                pk=entity_ids[0] if entity_ids else channel.business_entity.pk if channel else None,
                company=sales_return.company,
            )
            .first()
        )
        if entity is None:
            raise ValidationError("Imported return has an invalid business entity.")
        sales_return = SalesReturn.objects.select_for_update().get(pk=sales_return.pk)
        if sales_return.refund_date is None:
            raise ValidationError("Return has no imported refund date.")
        assert_period_open(entity, sales_return.refund_date)
        assert_period_open(entity, refund_date)
        sales_return.refund_date = refund_date
        sales_return.save(update_fields=["refund_date", "udate"])
        return sales_return

    @transaction.atomic
    def create_return(self, sales_order: SalesOrder, data: dict) -> SalesReturn:
        """Create return + items. Validates qty doesn't exceed original - already returned."""
        items_data = data.pop("items", [])

        sales_return = SalesReturn.objects.create(
            sales_order=sales_order,
            company_id=sales_order.company.pk,
            **data,
        )

        # Get already returned quantities per sales_order_item
        existing_returns = {}
        for ri in SalesReturnItem.objects.filter(
            sales_return__sales_order=sales_order,
            sales_return__status__in=[
                SalesReturn.ReturnStatus.REQUESTED,
                SalesReturn.ReturnStatus.APPROVED,
                SalesReturn.ReturnStatus.RECEIVED,
            ],
        ).exclude(sales_return=sales_return):
            key = str(ri.sales_order_item.pk)
            existing_returns[key] = existing_returns.get(key, 0) + ri.quantity

        return_items = []
        for item_data in items_data:
            sales_order_item_id = item_data["sales_order_item_id"]
            so_item = SalesOrderItem.objects.get(id=sales_order_item_id)
            return_qty = item_data["quantity"]

            already_returned = existing_returns.get(str(sales_order_item_id), 0)
            max_returnable = so_item.quantity - already_returned

            if return_qty > max_returnable:
                raise ValidationError(
                    f"Return quantity ({return_qty}) exceeds maximum returnable "
                    f"({max_returnable}) for item {sales_order_item_id}."
                )

            return_items.append(
                SalesReturnItem(
                    sales_return=sales_return,
                    sales_order_item=so_item,
                    product_variant_id=so_item.product_variant.pk,
                    company_id=sales_order.company.pk,
                    quantity=return_qty,
                )
            )

        SalesReturnItem.objects.bulk_create(return_items, batch_size=100)
        return sales_return

    @transaction.atomic
    def receive_return(
        self, sales_return: SalesReturn, occurred_at: datetime | None = None
    ) -> SalesReturn:
        """
        → RECEIVED
        Restores stock, partially reverses COGS, creates stock movements.
        """
        lock_company_entities(sales_return.company)
        sales_return = SalesReturn.objects.select_for_update().get(pk=sales_return.pk)
        if sales_return.status == SalesReturn.ReturnStatus.RECEIVED:
            raise ValidationError("This return has already been received.")
        if sales_return.status != SalesReturn.ReturnStatus.APPROVED:
            raise ValidationError(
                f"Return must be APPROVED before receiving. Current status: {sales_return.status}"
            )

        so = sales_return.sales_order
        return_items = list(
            sales_return.items.select_related(
                "company",
                "sales_order_item__company",
                "sales_order_item__sales_order",
                "sales_order_item__business_entity",
                "product_variant__mirror_of",
            ).all()
        )

        seller_ids = {
            item.sales_order_item.business_entity.pk
            if item.sales_order_item.business_entity
            else None
            for item in return_items
        }
        sales_return.status = SalesReturn.ReturnStatus.RECEIVED
        sales_return.return_date = _action_moment(
            sales_return.company,
            occurred_at,
            seller_ids,
            so.confirmed_date,
        )

        cogs_service = CogsConsumptionService()

        if sales_return.refund_date is not None:
            if len(seller_ids) != 1 or None in seller_ids:
                raise ValidationError("Imported return item has no valid business entity.")
            if not BusinessEntity.objects.filter(
                pk__in=seller_ids, company=sales_return.company
            ).exists():
                raise ValidationError("Imported return item has no valid business entity.")
            if any(
                item.company != sales_return.company
                or item.sales_order_item.company != sales_return.company
                or item.sales_order_item.sales_order != so
                for item in return_items
            ):
                raise ValidationError(
                    "Imported return item belongs to a different company or order."
                )
            consumed = dict(
                SalesOrderCogsDetail.objects.filter(
                    sales_order_item_id__in=[item.sales_order_item.pk for item in return_items]
                )
                .values_list("sales_order_item_id")
                .annotate(total=Sum("quantity_consumed"))
            )
            for return_item in return_items:
                item_id = return_item.sales_order_item.pk
                consumed[item_id] = consumed.get(item_id, 0) - return_item.quantity
                if consumed[item_id] < 0:
                    raise ValidationError("Imported return has insufficient consumed FIFO stock.")

        for return_item in return_items:
            # Partial COGS reversal
            reversed_cogs = cogs_service.partial_reverse_fifo(
                return_item.sales_order_item, return_item.quantity, sales_return.return_date
            )
            return_item.reversed_cogs_total = reversed_cogs
            return_item.save(update_fields=["reversed_cogs_total", "udate"])

            # Restore warehouse stock
            stock_id = return_item.product_variant.stock_variant.pk
            pvw = ProductVariantWarehouse.objects.select_for_update().get(
                warehouse_id=so.warehouse.pk,
                product_variant_id=stock_id,
            )
            pvw.physical_qty += return_item.quantity
            pvw.save(update_fields=["physical_qty", "udate"])

            # Restore variant total
            variant = ProductVariant.objects.select_for_update().get(id=stock_id)
            variant.total_available_qty += return_item.quantity
            variant.save(update_fields=["total_available_qty", "udate"])

            # Create stock movement
            StockMovement.objects.create(
                product_variant_id=stock_id,
                warehouse_id=so.warehouse.pk,
                company_id=so.company.pk,
                quantity=return_item.quantity,
                movement_type=StockMovement.MovementType.RETURN,
                balance_before=variant.total_available_qty - return_item.quantity,
                balance_after=variant.total_available_qty,
                reference_number=so.order_number,
                note=f"Sales return {sales_return.return_number} received",
                occurred_at=sales_return.return_date,
            )

        sales_return.save(update_fields=["status", "return_date", "udate"])

        # Recalculate SO totals
        SalesOrderService()._recalculate_totals(so)

        # Update AR expected_amount after return
        so.refresh_from_db()
        if sales_return.refund_date is None:
            try:
                ar = so.receivable
                # Calculate total refund from this return's items
                total_refund = sum(
                    (ri.quantity * ri.sales_order_item.selling_price for ri in return_items),
                    Decimal("0"),
                )
                ar.expected_amount -= total_refund
                ar.save(update_fields=["expected_amount", "udate"])
            except Exception:
                pass  # AR may not exist

        return sales_return
