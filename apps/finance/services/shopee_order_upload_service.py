from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from functools import partial
from typing import Any, Callable

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Prefetch, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.catalog.models import ProductVariant
from apps.finance.models import AccountsReceivable, HeldShopeeOrder, PeriodClose, ShopeeIncomeEntry
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.openings_service import (
    OPENINGS_REQUIRED,
    OpeningsConflict,
    require_openings,
)
from apps.finance.services.period_service import (
    PeriodClosed,
    lock_company_entities,
    period_bounds,
    period_for,
)
from apps.inventory.models import Warehouse
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.marketplace.services.skipped_sync_order_service import clear_skipped_sync_orders
from apps.sales.models import (
    SalesOrder,
    SalesOrderCogsDetail,
    SalesOrderItem,
    SalesReturn,
    SalesReturnItem,
)
from apps.sales.services.sales_service import SalesOrderService, SalesReturnService
from core.models import Company
from core.parsers.shopee_order_export import money, order_time, read_orders

UPLOAD_PARTIAL = "PARTIAL"  # an order was skipped or held
UPLOAD_COMPLETE = "COMPLETE"


@transaction.atomic
def upload_orders(company: Company, channel: str, file: UploadedFile) -> dict:
    try:
        sales_channel = (
            MarketplaceConnection.objects.select_for_update(of=("self",))
            .select_related("business_entity", "default_warehouse")
            .get(pk=channel, company=company)
        )
    except (MarketplaceConnection.DoesNotExist, ValueError):
        raise NotFound("Sales channel not found.")
    warehouse = sales_channel.default_warehouse
    if (
        sales_channel.platform != "SHOPEE"
        or not sales_channel.is_active
        or not warehouse
        or not warehouse.is_active
        or warehouse.company.pk != company.id
        or sales_channel.business_entity.company.pk != company.id
    ):
        raise ValidationError({"channel": "An active Shopee channel and warehouse are required."})
    try:
        rows = read_orders(file)
    except ValidationError:
        require_openings(sales_channel.business_entity)
        raise
    groups = defaultdict(list)
    for row in rows:
        number = row["No. Pesanan"]
        if not isinstance(number, str) or not number.strip() or len(number) > 255:
            raise ValidationError({"file": "Invalid order number."})
        groups[number.strip()].append(row)
    if not groups:
        raise ValidationError({"file": "The workbook has no orders."})
    return _apply_orders(
        company,
        {(sales_channel.pk, number): rows for number, rows in groups.items()},
        {sales_channel.pk: (sales_channel, warehouse)},
    )


def _order_keys_query(keys: Any) -> Q:
    numbers = defaultdict(list)
    for channel_id, number in keys:
        numbers[channel_id].append(number)
    query = Q(pk__in=[])
    for channel_id, channel_numbers in numbers.items():
        query |= Q(sales_channel_id=channel_id, marketplace_order_number__in=channel_numbers)
    return query


