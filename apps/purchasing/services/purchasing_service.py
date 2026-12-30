import logging
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone
from django_ulid.models import ULIDField

from apps.catalog.models import ProductVariant
from apps.catalog.selectors import check_purchase_variants
from apps.finance.models import PaymentRecord, PurchaseOrderFinanceAction
from apps.finance.services.period_service import (
    COMPANY_TZ,
    action_time,
    assert_periods_open,
    day_start,
    lock_company_entities,
)
from apps.finance.services.purchase_order_finance_service import lock_open_purchase_order_period
from apps.inventory.models import ProductCogs, ProductVariantWarehouse, Warehouse
from apps.inventory.services.inventory_service import InventoryService
from apps.marketplace.models import BusinessEntity
from apps.marketplace.selectors import ENTITY_SWITCHED_OFF_MESSAGE, is_switched_off_choice
from apps.purchasing.models import PurchaseOrder, PurchaseOrderDetail
from apps.purchasing.services.short_receipt_service import (
    ReceiptResolution,
    completion_decisions,
    post_completion_entries,
)
from core.models import Company

if TYPE_CHECKING:
    from django.contrib.auth.models import User

logger = logging.getLogger(__name__)


class PurchaseOrderService:
    """
    Service for Purchase Order operations.
    Handles creation, updates, and inventory-related logic.
    """

    def _trigger_shopee_sync_batch(self, variant_ids: list[str], company_id: str) -> None:
        from apps.marketplace.models import MarketplaceConnection
        from apps.marketplace.shopee.stock_sync import ShopeeStockSyncService

        connections = MarketplaceConnection.objects.filter(
            platform="SHOPEE",
            is_active=True,
            company_id=company_id,
        ).select_related("shopee_shop")

        if not connections.exists():
            return

        # Mirrors sell from the received variants' stock, so their listings change too.
        mirror_ids = ProductVariant.objects.filter(
            company_id=company_id, mirror_of_id__in=variant_ids
        ).values_list("id", flat=True)
        variant_ids = [*variant_ids, *map(str, mirror_ids)]

        service = ShopeeStockSyncService()
        for connection in connections:
            if not connection.shopee_shop:
                continue
            try:
                service.sync_batch(variant_ids, connection.shopee_shop)
            except Exception:
                logger.warning(
                    "Shopee sync_batch trigger failed for shop %s",
                    connection.shopee_shop.shop_id,
                    exc_info=True,
                )

    def _ensure_product_supplier_links(self, po: "PurchaseOrder", variant_ids: list[str]) -> None:
        """Silently create ProductSupplier records for products not yet linked to PO's supplier."""
        if not po.supplier or not variant_ids:
            return
        try:
            from apps.purchasing.models import ProductSupplier

            raw_pairs = list(
                ProductVariant.objects.filter(id__in=variant_ids).values_list("id", "product_id")
            )
            product_ids = list({str(pid) for _, pid in raw_pairs})
            if not product_ids:
                return

            existing_product_ids = set(
                str(pid)
                for pid in ProductSupplier.objects.filter(
                    product_id__in=product_ids,
                    supplier=po.supplier,
                ).values_list("product_id", flat=True)
            )

            missing_ids = [pid for pid in product_ids if pid not in existing_product_ids]
            if missing_ids:
                ProductSupplier.objects.bulk_create(
                    [
                        ProductSupplier(
                            product_id=pid,
                            supplier=po.supplier,
                            company=po.company,
                        )
                        for pid in missing_ids
                    ],
                    ignore_conflicts=True,
                )
        except Exception:
            logger.exception("Failed to auto-link product-supplier for PO %s", po.id)

    @transaction.atomic
    def _snapshot_sales_metrics_at_ordered(self, po: PurchaseOrder) -> None:
        """Capture avg_sales (7d+30d), stock_on_hand, incoming_qty snapshots on each detail."""
        details = list(po.order_details.filter(product_variant__isnull=False))
        if not details:
            return

        variant_ids = [str(d.product_variant.id) for d in details]  # type: ignore[union-attr]

        # Avg sales
        avg7_list = InventoryService().get_avg_sales_per_day(
            variant_ids=variant_ids, days=7, company_id=str(po.company.pk)
        )
        avg30_list = InventoryService().get_avg_sales_per_day(
            variant_ids=variant_ids, days=30, company_id=str(po.company.pk)
        )
        avg7_map: dict[str, float] = {r["variant_id"]: r["avg_sales_per_day"] for r in avg7_list}
        avg30_map: dict[str, float] = {r["variant_id"]: r["avg_sales_per_day"] for r in avg30_list}

        # SOH — sum physical_qty across all warehouses
        soh_map: dict[str, int] = {}
        for pvw in ProductVariantWarehouse.objects.filter(
            product_variant_id__in=variant_ids
        ).values("product_variant_id", "physical_qty"):
            vid = str(pvw["product_variant_id"])
            soh_map[vid] = soh_map.get(vid, 0) + (pvw["physical_qty"] or 0)

        # Incoming — remaining qty from OTHER open POs (ORDERED+SHIPPED), excluding this PO
        incoming_map: dict[str, int] = {}
        for row in (
            PurchaseOrderDetail.objects.filter(
                purchase_order__status__in=[
                    PurchaseOrder.POStatus.ORDERED,
                    PurchaseOrder.POStatus.SHIPPED,
                ],
                product_variant_id__in=variant_ids,
            )
            .exclude(purchase_order=po)
            .values("product_variant_id", "ordered_qty", "received_qty")
        ):
            vid = str(row["product_variant_id"])
            gap = max(0, (row["ordered_qty"] or 0) - (row["received_qty"] or 0))
            incoming_map[vid] = incoming_map.get(vid, 0) + gap

        # Write snapshots
        for detail in details:
            vid = str(detail.product_variant.id)  # type: ignore[union-attr]
            detail.avg_sales = avg30_map.get(vid, 0.0)
            detail.avg_sales_7d = avg7_map.get(vid, 0.0)
            detail.stock_on_hand = soh_map.get(vid, 0)
            detail.incoming_qty = incoming_map.get(vid, 0)

        PurchaseOrderDetail.objects.bulk_update(
            details, ["avg_sales", "avg_sales_7d", "stock_on_hand", "incoming_qty"]
        )

    @transaction.atomic
    def create_purchase_order(self, data: dict) -> PurchaseOrder:
        """Create a Purchase Order with nested order details."""
        details_data = data.pop("order_details", [])
        warehouse_id = data.pop("warehouse_id")
        company_id = data.pop("company_id")

        company = Company.objects.get(id=company_id)
        warehouse = Warehouse.objects.filter(id=warehouse_id, company=company).first()
        if warehouse is None:
            raise ValidationError({"warehouse_id": "Warehouse does not belong to this company."})
        self._validate_order_variants(company, details_data)
        buying_entity = self.resolve_buying_entity(company, data.pop("buying_entity_id", None))
        check_purchase_variants(
            company.pk,
            [d["product_variant_id"] for d in details_data if d.get("product_variant_id")],
            buying_entity.pk if buying_entity else None,
        )

        data.setdefault("status", PurchaseOrder.POStatus.DRAFT)
        po = PurchaseOrder.objects.create(
            warehouse=warehouse, company=company, buying_entity=buying_entity, **data
        )

        if details_data:
            order_details = []
            variant_ids: list[str] = []
            for detail_data in details_data:
                product_variant_id = detail_data.pop("product_variant_id")
                variant_ids.append(str(product_variant_id))
                order_details.append(
                    PurchaseOrderDetail(
                        purchase_order=po,
                        product_variant_id=product_variant_id,
                        company=company,
                        **detail_data,
                    )
                )

            PurchaseOrderDetail.objects.bulk_create(order_details, batch_size=100)
            self._ensure_product_supplier_links(po, variant_ids)
            self._recalculate_item_prices(po)
            self._recalculate_forecast_cbm(po)
            self._recalculate_po_totals(po)

        return po

    @staticmethod
    def resolve_buying_entity(
        company: Company,
        entity_id: str | None,
        stored_id: object = None,
        *,
        ordering: bool = False,
    ) -> BusinessEntity | None:
        options = BusinessEntity.objects.filter(company=company, brand__company=company)
        if entity_id is None:
            active = list(options.filter(is_active=True)[:2])
            if ordering and len(active) > 1:
                raise ValidationError(
                    {"buying_entity_id": "Choose a business entity before ordering."}
                )
            # A company's only entity stays the buyer even when it is switched off.
            choices = active or list(options[:2])
            return choices[0] if len(choices) == 1 else None
        try:
            entity = options.filter(pk=entity_id).first()
        except ValidationError as error:
            raise ValidationError(
                {"buying_entity_id": "Select a company business entity."}
            ) from error
        if entity is None:
            raise ValidationError({"buying_entity_id": "Select a company business entity."})
        if is_switched_off_choice(entity, stored_id):
            raise ValidationError({"buying_entity_id": ENTITY_SWITCHED_OFF_MESSAGE})
        return entity

    @staticmethod
    def _validate_order_variants(company: Company, items: list[dict]) -> None:
        variant_ids = {
            str(item["product_variant_id"]) for item in items if item.get("product_variant_id")
        }
        if variant_ids and ProductVariant.objects.filter(
            company=company, id__in=variant_ids
        ).count() != len(variant_ids):
            raise ValidationError(
                {"order_details": "A product variant does not belong to this company."}
            )

    def check_purchase_order_requirements(
        self,
        po: "PurchaseOrder",
        new_status: str,
        incoming_data: dict | None = None,
    ) -> list[dict[str, str]]:
        """
        Returns all unmet field requirements for a PO status transition.
        Does NOT raise — returns empty list if all requirements are met.

        incoming_data: fields being submitted in the current request (update path).
                       Pass None when only checking the PO's existing state (advance_status path).

        Returns list of {"field", "label", "section", "message"}.
        """
        data = incoming_data or {}
        missing: list[dict[str, str]] = []

        zero_valid_fields = {"exchange_rate", "commission_fee_pct", "delivery_fee"}

        def _present(field: str) -> bool:
            """True if the field has a usable value in incoming_data or on the PO."""
            incoming_val = data.get(field)
            if incoming_val is not None:
                # File fields: treat empty string as absent
                if field in (
                    "purchase_order_invoice_file",
                    "delivery_order_file",
                    "delivery_order_invoice_file",
                ):
                    return bool(incoming_val)
                return True
            po_val = getattr(po, field, None)
            if field in zero_valid_fields:
                return po_val is not None
            return bool(po_val)

        if new_status == PurchaseOrder.POStatus.ORDERED:
            for field, label, section, message in [
                (
                    "currency",
                    "Currency",
                    "Financial Setup",
                    "Currency is required when moving to ORDERED.",
                ),
                (
                    "exchange_rate",
                    "Exchange Rate",
                    "Financial Setup",
                    "Exchange rate is required when moving to ORDERED.",
                ),
                (
                    "purchase_order_invoice_file",
                    "PO Invoice File",
                    "Attachments",
                    "PO invoice file is required when moving to ORDERED.",
                ),
                (
                    "invoice_number",
                    "Invoice Number",
                    "Logistics & Dates",
                    "Invoice number is required when moving to ORDERED.",
                ),
                (
                    "invoice_date",
                    "Invoice Date",
                    "Logistics & Dates",
                    "Invoice date is required when moving to ORDERED.",
                ),
                (
                    "commission_fee_pct",
                    "Commission %",
                    "Financial Setup",
                    "Commission % is required when moving to ORDERED.",
                ),
                (
                    "forwarder_name",
                    "Forwarder",
                    "General",
                    "Forwarder name is required when moving to ORDERED.",
                ),
                (
                    "supplier_name",
                    "Supplier",
                    "General",
                    "Supplier name is required when moving to ORDERED.",
                ),
                (
                    "shop_services",
                    "Jasa Belanja",
                    "General",
                    "Jasa belanja is required when moving to ORDERED.",
                ),
                (
                    "delivery_fee",
                    "Delivery Fee (RMB)",
                    "Financial Setup",
                    "Delivery fee is required when moving to ORDERED. Can be 0.",
                ),
            ]:
                if not _present(field):
                    missing.append(
                        {"field": field, "label": label, "section": section, "message": message}
                    )

            # Order details: need at least one existing or incoming
            has_incoming_details = bool(data.get("order_details"))
            has_existing_details = (
                po.order_details.exists() if hasattr(po, "order_details") else False
            )
            if not has_incoming_details and not has_existing_details:
                missing.append(
                    {
                        "field": "order_details",
                        "label": "Order Items",
                        "section": "Order Items",
                        "message": "At least one order item is required when moving to ORDERED.",
                    }
                )

        elif new_status == PurchaseOrder.POStatus.SHIPPED:
            for field, label, section, message in [
                (
                    "delivery_order_number",
                    "Delivery Order No.",
                    "Logistics & Dates",
                    "Delivery order number is required when moving to SHIPPED.",
                ),
                (
                    "delivery_order_file",
                    "Delivery Order File",
                    "Attachments",
                    "Delivery order file is required when moving to SHIPPED.",
                ),
                (
                    "shipping_fee_per_cbm",
                    "Shipping Fee / CBM",
                    "Financial Setup",
                    "Shipping fee per CBM is required when moving to SHIPPED.",
                ),
                ("cbm", "CBM", "Logistics & Dates", "CBM is required when moving to SHIPPED."),
                (
                    "weight",
                    "Weight (kg)",
                    "Logistics & Dates",
                    "Weight is required when moving to SHIPPED.",
                ),
            ]:
                if not _present(field):
                    missing.append(
                        {"field": field, "label": label, "section": section, "message": message}
                    )

        elif new_status == PurchaseOrder.POStatus.DELIVERED:
            if not _present("delivery_order_invoice_file"):
                missing.append(
                    {
                        "field": "delivery_order_invoice_file",
                        "label": "DO Invoice File",
                        "section": "Attachments",
                        "message": "Delivery order invoice file is required when moving to DELIVERED.",
                    }
                )

        return missing

    def get_transition_warnings(
        self,
        po: "PurchaseOrder",
        new_status: str,
    ) -> list[dict[str, object]]:
        """
        Returns soft warnings for a status transition.
        Warnings do not block the transition — they ask the user to confirm.
        """
        warnings: list[dict[str, object]] = []

        if new_status == PurchaseOrder.POStatus.COMPLETED:
            partial_items = []
            for detail in po.order_details.select_related("product_variant").all():
                if detail.product_variant_id is None:  # type: ignore[attr-defined]
                    continue
                received = detail.received_qty or 0
                if received < detail.ordered_qty:
                    partial_items.append(
                        {
                            "name": detail.product_variant.name,  # type: ignore[union-attr]
                            "ordered_qty": detail.ordered_qty,
                            "received_qty": received,
                        }
                    )
            if partial_items:
                warnings.append(
                    {
                        "type": "partial_receipt",
                        "message": f"{len(partial_items)} item(s) have received qty less than ordered qty.",
                        "items": partial_items,
                    }
                )

        return warnings

    @staticmethod
    def _receipt_date(value: str | date | None) -> date | None:
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
            except ValueError as error:
                raise ValidationError({"order_details": "Enter a valid received date."}) from error
        return value.date() if isinstance(value, datetime) else value

    def _build_delivery_inventory_data(
        self,
        items: list[dict],
        existing_details_map: dict,
        po: PurchaseOrder,
        delivery_date: date,
        has_discount: bool,
        buyer_ids: list[Any],
    ) -> list[dict]:
        """Build receipt changes from the persisted processed quantity of each PO detail."""
        inventory_data: list[dict] = []
        added_on: set[date] = set()
        for item in items:
            detail = existing_details_map.get(str(item.get("id")))
            if not detail or detail.product_variant_id is None:
                continue
            received_qty = item.get("received_qty", detail.received_qty)
            if received_qty == detail.updated_qty:
                if detail.received_date is None and "received_qty" in item:
                    # Older receipts keep their FIFO date even if a retry supplies new metadata.
                    item.pop("received_date", None)
                if (
                    "received_date" in item
                    and self._receipt_date(item["received_date"]) != detail.received_date
                ):
                    raise ValidationError(
                        {"order_details": "Add a receipt before changing the received date."}
                    )
                continue
            item["received_qty"] = received_qty
            received_date = self._receipt_date(item.get("received_date") or delivery_date)
            assert received_date is not None
            if received_qty > detail.updated_qty:
                added_on.add(received_date)
                item["received_date"] = received_date
            else:
                item.pop("received_date", None)
            inventory_data.append(
                {
                    "product_variant_id": str(detail.product_variant_id),
                    "purchase_order_detail": detail,
                    "ordered_qty": detail.ordered_qty,
                    "received_qty": received_qty,
                    "updated_qty": detail.updated_qty,
                    "received_date": received_date,
                    "unit_price_base": item.get("unit_price_base", detail.unit_price_base),
                    "unit_price_foreign": item.get("unit_price_foreign", detail.unit_price_foreign),
                    "discounted_unit_price_foreign": (
                        item.get(
                            "discounted_unit_price_foreign", detail.discounted_unit_price_foreign
                        )
                        if has_discount
                        else None
                    ),
                    "discounted_total_price_base": (
                        detail.discounted_total_price_base
                        if has_discount and detail.discounted_total_price_base is not None
                        else detail.total_price_base
                    ),
                    "exchange_rate": po.exchange_rate,
                    "note": f"Stock movement for PO {po.purchase_order_number} inbound",
                }
            )
        now = timezone.now()
        assert_periods_open(po.company, buyer_ids, *(day_start(day, now) for day in added_on))
        return inventory_data

    @staticmethod
    def _assert_after_receipts_and_payments(
        po: PurchaseOrder, receipts: list[dict], closing_at: datetime, now: datetime
    ) -> None:
        """A completion cannot be dated before the order's last receipt or payment."""
        days = [
            item["received_date"] for item in receipts if item["received_qty"] > item["updated_qty"]
        ]
        days.append(po.order_details.aggregate(last=Max("received_date"))["last"])
        # Payments with a finance action are compared by the action's exact time.
        days.append(
            PaymentRecord.objects.filter(
                company=po.company,
                accounts_payable__purchase_order=po,
                finance_action__isnull=True,
            ).aggregate(last=Max("payment_date"))["last"]
        )
        # A line keeps only one received date; each added receipt has its own cost layer.
        days.append(
            ProductCogs.objects.filter(InventoryService.po_layers_q(po)).aggregate(
                last=Max("transaction_date")
            )["last"]
        )
        moments = [day_start(day, now) for day in days if day]
        paid_at = PurchaseOrderFinanceAction.objects.filter(
            company=po.company,
            purchase_order=po,
            kind__in=[
                PurchaseOrderFinanceAction.Kind.GOODS_PAYMENT,
                PurchaseOrderFinanceAction.Kind.FREIGHT_PAYMENT,
            ],
        ).aggregate(last=Max("occurred_at"))["last"]
        if paid_at:
            moments.append(min(paid_at, now))
        if moments and closing_at < max(moments):
            raise ValidationError(
                {"occurred_at": "Date cannot be before the order's last receipt or payment."}
            )

    @transaction.atomic
    def update_purchase_order(
        self, po: PurchaseOrder, data: dict, changed_by: "User | None" = None
    ) -> PurchaseOrder:
        """Update a Purchase Order and its details.

        Validations are handled by PurchaseOrderUpdateSerializer before this method is called.
        File compression is handled in the serializer's validate_<field> methods.
        """
        po.refresh_from_db(
            from_queryset=PurchaseOrder.objects.filter(company=po.company).select_for_update()
        )
        old_status = po.status
        if "supplier" in data and data["supplier"] != po.supplier:
            if PaymentRecord.objects.filter(
                company=po.company, accounts_payable__purchase_order=po
            ).exists():
                raise ValidationError({"supplier_id": "Supplier is locked after a payment."})
        new_status: str | None = data.get("status")
        new_has_discount = data.get("has_discount")
        ordering = old_status == PurchaseOrder.POStatus.DRAFT and new_status == (
            PurchaseOrder.POStatus.ORDERED
        )
        stored_buyer = getattr(po, "buying_entity_id")
        if "buying_entity_id" in data:
            requested_buyer = data.pop("buying_entity_id")
            if old_status == PurchaseOrder.POStatus.DRAFT:
                data["buying_entity"] = (
                    self.resolve_buying_entity(
                        po.company, requested_buyer, stored_buyer, ordering=ordering
                    )
                    if requested_buyer is not None or ordering
                    else None
                )
                if (
                    data["buying_entity"] != po.buying_entity
                    and PurchaseOrderFinanceAction.objects.filter(
                        company=po.company, purchase_order=po
                    ).exists()
                ):
                    raise ValidationError(
                        {"buying_entity_id": "The buying entity is locked after a finance posting."}
                    )
            elif str(requested_buyer) != str(stored_buyer):
                raise ValidationError(
                    {"buying_entity_id": "The buying entity is locked after ordering."}
                )
        elif ordering and stored_buyer is None:
            data["buying_entity"] = self.resolve_buying_entity(po.company, None, ordering=True)
        if "actual_shipping_fee" in data:
            actual_fee_field = PurchaseOrder._meta.get_field("actual_shipping_fee")
            try:
                actual = actual_fee_field.clean(data["actual_shipping_fee"], po)
            except ValidationError as error:
                raise ValidationError({"actual_shipping_fee": error.messages}) from error
            if old_status == PurchaseOrder.POStatus.COMPLETED:
                if actual != po.actual_shipping_fee:
                    raise ValidationError(
                        {"actual_shipping_fee": "Actual freight is locked after completion."}
                    )
                data.pop("actual_shipping_fee")
            elif PurchaseOrder.POStatus.DELIVERED not in (old_status, new_status):
                raise ValidationError(
                    {
                        "actual_shipping_fee": "Record actual freight when receiving or closing the PO."
                    }
                )
            else:
                data["actual_shipping_fee"] = actual
        closing = old_status == PurchaseOrder.POStatus.DELIVERED and new_status == (
            PurchaseOrder.POStatus.COMPLETED
        )
        short_receipts = data.pop("short_receipts", None)
        if short_receipts is not None and not closing:
            raise ValidationError({"short_receipts": "Resolve short receipts at completion."})
        occurred_at = data.pop("occurred_at", None)
        if occurred_at is not None and not closing:
            raise ValidationError({"occurred_at": "A date applies only when completing the PO."})
        receiving = (new_status or old_status) == PurchaseOrder.POStatus.DELIVERED or closing
        warehouse_id = data.get("warehouse_id")
        if warehouse_id and str(warehouse_id) != str(po.warehouse.pk):
            if old_status != PurchaseOrder.POStatus.DRAFT or new_status not in (
                None,
                PurchaseOrder.POStatus.DRAFT,
            ):
                raise ValidationError(
                    {"warehouse_id": "Cannot change the warehouse when ordering or receiving a PO."}
                )
            if not Warehouse.objects.filter(pk=warehouse_id, company=po.company).exists():
                raise ValidationError(
                    {"warehouse_id": "Warehouse does not belong to this company."}
                )

        # Enforce status transitions
        if new_status and new_status != old_status:
            allowed = PurchaseOrder.STATUS_TRANSITIONS.get(old_status, [])
            if new_status not in allowed and new_status != PurchaseOrder.POStatus.CANCELLED:
                raise ValidationError(
                    {
                        "status": f"Cannot transition from {old_status} to {new_status}. Allowed: {allowed}"
                    }
                )

        order_details = data.get("order_details", [])
        self._validate_order_variants(po.company, order_details)
        if receiving:
            detail_ids: set[str] = set()
            for item in order_details:
                if item.get("id"):
                    detail_id = str(ULIDField().to_python(item["id"]))
                    if detail_id in detail_ids:
                        raise ValidationError(
                            {
                                "order_details": "The same order detail cannot appear twice in one receipt."
                            }
                        )
                    item["id"] = detail_id
                    detail_ids.add(detail_id)

        if new_status not in [PurchaseOrder.POStatus.CANCELLED]:
            for detail_data in order_details:
                ordered_qty = detail_data.get("ordered_qty")
                if ordered_qty is not None and ordered_qty < 0:
                    raise ValidationError(
                        {"order_details": f"ordered_qty cannot be negative. Value: {ordered_qty}"}
                    )
                received_qty = detail_data.get("received_qty")
                if received_qty is not None and received_qty < 0:
                    raise ValidationError(
                        {"order_details": f"received_qty cannot be negative. Value: {received_qty}"}
                    )

        existing_details_map = {str(d.id): d for d in po.order_details.all()}
        old_buyer_id = getattr(po, "buying_entity_id")
        old_line_variants = {
            key: getattr(d, "product_variant_id") for key, d in existing_details_map.items()
        }
        if old_status != PurchaseOrder.POStatus.DRAFT:
            for item in order_details:
                detail = existing_details_map.get(str(item.get("id")))
                if detail is None or "product_variant_id" not in item:
                    continue
                variant_id = getattr(detail, "product_variant_id")
                if (
                    variant_id is not None
                    or receiving
                    or old_status == PurchaseOrder.POStatus.COMPLETED
                ) and (str(item["product_variant_id"]) != str(variant_id)):
                    raise ValidationError(
                        {"order_details": "Cannot change the product variant on this PO line."}
                    )
        if old_status == PurchaseOrder.POStatus.COMPLETED:
            for item in order_details:
                detail = existing_details_map.get(str(item.get("id")))
                if detail and item.get("received_qty", detail.received_qty) != detail.received_qty:
                    raise ValidationError(
                        {"order_details": "Cannot change received quantity on a completed PO."}
                    )
                if (
                    detail
                    and self._receipt_date(item.get("received_date", detail.received_date))
                    != detail.received_date
                ):
                    raise ValidationError(
                        {"order_details": "Cannot change the received date on a completed PO."}
                    )

        if old_status not in [PurchaseOrder.POStatus.DRAFT]:
            price_fields = {
                "unit_price_foreign",
                "discounted_unit_price_foreign",
                "unit_price_base",
                "discounted_unit_price_base",
                "total_price_foreign",
                "discounted_total_price_foreign",
                "total_price_base",
                "discounted_total_price_base",
            }
            for detail_data in order_details:
                detail_id = detail_data.get("id")
                if detail_id:
                    existing_detail = existing_details_map.get(detail_id)
                    if existing_detail:
                        for field in price_fields:
                            if detail_data.get(field) is not None:
                                existing_value = getattr(existing_detail, field, None)
                                if existing_value is not None and existing_value != detail_data.get(
                                    field
                                ):
                                    raise ValidationError(
                                        {
                                            "order_details": f"Cannot change {field} when status is {old_status}. Price fields can only be changed in DRAFT status."
                                        }
                                    )

        if (new_status or old_status) in (
            PurchaseOrder.POStatus.DELIVERED,
            PurchaseOrder.POStatus.COMPLETED,
        ):
            for detail_data in order_details:
                detail_id = detail_data.get("id")
                if not detail_id:
                    continue
                existing_detail = existing_details_map.get(detail_id)
                if not existing_detail:
                    continue
                if existing_detail.product_variant_id is None:  # type: ignore[attr-defined]
                    continue

                ordered_qty = detail_data.get("ordered_qty", existing_detail.ordered_qty)
                received_qty = detail_data.get("received_qty", existing_detail.received_qty or 0)
                if received_qty > ordered_qty:
                    remarks = detail_data.get("remarks") or existing_detail.remarks
                    if not remarks:
                        raise ValidationError(
                            {
                                "order_details": f"Remarks is required for {existing_detail.product_variant.name} when received_qty ({received_qty}) exceeds ordered_qty ({ordered_qty})."  # type: ignore[union-attr]
                            }
                        )

                if new_status == PurchaseOrder.POStatus.COMPLETED and received_qty < ordered_qty:
                    remarks = detail_data.get("remarks") or existing_detail.remarks
                    if not remarks:
                        raise ValidationError(
                            {
                                "order_details": f"Remarks is required for {existing_detail.product_variant.name} when moving to COMPLETED status with partial delivery (received_qty: {received_qty}, ordered_qty: {ordered_qty})."  # type: ignore[union-attr]
                            }
                        )

        if new_status == PurchaseOrder.POStatus.CANCELLED:
            if old_status != PurchaseOrder.POStatus.DRAFT:
                raise ValidationError(
                    {
                        "status": f"Cannot cancel PO. Only PO in DRAFT status can be cancelled. Current status: {old_status}"
                    }
                )

        has_discount = data.get("has_discount", po.has_discount)
        decisions = (
            completion_decisions(
                po,
                order_details,
                short_receipts or [],
                has_discount,
                data.get("supplier", po.supplier),
            )
            if closing
            else []
        )
        closing_at = None
        if closing:
            now = timezone.now()
            closing_at = action_time(occurred_at, now)
            if decisions:
                # Full row lock, so it comes before the weaker lock below.
                lock_open_purchase_order_period(po, closing_at)
        inventory_service = InventoryService()
        if receiving:
            # Held before any stock lock, so a month close cannot slip in after the checks.
            buyer_ids = lock_company_entities(po.company, getattr(po, "buying_entity_id"))
            # With decisions, lock_open_purchase_order_period already checked this moment.
            if closing_at is not None and not decisions:
                assert_periods_open(po.company, buyer_ids, closing_at)
            first_delivery = (
                new_status == PurchaseOrder.POStatus.DELIVERED and old_status != new_status
            )
            delivery_date = (
                data.get("delivery_date")
                or (po.delivery_date if first_delivery else None)
                or timezone.localdate(timezone=COMPANY_TZ)
            )
            if first_delivery:
                data["delivery_date"] = delivery_date
                supplied_details = {str(item.get("id")) for item in order_details}
                pending = [
                    {
                        "id": detail_id,
                        "received_qty": detail.received_qty,
                        "received_date": detail.received_date,
                    }
                    for detail_id, detail in existing_details_map.items()
                    if detail_id not in supplied_details
                    and detail.updated_qty != detail.received_qty
                ]
                if pending:
                    order_details = [*order_details, *pending]
                    data["order_details"] = order_details
            receipts = self._build_delivery_inventory_data(
                order_details, existing_details_map, po, delivery_date, has_discount, buyer_ids
            )
            if closing_at is not None:
                self._assert_after_receipts_and_payments(po, receipts, closing_at, now)
            if receipts or closing:
                estimate = Decimal(str(po.shipping_fee or 0))
                if {
                    "shipping_fee_per_cbm",
                    "forecast_shipping_fee_per_cbm",
                    "cbm",
                    "forecast_cbm",
                } & data.keys():
                    rate = data.get("shipping_fee_per_cbm", po.shipping_fee_per_cbm) or data.get(
                        "forecast_shipping_fee_per_cbm", po.forecast_shipping_fee_per_cbm
                    )
                    volume = data.get("cbm", po.cbm) or data.get("forecast_cbm", po.forecast_cbm)
                    estimate = self._calc_shipping_fee(
                        Decimal(str(rate or 0)), Decimal(str(volume or 0))
                    )
                actual = data.get("actual_shipping_fee", po.actual_shipping_fee)
                value_fee_bills = None
                if {
                    "exchange_rate",
                    "delivery_fee",
                    "commission_fee_pct",
                    "has_discount",
                } & data.keys():
                    rate = Decimal(str(data.get("exchange_rate", po.exchange_rate) or 0))
                    delivery_fee = Decimal(str(data.get("delivery_fee", po.delivery_fee) or 0))
                    commission_pct = Decimal(
                        str(data.get("commission_fee_pct", po.commission_fee_pct) or 0)
                    )
                    total_foreign = sum(
                        (
                            detail.discounted_total_price_foreign
                            if has_discount and detail.discounted_total_price_foreign is not None
                            else detail.total_price_foreign or Decimal(0)
                            for detail in existing_details_map.values()
                        ),
                        Decimal(0),
                    )
                    value_fee_bills = (
                        Decimal(round(delivery_fee * rate)),
                        Decimal(round(commission_pct / Decimal(100) * total_foreign * rate)),
                    )
                if receipts:
                    inventory_service.update_stock_on_po(
                        po, PurchaseOrder.POStatus.DELIVERED, receipts, closing_at
                    )
                inventory_service.update_cogs_on_po(
                    po,
                    PurchaseOrder.POStatus.COMPLETED
                    if closing
                    else PurchaseOrder.POStatus.DELIVERED,
                    receipts,
                    freight_bill=actual if closing and actual is not None else estimate,
                    value_fee_bills=value_fee_bills,
                    has_discount=has_discount,
                    closing_at=closing_at,
                )
            if decisions:
                targets = {
                    str(decision.balance.detail.pk): decision.balance.net_paid
                    for decision in decisions
                    if decision.resolution == ReceiptResolution.SPREAD
                }
                assert closing_at is not None
                adjustments = inventory_service.settle_po_goods_cost(po, targets, closing_at)
                post_completion_entries(po, decisions, adjustments, closing_at)
            if receipts:
                variant_ids = [str(item["product_variant_id"]) for item in receipts]
                company_id = str(po.company.id)
                transaction.on_commit(
                    lambda: self._trigger_shopee_sync_batch(variant_ids, company_id)
                )

        inventory_data = []
        if new_status == PurchaseOrder.POStatus.ORDERED and old_status != new_status:
            for detail in existing_details_map.values():
                if detail.product_variant_id is None:  # type: ignore[attr-defined]
                    continue
                inventory_data.append(
                    {
                        "product_variant_id": detail.product_variant.id,  # type: ignore[union-attr]
                        "ordered_qty": detail.ordered_qty,
                        "note": f"Stock movement for PO {po.purchase_order_number} purchase",
                    }
                )

            # Create AccountsPayable when PO moves to ORDERED
            from apps.finance.services.accounts_payable_service import AccountsPayableService

            AccountsPayableService().create_payable_from_po(po)
            self._snapshot_sales_metrics_at_ordered(po)
        elif closing:
            submitted_qty = {
                str(item["id"]): item["received_qty"]
                for item in order_details
                if item.get("id") and "received_qty" in item
            }
            for detail_id, detail in existing_details_map.items():
                if detail.product_variant_id is None:  # type: ignore[attr-defined]
                    continue
                inventory_data.append(
                    {
                        "product_variant_id": detail.product_variant.id,  # type: ignore[union-attr]
                        "ordered_qty": detail.ordered_qty,
                        "received_qty": submitted_qty.get(detail_id, detail.received_qty),
                        "note": f"Stock movement for PO {po.purchase_order_number} completed",
                    }
                )

        if inventory_data:
            inventory_service.update_stock_on_po(
                po=po,
                new_status=new_status or old_status,
                data=inventory_data,
                occurred_at=closing_at,
            )

        details_data = data.pop("order_details", None)
        # A blank line can still get its variant while SHIPPED; receipts post their own.
        changes_incoming = ordering or (
            old_status in (PurchaseOrder.POStatus.ORDERED, PurchaseOrder.POStatus.SHIPPED)
            and not receiving
        )
        # Ordering counts: the ORDERED posting above used the lines as they were before this save.
        posted_qty = (
            self.ordered_qty_by_variant(po)
            if details_data is not None and changes_incoming
            else None
        )

        if new_status and new_status != old_status:
            from apps.purchasing.models import PurchaseOrderStatusHistory

            PurchaseOrderStatusHistory.objects.create(
                purchase_order=po,
                company=po.company,
                from_status=old_status,
                to_status=new_status,
                changed_by=changed_by,
            )

        updated_fields = ["udate"]
        for attr, value in data.items():
            if attr not in ("id", "_purchase_order"):
                updated_fields.append(attr)
                setattr(po, attr, value)
        po.save(update_fields=updated_fields)

        if details_data is not None:
            self._update_order_details(po, details_data, old_status, new_status or old_status)
        if posted_qty is not None:
            self.post_incoming_change(po, posted_qty)

        # Quantity and price are editable only in DRAFT and ORDERED; later lines are receipts.
        if "exchange_rate" in updated_fields or (
            details_data is not None
            and old_status in (PurchaseOrder.POStatus.DRAFT, PurchaseOrder.POStatus.ORDERED)
        ):
            self._recalculate_item_prices(po)

        if new_has_discount is False:
            po.order_details.update(
                discounted_unit_price_foreign=None,
                discounted_unit_price_base=None,
                discounted_total_price_foreign=None,
                discounted_total_price_base=None,
            )

        self._recalculate_forecast_cbm(po)
        self._recalculate_po_totals(po)

        # Lines already on the order keep working; new, changed or re-bought ones are checked.
        buyer_id = getattr(po, "buying_entity_id")
        check_purchase_variants(
            getattr(po, "company_id"),
            [
                variant_id
                for detail_id, variant_id in PurchaseOrderDetail.objects.filter(
                    purchase_order=po, product_variant__isnull=False
                ).values_list("id", "product_variant_id")
                if str(buyer_id) != str(old_buyer_id)
                or str(old_line_variants.get(str(detail_id))) != str(variant_id)
            ],
            buyer_id,
        )

        return po

    @staticmethod
    def ordered_qty_by_variant(po: PurchaseOrder) -> dict[str, int]:
        rows = (
            PurchaseOrderDetail.objects.filter(purchase_order=po, product_variant__isnull=False)
            .values("product_variant_id")
            .annotate(total=Sum("ordered_qty"))
        )
        return {str(row["product_variant_id"]): row["total"] for row in rows}

    def post_incoming_change(self, po: PurchaseOrder, posted_qty: dict[str, int]) -> None:
        """Move incoming stock by what the order's lines changed since `posted_qty` was read."""
        current_qty = self.ordered_qty_by_variant(po)
        InventoryService().update_stock_on_po(
            po,
            PurchaseOrder.POStatus.ORDERED,
            [
                {
                    "product_variant_id": variant_id,
                    "ordered_qty": current_qty.get(variant_id, 0) - posted_qty.get(variant_id, 0),
                    "note": f"Stock movement for PO {po.purchase_order_number} quantity change",
                }
                for variant_id in sorted(posted_qty.keys() | current_qty.keys())
                if current_qty.get(variant_id, 0) != posted_qty.get(variant_id, 0)
            ],
        )

    def _update_order_details(
        self, po: PurchaseOrder, details_data: list, current_status: str, new_status: str
    ) -> None:
        """Handle order details update/create/delete."""
        ulid_field = ULIDField()

        new_details: list[PurchaseOrderDetail] = []
        update_details: list[PurchaseOrderDetail] = []
        update_fields_set: set = set()
        existing_detail_ids: list = []

        for detail_data in details_data:
            if detail_id := detail_data.get("id"):
                converted_id = ulid_field.to_python(detail_id)
                existing_detail_ids.append(converted_id)

        existing_details_map = {}
        if existing_detail_ids:
            existing_details_map = {
                d.id: d for d in po.order_details.filter(id__in=existing_detail_ids)
            }

        for detail_data in details_data:
            detail_id = detail_data.get("id")
            if detail_id:
                converted_id = ulid_field.to_python(detail_id)
                detail = existing_details_map.get(converted_id)
                if not detail:
                    if current_status == PurchaseOrder.POStatus.DRAFT:
                        pass
                    else:
                        raise ValidationError(f"Detail with id {detail_id} not found")
                else:
                    tracks_receipt = new_status == PurchaseOrder.POStatus.DELIVERED or (
                        current_status == PurchaseOrder.POStatus.DELIVERED
                        and new_status == PurchaseOrder.POStatus.COMPLETED
                    )
                    for attr, value in detail_data.items():
                        if attr == "id":
                            continue
                        if tracks_receipt and attr in ("updated_qty", "received_qty"):
                            continue
                        setattr(detail, attr, value)
                        update_fields_set.add(attr)

                    if tracks_receipt and "received_qty" in detail_data:
                        detail.updated_qty = detail_data["received_qty"]
                        detail.received_qty = detail_data["received_qty"]
                        update_fields_set.update(["updated_qty", "received_qty"])

                    update_details.append(detail)
            else:
                if po.status in [PurchaseOrder.POStatus.DRAFT, PurchaseOrder.POStatus.ORDERED]:
                    product_variant_id = ulid_field.to_python(detail_data.get("product_variant_id"))
                    detail_data_copy = {
                        k: v for k, v in detail_data.items() if k != "product_variant_id"
                    }
                    if po.exchange_rate:
                        exchange_rate = Decimal(str(po.exchange_rate))
                        unit_price_foreign = Decimal(
                            str(detail_data_copy.get("unit_price_foreign") or 0)
                        )
                        disc_foreign = Decimal(
                            str(detail_data_copy.get("discounted_unit_price_foreign") or 0)
                        )
                        if not disc_foreign:
                            disc_foreign = unit_price_foreign
                        ordered_qty = int(detail_data_copy.get("ordered_qty") or 0)
                        detail_data_copy["unit_price_base"] = Decimal(
                            round(unit_price_foreign * exchange_rate)
                        )
                        detail_data_copy["discounted_unit_price_foreign"] = disc_foreign
                        detail_data_copy["discounted_unit_price_base"] = Decimal(
                            round(disc_foreign * exchange_rate)
                        )
                        detail_data_copy["total_price_foreign"] = unit_price_foreign * ordered_qty
                        detail_data_copy["discounted_total_price_foreign"] = (
                            disc_foreign * ordered_qty
                        )
                        detail_data_copy["total_price_base"] = (
                            detail_data_copy["unit_price_base"] * ordered_qty
                        )
                        detail_data_copy["discounted_total_price_base"] = (
                            detail_data_copy["discounted_unit_price_base"] * ordered_qty
                        )
                    detail = PurchaseOrderDetail(
                        purchase_order=po,
                        product_variant_id=product_variant_id,
                        company=po.company,
                        **detail_data_copy,
                    )
                    new_details.append(detail)

        if po.status in [PurchaseOrder.POStatus.DRAFT, PurchaseOrder.POStatus.ORDERED]:
            ids_to_keep = [d.id for d in update_details] + [d.id for d in new_details]
            po.order_details.filter(product_variant__isnull=False).exclude(
                id__in=ids_to_keep
            ).delete()

        if update_details:
            update_fields_list = list(update_fields_set) + ["udate"]
            PurchaseOrderDetail.objects.bulk_update(
                update_details, update_fields_list, batch_size=100
            )

        # Populate supplier_link for new details from ProductSupplier
        if new_details:
            from apps.purchasing.models import ProductSupplier as PS

            real_new_details = [d for d in new_details if d.product_variant_id is not None]  # type: ignore[attr-defined]
            variant_ids = [d.product_variant.id for d in real_new_details]  # type: ignore[union-attr]
            raw_pairs = (
                list(
                    ProductVariant.objects.filter(id__in=variant_ids).values_list(
                        "id", "product_id"
                    )
                )
                if variant_ids
                else []
            )
            variant_product_map: dict[str, str] = {str(vid): str(pid) for vid, pid in raw_pairs}
            product_ids = list(set(variant_product_map.values()))
            link_map: dict[str, str | None] = {}
            if po.supplier and product_ids:
                for row in PS.objects.filter(
                    product_id__in=product_ids,
                    supplier=po.supplier,
                    supplier_link__isnull=False,
                ).values("product_id", "supplier_link"):
                    link_map[str(row["product_id"])] = row["supplier_link"]
                missing = [pid for pid in product_ids if pid not in link_map]
                if missing:
                    for row in PS.objects.filter(
                        product_id__in=missing,
                        supplier_link__isnull=False,
                    ).values("product_id", "supplier_link"):
                        link_map.setdefault(str(row["product_id"]), row["supplier_link"])
            for detail in real_new_details:
                if not detail.supplier_link:
                    product_id = variant_product_map.get(str(detail.product_variant.id))  # type: ignore[union-attr]
                    if product_id:
                        detail.supplier_link = link_map.get(product_id)

        if new_details:
            PurchaseOrderDetail.objects.bulk_create(new_details, batch_size=100)
            new_variant_ids = [
                str(d.product_variant.id)  # type: ignore[union-attr]
                for d in new_details
                if d.product_variant is not None
            ]
            self._ensure_product_supplier_links(po, new_variant_ids)

        if po.status in (PurchaseOrder.POStatus.DRAFT, PurchaseOrder.POStatus.ORDERED):
            all_saved_details = list(po.order_details.all())
            self._sync_variant_prices(po, all_saved_details)

    def _sync_variant_prices(
        self,
        po: PurchaseOrder,
        all_details: list[PurchaseOrderDetail],
    ) -> None:
        """Persist the latest unit price back to each variant for auto-fill."""
        from django.utils import timezone

        now = timezone.now()

        for detail in all_details:
            if detail.product_variant_id is None:  # type: ignore[attr-defined]
                continue
            if not detail.unit_price_foreign:
                continue
            currency = po.currency or ""
            ProductVariant.objects.filter(
                id=detail.product_variant.id,  # type: ignore[union-attr]
            ).filter(Q(price_updated_at__isnull=True) | Q(price_updated_at__lt=now)).update(
                last_unit_price_foreign=detail.unit_price_foreign,
                last_discounted_unit_price_foreign=detail.discounted_unit_price_foreign or None,
                last_currency=currency,
                price_updated_at=now,
            )

    def _recalculate_item_prices(self, po: "PurchaseOrder") -> None:
        """Recalculate all item totals; base prices need the PO's exchange_rate.

        Called on create, on exchange_rate updates, and on DRAFT/ORDERED item edits.
        """
        exchange_rate = Decimal(str(po.exchange_rate)) if po.exchange_rate else None
        details = list(po.order_details.all())
        to_update = []
        for detail in details:
            if detail.unit_price_foreign is None:
                continue
            unit_price_foreign = Decimal(str(detail.unit_price_foreign))
            disc_foreign = Decimal(str(detail.discounted_unit_price_foreign or unit_price_foreign))
            ordered_qty = detail.ordered_qty or 0
            detail.total_price_foreign = unit_price_foreign * ordered_qty
            detail.discounted_total_price_foreign = disc_foreign * ordered_qty
            if exchange_rate is not None:
                detail.unit_price_base = Decimal(round(unit_price_foreign * exchange_rate))
                detail.discounted_unit_price_base = Decimal(round(disc_foreign * exchange_rate))
                detail.total_price_base = detail.unit_price_base * ordered_qty
                detail.discounted_total_price_base = detail.discounted_unit_price_base * ordered_qty
            to_update.append(detail)
        if to_update:
            PurchaseOrderDetail.objects.bulk_update(
                to_update,
                [
                    "unit_price_base",
                    "discounted_unit_price_base",
                    "total_price_foreign",
                    "discounted_total_price_foreign",
                    "total_price_base",
                    "discounted_total_price_base",
                ],
                batch_size=100,
            )

    @staticmethod
    def _calc_shipping_fee(shipping_fee_per_cbm: Decimal, cbm: Decimal) -> Decimal:
        """Tiered freight calculation.

        < 0.1 CBM  : charge as if 0.1 CBM (minimum charge)
        0.1–0.5 CBM: cbm × rate + 100,000 IDR surcharge
        ≥ 0.5 CBM  : cbm × rate
        """
        if cbm <= 0 or shipping_fee_per_cbm <= 0:
            return Decimal("0")
        if cbm < Decimal("0.1"):
            fee = Decimal("0.1") * shipping_fee_per_cbm
        elif cbm < Decimal("0.5"):
            fee = cbm * shipping_fee_per_cbm + Decimal("100000")
        else:
            fee = cbm * shipping_fee_per_cbm
        return Decimal(round(fee))

    def _recalculate_forecast_cbm(self, po: PurchaseOrder) -> None:
        total_cbm = Decimal("0")
        has_dimensions = False
        for detail in po.order_details.all().select_related("product_variant__product"):
            if detail.product_variant_id is None:  # type: ignore[attr-defined]
                continue
            product = detail.product_variant.product  # type: ignore[union-attr]
            if product.length > 0 and product.width > 0 and product.height > 0:
                has_dimensions = True
                volume_m3 = (
                    Decimal(str(product.length))
                    * Decimal(str(product.width))
                    * Decimal(str(product.height))
                    / Decimal("1000000")
                )
                total_cbm += volume_m3 * detail.ordered_qty
        if has_dimensions:
            po.forecast_cbm = round(total_cbm, 6)
            po.save(update_fields=["forecast_cbm", "udate"])

    def _recalculate_po_totals(self, po: PurchaseOrder) -> None:
        """Recalculate PO totals based on order details and fee fields."""
        total_ordered_qty = 0
        total_received_qty = 0
        total_item_amount = Decimal("0")
        total_item_rmb = Decimal("0")

        for detail in po.order_details.all():
            total_ordered_qty += detail.ordered_qty or 0
            total_received_qty += detail.received_qty or 0
            if po.has_discount:
                total_item_amount += (
                    detail.discounted_total_price_base
                    if detail.discounted_total_price_base is not None
                    else (detail.total_price_base or Decimal("0"))
                )
                total_item_rmb += Decimal(
                    str(
                        detail.discounted_total_price_foreign
                        if detail.discounted_total_price_foreign is not None
                        else (detail.total_price_foreign or 0)
                    )
                )
            else:
                total_item_amount += detail.total_price_base or Decimal("0")
                total_item_rmb += Decimal(str(detail.total_price_foreign or 0))

        exchange_rate = Decimal(str(po.exchange_rate or 0))
        delivery_fee_idr = Decimal(round(Decimal(str(po.delivery_fee or 0)) * exchange_rate))
        commission_fee_pct = Decimal(str(po.commission_fee_pct or 0))
        shipping_fee_per_cbm = Decimal(
            str(po.shipping_fee_per_cbm or po.forecast_shipping_fee_per_cbm or 0)
        )
        cbm = Decimal(str(po.cbm or po.forecast_cbm or 0))

        commission_fee = Decimal(
            round(commission_fee_pct / Decimal("100") * total_item_rmb * exchange_rate)
        )
        shipping_fee = PurchaseOrderService._calc_shipping_fee(shipping_fee_per_cbm, cbm)
        procure_amount = shipping_fee + commission_fee + delivery_fee_idr
        total_order_amount = total_item_amount + commission_fee + delivery_fee_idr
        total_amount = total_item_amount + commission_fee + shipping_fee + delivery_fee_idr

        update_fields = []
        if po.total_ordered_qty != total_ordered_qty:
            po.total_ordered_qty = total_ordered_qty
            update_fields.append("total_ordered_qty")
        if po.total_received_qty != total_received_qty:
            po.total_received_qty = total_received_qty
            update_fields.append("total_received_qty")
        if po.total_item_amount != total_item_amount:
            po.total_item_amount = total_item_amount
            update_fields.append("total_item_amount")
        if po.commission_fee != commission_fee:
            po.commission_fee = commission_fee
            update_fields.append("commission_fee")
        if po.shipping_fee != shipping_fee:
            po.shipping_fee = shipping_fee
            update_fields.append("shipping_fee")
        if po.procure_amount != procure_amount:
            po.procure_amount = procure_amount
            update_fields.append("procure_amount")
        if po.total_order_amount != total_order_amount:
            po.total_order_amount = total_order_amount
            update_fields.append("total_order_amount")
        if po.total_amount != total_amount:
            po.total_amount = total_amount
            update_fields.append("total_amount")

        if update_fields:
            update_fields.append("udate")
            po.save(update_fields=update_fields)

        # Sync AP total_amount if it exists
        from apps.finance.models import AccountsPayable
        from apps.finance.services.accounts_payable_service import payable_status

        ap = (
            AccountsPayable.objects.select_for_update()
            .filter(company=po.company, purchase_order=po)
            .first()
        )
        if ap is None:
            return
        payable_total = po.total_order_amount if ap.excludes_shipping_freight else po.total_amount
        if ap.total_amount != payable_total:
            ap.total_amount = payable_total
            ap.status = payable_status(ap)
            ap.save(update_fields=["total_amount", "status", "udate"])
