from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import ProductVariant
from apps.catalog.selectors import refuse_mirror_variants
from apps.finance.models import PeriodClose
from apps.finance.services.historical_cogs_service import (
    HistoricalCogsWorkbookError,
    _number,
    _rows,
    read_flat_costs,
)
from apps.finance.services.period_service import day_start, period_bounds
from apps.inventory.models import (
    MAX_STOCK_QUANTITY,
    ProductCogs,
    ProductVariantWarehouse,
    StockValueEntry,
    Warehouse,
)
from apps.inventory.services.stock_value_service import LayerValue, stock_change, write_stock_values
from apps.marketplace.models import BusinessEntity
from core.models import Company


def opening_fifo_reference(entity: BusinessEntity) -> str:
    return f"OPENING-FIFO:{entity.pk}"


def import_opening_fifo(
    company: Company, entity: BusinessEntity, warehouse: Warehouse, opening_date: date, path: str
) -> int:
    costs = read_flat_costs(path)
    quantities: dict[str, int] = defaultdict(int)
    for row_number, row in enumerate(
        _rows(
            path,
            "raw data stock desty",
            {5: "SKU Master", 12: "Fisik", 14: "Pesanan"},
            {5, 12, 14},
        ),
        start=2,
    ):
        if row[5] is not None and not isinstance(row[5], str):
            raise HistoricalCogsWorkbookError(f"Invalid stock row {row_number}")
        if row[5] is None or row[5].strip() not in costs:
            continue
        sku = row[5].strip()
        try:
            physical, reserved = _number(row[12]), _number(row[14])
            if physical != int(physical) or reserved != int(reserved) or reserved > physical:
                raise ValueError("Invalid stock quantities")
            quantities[sku] += int(physical - reserved)
        except ValueError as error:
            raise HistoricalCogsWorkbookError(f"Invalid stock row {row_number}") from error

    if any(qty < 0 or qty > MAX_STOCK_QUANTITY for qty in quantities.values()):
        raise ValueError("Invalid opening quantity")
    quantities = {sku: qty for sku, qty in quantities.items() if qty}
    if not quantities:
        raise ValueError("No positive opening stock")
    if any(
        costs[sku] < 0 or costs[sku] * qty >= Decimal("10000000000000000")
        for sku, qty in quantities.items()
    ):
        raise ValueError("Invalid opening stock cost")

    reference = opening_fifo_reference(entity)
    with transaction.atomic():
        if (
            not BusinessEntity.objects.select_for_update(no_key=True)
            .filter(pk=entity.pk, company=company)
            .exists()
        ):
            raise ValueError("Entity does not belong to company")
        if not Warehouse.objects.filter(pk=warehouse.pk, company=company).exists():
            raise ValueError("Warehouse does not belong to company")
        opening = PeriodClose.objects.filter(business_entity=entity, is_opening=True).first()
        if opening is not None and opening_date != period_bounds(company, opening.period)[1].date():
            raise ValueError("Opening date must match the opening period cutoff")
        variants = list(
            ProductVariant.objects.select_for_update()
            .filter(
                sku_variant_code__in=quantities,
                company=company,
                product__company=company,
                product__business_entity=entity,
            )
            .order_by("pk")
        )
        if len(variants) != len(quantities):
            raise ValueError("Opening SKU does not match an entity-owned variant")
        refuse_mirror_variants(company.pk, [variant.pk for variant in variants])
        expected = {
            variant.pk: (quantities[variant.sku_variant_code], costs[variant.sku_variant_code])
            for variant in variants
        }
        previous = list(
            ProductCogs.objects.select_for_update().filter(
                company=company, reference_number=reference
            )
        )
        if previous:
            actual = {
                getattr(layer, "product_variant_id"): (layer.original_qty, layer.cogs_amount)
                for layer in previous
            }
            if (
                len(previous) != len(expected)
                or actual != expected
                or any(
                    layer.transaction_date != opening_date
                    or getattr(layer, "buying_entity_id") != entity.pk
                    or getattr(layer, "warehouse_id") != warehouse.pk
                    for layer in previous
                )
            ):
                raise ValueError("Opening stock differs from prior import")
            return 0
        stocks = list(
            ProductVariantWarehouse.objects.select_for_update().filter(product_variant__in=variants)
        )
        if (
            any(variant.total_available_qty for variant in variants)
            or any(
                stock.physical_qty or stock.checkout_qty or stock.incoming_qty or stock.outgoing_qty
                for stock in stocks
            )
            or ProductCogs.objects.filter(product_variant__in=variants).exists()
        ):
            raise ValueError("Opening stock would overwrite existing inventory")
        by_variant = {
            getattr(stock, "product_variant_id"): stock
            for stock in stocks
            if getattr(stock, "warehouse_id") == warehouse.pk
        }
        new_stocks = []
        for variant in variants:
            qty, _ = expected[variant.pk]
            stock = by_variant.get(variant.pk)
            if stock is None:
                new_stocks.append(
                    ProductVariantWarehouse(
                        company=company,
                        warehouse=warehouse,
                        product_variant=variant,
                        physical_qty=qty,
                    )
                )
            else:
                stock.physical_qty = qty
            variant.total_available_qty = qty
        ProductVariantWarehouse.objects.bulk_create(new_stocks)
        ProductVariantWarehouse.objects.bulk_update(list(by_variant.values()), ["physical_qty"])
        ProductVariant.objects.bulk_update(variants, ["total_available_qty"])
        layers = ProductCogs.objects.bulk_create(
            [
                ProductCogs(
                    company=company,
                    warehouse=warehouse,
                    product_variant=variant,
                    buying_entity=entity,
                    reference_number=reference,
                    transaction_date=opening_date,
                    price_rmb=0,
                    exchange_rate=0,
                    cogs_amount=expected[variant.pk][1],
                    original_qty=expected[variant.pk][0],
                    remaining_qty=expected[variant.pk][0],
                    original_cost=expected[variant.pk][0] * expected[variant.pk][1],
                    remaining_cost=expected[variant.pk][0] * expected[variant.pk][1],
                )
                for variant in variants
            ]
        )
        opened_at = day_start(opening_date, timezone.now())
        write_stock_values(
            company,
            StockValueEntry.Cause.OPENING_STOCK,
            [stock_change(layer, LayerValue(), opened_at) for layer in layers],
        )
        return len(variants)