def _apply_orders(
    company: Company,
    groups: dict[tuple[Any, str], list[dict[str, Any]]],
    channels: dict[Any, tuple[MarketplaceConnection, Warehouse]],
    resolutions: dict[str, str] | None = None,
    locked_holds: list[HeldShopeeOrder] | None = None,
) -> dict[str, Any]:
    request_time = timezone.now()
    candidate_ids = set(
        SalesOrderItem.objects.filter(
            sales_order__in=SalesOrder.objects.filter(_order_keys_query(groups), company=company)
        ).values_list("business_entity_id", flat=True)
    )
    candidate_ids.update(channel.business_entity.pk for channel, _ in channels.values())
    lock_company_entities(company)  # stock owners too, before any order lock
    entities = {
        item.pk: item
        for item in BusinessEntity.objects.filter(company=company, pk__in=candidate_ids)
    }
    periods = list(
        PeriodClose.objects.filter(business_entity_id__in=entities).values_list(
            "business_entity_id", "period", "is_opening", "status"
        )
    )
    openings = {
        entity_id: period_bounds(company, period)[1]
        for entity_id, period, is_opening, _ in periods
        if is_opening
    }

    def check_period(entity_id: Any, moment: datetime) -> None:
        period = period_for(company, moment)
        if any(
            closed_entity == entity_id
            and status == PeriodClose.Status.CLOSED
            and (closed_period == period or (is_opening and closed_period >= period))
            for closed_entity, closed_period, is_opening, status in periods
        ):
            raise PeriodClosed()

    for rows in groups.values():
        for row in rows:
            sku = row["Nomor Referensi SKU"] or row["SKU Induk"]
            # A blank SKU stays as it is, so the order is refused, not given the parent SKU.
            if isinstance(sku, str) and sku.strip():
                row["Nomor Referensi SKU"] = sku.strip()
    service = SalesOrderService()
    existing_orders = {
        (order.sales_channel.pk, order.marketplace_order_number): order
        for order in SalesOrder.objects.select_for_update(of=("self",))
        .filter(_order_keys_query(groups), company=company)
        .select_related("sales_channel")
        .order_by("pk")
        .prefetch_related(
            Prefetch(
                "items",
                queryset=SalesOrderItem.objects.select_related(
                    "company",
                    "business_entity",
                    "product_variant__company",
                    "product_variant__product__company",
                ),
            )
        )
    }
    cancellation_orders = [
        order
        for number, order in existing_orders.items()
        if number in groups and groups[number][0]["Status Pesanan"] == "Batal"
    ]
    receivables = {
        receivable.sales_order.pk: receivable
        for receivable in AccountsReceivable.objects.select_for_update()
        .filter(sales_order__in=cancellation_orders)
        .select_related("sales_order")
        .order_by("pk")
    }
    snapshots = defaultdict(list)
    for order_id, item_id, layer_id, quantity, total_cost in (
        SalesOrderCogsDetail.objects.filter(sales_order_item__sales_order__in=cancellation_orders)
        .order_by("sales_order_item_id", "product_cogs_id", "pk")
        .values_list(
            "sales_order_item__sales_order_id",
            "sales_order_item_id",
            "product_cogs_id",
            "quantity_consumed",
            "total_cogs",
        )
    ):
        snapshots[order_id].append(
            {
                "item_id": str(item_id),
                "layer_id": str(layer_id),
                "quantity": quantity,
                "total_cost": str(total_cost),
            }
        )
    holds = {
        (hold.channel.pk, hold.marketplace_order_number): hold
        for hold in (
            locked_holds
            if locked_holds is not None
            else HeldShopeeOrder.objects.select_for_update(of=("self",))
            .filter(
                company=company,
                channel__in=[channel for channel, _ in channels.values()],
                marketplace_order_number__in=[number for _, number in groups],
            )
            .select_related("channel")
            .order_by("pk")
        )
    }
    previous_returns = defaultdict(dict)
    for order_id, variant_id, quantity in (
        SalesReturnItem.objects.filter(
            sales_return__sales_order__in=existing_orders.values(),
            sales_return__refund_date__isnull=False,
        )
        .values_list("sales_return__sales_order_id", "product_variant_id")
        .annotate(total=Sum("quantity"))
    ):
        previous_returns[order_id][str(variant_id)] = quantity
    refunded_orders = set(
        SalesReturn.objects.filter(
            sales_order__in=existing_orders.values(), refund_date__isnull=False
        ).values_list("sales_order_id", flat=True)
    )
    raw_skus = {
        sku
        for rows in groups.values()
        for row in rows
        if isinstance((sku := row["Nomor Referensi SKU"] or row["SKU Induk"]), str)
    }
    override_ids = (
        {
            variant_id
            for order in existing_orders.values()
            for variant_id in order.shopee_sku_overrides.values()
        }
        | {variant_id for hold in holds.values() for variant_id in hold.resolved_variants.values()}
        | set((resolutions or {}).values())
    )
    all_variants = list(
        ProductVariant.objects.filter(
            Q(product__business_entity_id__in=candidate_ids, sku_variant_code__in=raw_skus)
            | Q(pk__in=override_ids),
            company=company,
            product__company=company,
        ).select_related("product__business_entity")
    )
    mapped = {
        (variant.product.business_entity.pk, variant.sku_variant_code): variant
        for variant in all_variants
        if variant.product.business_entity is not None and variant.sku_variant_code in raw_skus
    }
    by_id = {str(variant.pk): variant for variant in all_variants}
    pending_holds = []
    removed_holds = []
    metadata_orders = []
    cancelled_orders = []
    confirmed_orders = []
    zeroed_receivables = []

    def apply_order(key: tuple[Any, str], rows: list[dict[str, Any]]) -> tuple[int, int]:
        channel_id, number = key
        sales_channel, warehouse = channels[channel_id]
        entity = sales_channel.business_entity
        existing = existing_orders.get(key)
        booked_items = list(existing.items.all()) if existing else []
        if existing and any(
            item.company != company
            or item.product_variant.company != company
            or item.product_variant.product.company != company
            for item in booked_items
        ):
            raise ValidationError({"file": "An existing order has invalid company ownership."})
        if existing:
            entity_ids = {
                item.business_entity.pk if item.business_entity else None for item in booked_items
            }
            if len(entity_ids) != 1 or None in entity_ids or not entity_ids.issubset(entities):
                raise ValidationError({"file": "An existing order has an invalid business entity."})
            event_entity_id = next(iter(entity_ids))
        else:
            event_entity_id = entity.pk
        if event_entity_id not in openings:
            raise OpeningsConflict(OPENINGS_REQUIRED)
        opening_end = openings[event_entity_id]
        for row in rows:
            status = row["Status Pesanan"]
            if status not in (
                "Selesai",
                "Dikirim",
                "Sedang Dikirim",
                "Perlu Dikirim",
                "Telah Dikirim",
                "Pesanan diterima",
                "Batal",
                "Belum Bayar",
            ) and not (
                isinstance(status, str) and status.casefold().startswith("pesanan diterima")
            ):
                raise ValidationError({"file": "Unsupported order status."})
            if row.get("Status Pembatalan/ Pengembalian") not in (
                None,
                "",
                "Tidak ada",
                "Batal",
                "Permintaan Disetujui",
            ):
                raise ValidationError({"file": "Unsupported return status."})
        first = rows[0]
        cancelled = first["Status Pesanan"] == "Batal"
        pending = first["Status Pesanan"] == "Belum Bayar"
        paid_value = first["Waktu Pembayaran Dilakukan"]
        paid = order_time(paid_value) if paid_value not in (None, "", "-") else None
        if pending:
            paid = None
        if paid is None and not cancelled and not pending:
            raise ValidationError({"file": "Invalid order date."})
        ordered = order_time(first["Waktu Pesanan Dibuat"])
        completion_value = first.get("Waktu Pesanan Selesai")
        completion = (
            order_time(completion_value) if completion_value not in (None, "", "-") else None
        )
        fulfilled = (
            bool(completion)
            or first["Status Pesanan"] in ("Dikirim", "Sedang Dikirim", "Telah Dikirim", "Selesai")
            or first["Status Pesanan"].casefold().startswith("pesanan diterima")
        )
        lines = {}
        order_total = Decimal("0")
        for row in rows:
            if (
                (
                    None
                    if pending
                    else (
                        order_time(row["Waktu Pembayaran Dilakukan"])
                        if row["Waktu Pembayaran Dilakukan"] not in (None, "", "-")
                        else None
                    )
                )
                != paid
                or order_time(row["Waktu Pesanan Dibuat"]) != ordered
                or (row["Status Pesanan"] == "Batal") != cancelled
                or (row["Status Pesanan"] == "Belum Bayar") != pending
                or (
                    order_time(row.get("Waktu Pesanan Selesai"))
                    if row.get("Waktu Pesanan Selesai") not in (None, "", "-")
                    else None
                )
                != completion
            ):
                raise ValidationError({"file": "Inconsistent order rows."})
            sku = row["Nomor Referensi SKU"] or row["SKU Induk"]
            row["Returned quantity"] = _returned_quantity(row)
            quantity = row["Jumlah"]
            if (
                isinstance(quantity, str)
                and quantity.isascii()
                and quantity.isdigit()
                and len(quantity) <= 10
            ):
                quantity = int(quantity)
            if (
                not isinstance(sku, str)
                or not sku.strip()
                or len(sku) > 255
                or type(quantity) is not int
                or quantity <= 0
                or quantity > 2147483647
            ):
                raise ValidationError({"file": "Invalid SKU or quantity."})
            price = money(row["Harga Setelah Diskon"])
            subtotal = money(row["Subtotal Pesanan"])
            if price != price.quantize(Decimal("0.01")) or subtotal != subtotal.quantize(
                Decimal("0.01")
            ):
                raise ValidationError({"file": "Amounts must have at most two decimal places."})
            order_total += subtotal
            if order_total >= Decimal("10000000000000000"):
                raise ValidationError({"file": "Order total exceeds the allowed amount."})
            if quantity * price != subtotal:
                raise ValidationError({"file": "Order subtotal does not match its lines."})
            if sku in lines and lines[sku][1] != price:
                raise ValidationError({"file": "Duplicate SKU prices differ."})
            lines[sku] = (lines.get(sku, (0, price))[0] + quantity, price)
        hold = holds.get(key)
        event_times = {}
        for event, active in (
            ("cancellation", cancelled),
            (
                "refund",
                any(
                    row.get("Status Pembatalan/ Pengembalian") == "Permintaan Disetujui"
                    for row in rows
                ),
            ),
        ):
            saved = hold.payload[0].get("_" + event + "_time") if hold else None
            if active or saved:
                event_times[event] = datetime.fromisoformat(saved) if saved else request_time
        overrides = (
            existing.shopee_sku_overrides if existing else (hold.resolved_variants if hold else {})
        ).copy()
        if existing and hold:
            overrides.update(hold.resolved_variants)
        if resolutions:
            overrides.update({sku: variant for sku, variant in resolutions.items() if sku in lines})
        variants = (
            {
                item.product_variant.sku_variant_code: item.product_variant
                for item in booked_items
                if item.product_variant.sku_variant_code in lines
            }
            if existing
            else {sku: mapped[(entity.pk, sku)] for sku in lines if (entity.pk, sku) in mapped}
        )
        booked_map = {str(item.product_variant.pk): item for item in booked_items}
        booked_ids = set(booked_map)
        if (
            existing
            and resolutions
            and any(
                sku in lines and variant_id not in booked_ids
                for sku, variant_id in resolutions.items()
            )
        ):
            raise ValidationError({"product": "Product variant is not on the booked order."})
        for sku, variant_id in overrides.items():
            variant = by_id.get(variant_id)
            if (
                sku in lines
                and variant
                and (
                    variant_id in booked_ids
                    if existing
                    else variant.product.business_entity is not None
                    and variant.product.business_entity.pk == entity.pk
                )
            ):
                variants[sku] = variant
        if len(variants) != len(lines):
            payload = []
            for row in rows:
                payload.append(
                    {
                        "No. Pesanan": number,
                        "Status Pesanan": row["Status Pesanan"],
                        "Status Pembatalan/ Pengembalian": row.get(
                            "Status Pembatalan/ Pengembalian"
                        ),
                        "Returned quantity": row.get("Returned quantity"),
                        "Waktu Pesanan Dibuat": ordered.isoformat(),
                        "Waktu Pembayaran Dilakukan": paid.isoformat() if paid else None,
                        "Waktu Pesanan Selesai": completion.isoformat() if completion else None,
                        "SKU Induk": "",
                        "Nomor Referensi SKU": row["Nomor Referensi SKU"] or row["SKU Induk"],
                        "Jumlah": str(row["Jumlah"]),
                        "Subtotal Pesanan": format(money(row["Subtotal Pesanan"]), "f").replace(
                            ".", ","
                        ),
                        "Harga Setelah Diskon": format(
                            money(row["Harga Setelah Diskon"]), "f"
                        ).replace(".", ","),
                    }
                )
            pending_holds.append(
                HeldShopeeOrder(
                    company=company,
                    channel=sales_channel,
                    marketplace_order_number=number,
                    payload=[
                        {
                            **row,
                            **{
                                "_" + key + "_time": value.isoformat()
                                for key, value in event_times.items()
                            },
                        }
                        for row in payload
                    ],
                    resolved_variants=overrides,
                )
            )
            return 0, 0
        canonical = {}
        for sku, (quantity, price) in lines.items():
            variant_id = str(variants[sku].pk)
            if variant_id in canonical and canonical[variant_id][1] != price:
                raise ValidationError({"file": "Duplicate variant prices differ."})
            canonical[variant_id] = (canonical.get(variant_id, (0, price))[0] + quantity, price)
            if canonical[variant_id][0] > 2147483647:
                raise ValidationError({"file": "Invalid SKU or quantity."})
        if existing:
            changed = 0
            old_metadata = (
                existing.shopee_paid_date,
                existing.shopee_sku_overrides,
                existing.shopee_fulfilled,
                existing.shopee_completed_date,
            )
            old = {
                str(item.product_variant.pk): (item.quantity, item.selling_price)
                for item in booked_items
            }
            if (
                old != canonical
                # The export has minute precision; synced orders carry seconds.
                or existing.order_date.replace(second=0, microsecond=0)
                != ordered.replace(second=0, microsecond=0)
                or (
                    paid is not None
                    and (existing.confirmed_date or existing.shopee_paid_date) != paid
                    and not (
                        existing.status == SalesOrder.OrderStatus.PENDING
                        and existing.confirmed_date is None
                        and existing.shopee_paid_date is None
                    )
                )
            ):
                raise ValidationError({"file": "An existing order differs from the upload."})
            if (
                paid
                and existing.status == SalesOrder.OrderStatus.PENDING
                and existing.confirmed_date is None
                and not cancelled
            ):
                if paid > opening_end:
                    check_period(event_entity_id, paid)
                    try:
                        existing = service.confirm_order(existing, paid)
                        AccountsPayableService().create_receivable_from_so(existing)
                    except DjangoValidationError as error:
                        raise ValidationError({"file": error.messages}) from error
                existing.confirmed_date = paid
                confirmed_orders.append(existing)
                changed = 1
            if cancelled and existing.status != SalesOrder.OrderStatus.CANCELLED:
                if existing.shopee_fulfilled or fulfilled:
                    raise ValidationError({"file": "This order requires refund handling."})
                if existing.status not in (
                    SalesOrder.OrderStatus.PENDING,
                    SalesOrder.OrderStatus.CONFIRMED,
                ):
                    raise ValidationError({"file": "This order requires refund handling."})
                receivable = receivables.get(existing.pk)
                if receivable and (
                    receivable.status != AccountsReceivable.SettlementStatus.PENDING
                    or receivable.settled_amount
                ):
                    raise ValidationError({"file": "This order requires refund handling."})
                moment = event_times["cancellation"]
                snapshot = []
                if existing.status == SalesOrder.OrderStatus.CONFIRMED:
                    if not receivable:
                        raise ValidationError({"file": "This order requires refund handling."})
                    check_period(event_entity_id, moment)
                    snapshot = snapshots[existing.pk]
                    receivable.expected_amount = 0
                    zeroed_receivables.append(receivable)
                try:
                    existing = service.cancel_order(existing, moment)
                except DjangoValidationError as error:
                    raise ValidationError({"file": error.messages}) from error
                existing.cancellation_cogs = snapshot
                existing.cancelled_date = moment
                cancelled_orders.append(existing)
                changed = 1
            if (fulfilled and not existing.shopee_fulfilled) or (
                completion and not existing.shopee_completed_date
            ):
                existing.shopee_fulfilled = existing.shopee_fulfilled or fulfilled
                existing.shopee_completed_date = existing.shopee_completed_date or completion
            if not cancelled:
                _apply_return(
                    existing,
                    rows,
                    variants,
                    booked_map,
                    previous_returns[existing.pk],
                    existing.pk in refunded_orders,
                    event_times.get("refund", request_time),
                    partial(check_period, event_entity_id),
                )
            if paid and existing.shopee_paid_date is None:
                existing.shopee_paid_date = paid
            if overrides != existing.shopee_sku_overrides:
                existing.shopee_sku_overrides = overrides
            if old_metadata != (
                existing.shopee_paid_date,
                existing.shopee_sku_overrides,
                existing.shopee_fulfilled,
                existing.shopee_completed_date,
            ):
                metadata_orders.append(existing)
            if hold:
                removed_holds.append(hold.pk)
            return 0, changed
        opening_end = openings[entity.pk]
        if paid and paid > opening_end and not cancelled:
            check_period(entity.pk, paid)
        items = [
            {"product_variant_id": variant_id, "quantity": qty, "selling_price": price}
            for variant_id, (qty, price) in canonical.items()
        ]
        try:
            order = service.create_sales_order(
                {
                    "company_id": str(company.id),
                    "warehouse_id": str(warehouse.pk),
                    "sales_channel_id": sales_channel.id,
                    "marketplace_order_number": number,
                    "order_date": ordered,
                    "items": items,
                }
            )
            if cancelled:
                order = service.cancel_order(order, event_times["cancellation"])
                order.cancelled_date = event_times["cancellation"]
                cancelled_orders.append(order)
            elif paid and paid > opening_end:
                order = service.confirm_order(order, paid)
                order.confirmed_date = paid
                confirmed_orders.append(order)
                AccountsPayableService().create_receivable_from_so(order)
            else:
                order.confirmed_date = paid
                confirmed_orders.append(order)
        except DjangoValidationError as error:
            raise ValidationError({"file": error.messages}) from error
        if paid:
            order.shopee_paid_date = paid
        if overrides:
            order.shopee_sku_overrides = overrides
        if fulfilled or completion:
            order.shopee_fulfilled = fulfilled
            order.shopee_completed_date = completion
        metadata_orders.append(order)
        if hold:
            removed_holds.append(hold.pk)
        if not cancelled and any(
            row.get("Status Pembatalan/ Pengembalian") == "Permintaan Disetujui" for row in rows
        ):
            _apply_return(
                order,
                rows,
                variants,
                {
                    str(item.product_variant.pk): item
                    for item in SalesOrderItem.objects.filter(sales_order=order).select_related(
                        "sales_order", "product_variant"
                    )
                },
                {},
                False,
                event_times.get("refund", request_time),
                partial(check_period, entity.pk),
            )
        return 1, 0

    created = updated = 0
    recorded = []
    skipped = []
    batches: tuple[list[Any], ...] = (
        pending_holds,
        removed_holds,
        metadata_orders,
        cancelled_orders,
        confirmed_orders,
        zeroed_receivables,
    )
    for key, rows in groups.items():
        sizes = [len(batch) for batch in batches]
        try:
            with transaction.atomic():
                new, changed = apply_order(key, rows)
        except (ValidationError, PeriodClosed) as error:
            skipped.append({"order_number": key[1], "reason": _reason(error)})
            for batch, size in zip(batches, sizes):
                del batch[size:]
            continue
        recorded.append(key)
        created += new
        updated += changed
    clear_skipped_sync_orders(
        company,
        "SHOPEE",
        {number for _, number in groups}
        - {hold.marketplace_order_number for hold in pending_holds}
        - {entry["order_number"] for entry in skipped},
    )
    if confirmed_orders:
        SalesOrder.objects.bulk_update(confirmed_orders, ["confirmed_date"])
    if cancelled_orders:
        SalesOrder.objects.bulk_update(cancelled_orders, ["cancelled_date", "cancellation_cogs"])
    if zeroed_receivables:
        AccountsReceivable.objects.bulk_update(zeroed_receivables, ["expected_amount"])
    if metadata_orders:
        SalesOrder.objects.bulk_update(
            metadata_orders,
            [
                "shopee_paid_date",
                "shopee_sku_overrides",
                "shopee_fulfilled",
                "shopee_completed_date",
            ],
        )
    if pending_holds:
        HeldShopeeOrder.objects.bulk_create(
            pending_holds,
            update_conflicts=True,
            update_fields=["company", "payload", "resolved_variants", "udate"],
            unique_fields=["channel", "marketplace_order_number"],
        )
    if removed_holds:
        HeldShopeeOrder.objects.filter(company=company, pk__in=removed_holds).delete()
    result: dict = {
        "status": UPLOAD_PARTIAL if skipped or pending_holds else UPLOAD_COMPLETE,
        "created": created,
        "updated": updated,
        "held": len(pending_holds),
        "mismatches": 0,
        "skipped": skipped,
    }
    if zeroed_receivables:
        result["warnings"] = [
            "Some cancellations were recorded using the upload time because the Shopee export did not include a cancellation date."
        ]
    from apps.finance.services.shopee_income_upload_service import retry_unknown_income_holds

    retry_keys = set(
        ShopeeIncomeEntry.objects.filter(
            company=company,
            channel_id__in=channels,
            order_number__in=[number for _, number in recorded],
            applied=False,
            hold_details__contains=[{"type": "unknown_order"}],
        ).values_list("channel_id", "order_number")
    )
    for channel_id in channels:
        numbers = [
            number
            for group_channel, number in recorded
            if group_channel == channel_id and (channel_id, number) in retry_keys
        ]
        if numbers:
            transaction.on_commit(
                partial(retry_unknown_income_holds, company, str(channel_id), numbers), robust=True
            )
    return result


def _reason(error: ValidationError | PeriodClosed) -> str:
    if isinstance(error, PeriodClosed):
        return "The month is closed."

    def messages(detail: Any) -> list[str]:
        if isinstance(detail, dict):
            detail = list(detail.values())
        if isinstance(detail, list):
            return [message for item in detail for message in messages(item)]
        return [str(detail)]

    return " ".join(messages(error.detail))


def _returned_quantity(row: dict[str, Any]) -> int:
    raw = row.get("Returned quantity")
    if raw in (None, ""):
        raw = 0
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 10:
        raw = int(raw)
    if (
        type(raw) is not int
        or raw < 0
        or raw > 2147483647
        or (raw and row.get("Status Pembatalan/ Pengembalian") != "Permintaan Disetujui")
    ):
        raise ValidationError({"file": "Invalid returned quantity."})
    return raw


def _apply_return(
    order: SalesOrder,
    rows: list[dict[str, Any]],
    variants: dict,
    booked_items: dict[str, SalesOrderItem],
    previous: dict[str, int],
    refunded: bool,
    moment: datetime,
    check_period: Callable[[datetime], None],
) -> None:
    quantities: dict[str, int] = defaultdict(int)
    approved = False
    for row in rows:
        status = row.get("Status Pembatalan/ Pengembalian")
        raw = _returned_quantity(row)
        if status == "Permintaan Disetujui":
            approved = True
            sku = row["Nomor Referensi SKU"] or row["SKU Induk"]
            quantities[str(variants[sku].pk)] += raw
    if not approved:
        return
    items = booked_items
    deltas = []
    for variant_id, quantity in quantities.items():
        if quantity > items[variant_id].quantity:
            raise ValidationError({"file": "Returned quantity exceeds sold quantity."})
        if quantity > previous.get(variant_id, 0):
            deltas.append(
                {
                    "sales_order_item_id": str(items[variant_id].pk),
                    "quantity": quantity - previous.get(variant_id, 0),
                }
            )
    if not deltas and refunded:
        return
    check_period(moment)
    try:
        SalesReturnService().create_return(
            order,
            {"status": SalesReturn.ReturnStatus.APPROVED, "refund_date": moment, "items": deltas},
        )
    except DjangoValidationError as error:
        raise ValidationError({"file": error.messages}) from error


def _valid_hold_resolutions(
    company: Company, holds: list[HeldShopeeOrder]
) -> tuple[dict, dict, dict]:
    variant_ids = {value for hold in holds for value in hold.resolved_variants.values()}
    variants = {
        str(pk): entity_id
        for pk, entity_id in ProductVariant.objects.filter(
            company=company, product__company=company, pk__in=variant_ids
        ).values_list("pk", "product__business_entity_id")
    }
    booked = defaultdict(set)
    booked_skus = defaultdict(set)
    orders = set()
    for (
        channel_id,
        number,
        variant_id,
        sku,
        item_company,
        variant_company,
        product_company,
    ) in SalesOrder.objects.filter(
        _order_keys_query((hold.channel.pk, hold.marketplace_order_number) for hold in holds),
        company=company,
    ).values_list(
        "sales_channel_id",
        "marketplace_order_number",
        "items__product_variant_id",
        "items__product_variant__sku_variant_code",
        "items__company_id",
        "items__product_variant__company_id",
        "items__product_variant__product__company_id",
    ):
        orders.add((channel_id, number))
        if (
            variant_id is not None
            and item_company == variant_company == product_company == company.pk
        ):
            booked[(channel_id, number)].add(str(variant_id))
            booked_skus[(channel_id, number)].add(sku)
    result = {}
    for hold in holds:
        key = (hold.channel.pk, hold.marketplace_order_number)
        result[hold.pk] = {
            sku
            for sku, variant_id in hold.resolved_variants.items()
            if variant_id in variants
            and (
                variant_id in booked[key]
                if key in orders
                else variants[variant_id] == hold.channel.business_entity.pk
            )
        }
    return result, {key: booked[key] for key in orders}, booked_skus


def list_held_orders(company: Company) -> dict[str, Any]:
    holds = list(
        HeldShopeeOrder.objects.filter(company=company).select_related("channel__business_entity")
    )
    valid, booked, booked_skus = _valid_hold_resolutions(company, holds)
    all_skus = {
        row["Nomor Referensi SKU"] or row["SKU Induk"] for hold in holds for row in hold.payload
    }
    entities = {hold.channel.business_entity.pk for hold in holds}
    mapped = defaultdict(set)
    for entity_id, sku in ProductVariant.objects.filter(
        company=company,
        product__company=company,
        product__business_entity_id__in=entities,
        sku_variant_code__in=all_skus,
    ).values_list("product__business_entity_id", "sku_variant_code"):
        mapped[entity_id].add(sku)
    result = []
    for hold in holds:
        skus = {row["Nomor Referensi SKU"] or row["SKU Induk"] for row in hold.payload}
        key = (hold.channel.pk, hold.marketplace_order_number)
        known = booked_skus[key] if key in booked else mapped[hold.channel.business_entity.pk]
        unresolved = sorted(skus - known - valid[hold.pk])
        result.append(
            {
                "channel": str(hold.channel.pk),
                "order_number": hold.marketplace_order_number,
                "unresolved_skus": unresolved,
            }
        )
    return {"count": len(result), "results": result}


@transaction.atomic
def fix_held_orders(company: Company, sku: str, product: str) -> dict[str, Any]:
    sku = sku.strip()
    try:
        variant = ProductVariant.objects.select_related("product__business_entity").get(
            pk=product, company=company, product__company=company
        )
    except (ProductVariant.DoesNotExist, ValueError):
        raise NotFound("Product variant not found.")
    variant_entity = variant.product.business_entity
    valid_entity = variant_entity is not None and variant_entity.company.pk == company.pk
    booked_channels = SalesOrderItem.objects.filter(
        company=company, sales_order__company=company, product_variant=variant
    ).values_list("sales_order__sales_channel_id", flat=True)
    channels = list(
        MarketplaceConnection.objects.select_for_update(of=("self",))
        .filter(company=company)
        .filter(Q(business_entity=variant_entity) | Q(pk__in=booked_channels))
        .select_related("default_warehouse__company", "business_entity__company")
        .order_by("pk")
    )
    holds_by_channel = defaultdict(list)
    holds = list(
        HeldShopeeOrder.objects.select_for_update(of=("self",))
        .filter(company=company, channel__in=channels)
        .select_related("channel__business_entity")
        .order_by("pk")
    )
    valid, booked, _ = _valid_hold_resolutions(company, holds)
    invalid_booked = False
    for hold in holds:
        key = (hold.channel.pk, hold.marketplace_order_number)
        skus = {row["Nomor Referensi SKU"] or row["SKU Induk"] for row in hold.payload}
        eligible = (
            str(variant.pk) in booked[key]
            if key in booked
            else valid_entity and hold.channel.business_entity == variant_entity
        )
        if eligible and sku in skus and sku not in valid[hold.pk]:
            holds_by_channel[hold.channel.pk].append(hold)
        elif (
            key in booked
            and valid_entity
            and hold.channel.business_entity == variant_entity
            and sku in skus
            and sku not in valid[hold.pk]
        ):
            invalid_booked = True
    selected_holds = []
    selected_channels = {}
    for channel in channels:
        selected = holds_by_channel[channel.pk]
        if not selected:
            continue
        warehouse = channel.default_warehouse
        if (
            channel.platform != "SHOPEE"
            or not channel.is_active
            or not warehouse
            or not warehouse.is_active
            or warehouse.company.pk != company.pk
            or channel.business_entity.company.pk != company.pk
        ):
            raise ValidationError(
                {"channel": "An active Shopee channel and warehouse are required."}
            )
        selected_holds.extend(selected)
        selected_channels[channel.pk] = (channel, warehouse)
    if not selected_holds:
        if invalid_booked:
            raise ValidationError({"product": "Product variant is not on the booked order."})
        return {"created": 0, "skipped": []}
    result = _apply_orders(
        company,
        {(hold.channel.pk, hold.marketplace_order_number): hold.payload for hold in selected_holds},
        selected_channels,
        {sku: str(variant.pk)},
        selected_holds,
    )
    response: dict[str, Any] = {"created": result["created"], "skipped": result["skipped"]}
    if "warnings" in result:
        response["warnings"] = result["warnings"]
    return response
