from decimal import Decimal
from typing import Any, cast

from django.core.exceptions import ValidationError
from django.db.models import Prefetch, QuerySet
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.views import APIView

from apps.catalog.models import Product, ProductPhoto, ProductVariant
from apps.catalog.photos import catalog_photo_url
from apps.catalog.services.product_service import PhotoSource
from apps.finance.services.period_service import COMPANY_TZ
from apps.inventory.models import (
    StockMovement,
    Warehouse,
)
from apps.inventory.serializers import (
    CostedStockAdjustmentSerializer,
    PlainStockAdjustmentSerializer,
    StockClosingQuerySerializer,
    StockMovementSerializer,
    WarehouseSerializer,
)
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.services.stock_value_service import assert_no_stock_layers
from apps.marketplace.selectors import get_company_channel
from core.permissions import IsStaffOrReadOnly
from core.selectors import get_or_not_found
from core.utils import active_unless_asked, round_money_to_int


class InventoryBulkViewSet(viewsets.ViewSet):
    permission_classes = [IsStaffOrReadOnly]

    @action(detail=False, methods=["post"], url_path="bulk_update")
    def bulk_update(self, request: Request) -> Response:
        updates = request.data
        if not isinstance(updates, list):
            return Response({"error": "Expected JSON array"}, status=400)
        return self._adjust_plain_stock_batch(request, updates)

    @action(detail=False, methods=["post"], url_path="adjust")
    def adjust(self, request: Request) -> Response:
        """
        Single variant stock adjustment.
        Body: { variant_id, warehouse_id, type: 'add'|'min'|'set', qty: int }
        """
        variant_id = request.data.get("variant_id")
        warehouse_id = request.data.get("warehouse_id")
        adj_type = request.data.get("type")
        qty = request.data.get("qty")

        if not all([variant_id, warehouse_id, adj_type, qty is not None]):
            return Response(
                {"error": "variant_id, warehouse_id, type, qty are required"}, status=400
            )
        if adj_type not in ("add", "min", "set"):
            return Response({"error": "type must be add, min, or set"}, status=400)

        update = {
            "variant_id": variant_id,
            "warehouse_id": warehouse_id,
            "qty": qty,
            "type": adj_type,
        }
        if "occurred_at" in request.data:
            update["occurred_at"] = request.data["occurred_at"]
        return self._adjust_plain_stock_batch(request, [update])

    @action(detail=False, methods=["post"], url_path="adjust-costed")
    def adjust_costed(self, request: Request) -> Response:
        serializer = CostedStockAdjustmentSerializer(
            data=request.data, many=True, allow_empty=False
        )
        serializer.is_valid(raise_exception=True)
        return self._adjust_stock_batch(request, serializer.validated_data, costed=True)

    def _adjust_plain_stock_batch(
        self, request: Request, updates: list[dict[str, Any]]
    ) -> Response:
        serializer = PlainStockAdjustmentSerializer(data=updates, many=True)
        serializer.is_valid(raise_exception=True)
        return self._adjust_stock_batch(request, serializer.validated_data)

    def _adjust_stock_batch(
        self, request: Request, updates: list[dict[str, Any]], *, costed: bool = False
    ) -> Response:
        profile = getattr(request.user, "profile", None)
        if profile is None:
            return Response(
                {"detail": "A company profile is required."}, status=status.HTTP_403_FORBIDDEN
            )
        try:
            result = InventoryService().adjust_stock_batch(
                updates, company_id=str(profile.company_id), costed=costed
            )
        except ValidationError as error:
            return Response({"error": error.messages[0]}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=200)

    @action(
        detail=False,
        methods=["post"],
        url_path="marketplace_reconcile",
        parser_classes=[MultiPartParser, FormParser],
    )
    def marketplace_reconcile(self, request: Request) -> Response:
        file_obj = request.FILES.get("file")
        channel_id = request.data.get("channel", "")
        warehouse_id = request.data.get("warehouse_id")
        dry_run_raw = request.data.get("dry_run", "false")
        dry_run = str(dry_run_raw).lower() in ("true", "1", "yes")

        if not file_obj:
            return Response({"error": "file is required"}, status=400)
        if not warehouse_id:
            return Response({"error": "warehouse_id is required"}, status=400)
        get_or_not_found(
            Warehouse.objects.all(),
            "Warehouse not found",
            id=warehouse_id,
            company=request.user.profile.company,
        )

        marketplace_name = ""
        business_entity_id = None
        if channel_id:
            channel = get_company_channel(request.user.profile.company, channel_id)
            marketplace_name = channel.label
            business_entity_id = getattr(channel, "business_entity_id")

        try:
            rows = InventoryService.parse_marketplace_xlsx(file_obj)
        except ValidationError as error:
            return Response({"error": error.messages[0]}, status=400)
        if not rows:
            return Response(
                {
                    "error": "Could not parse file. Ensure it has SKU and stock columns in the first 5 rows."
                },
                status=400,
            )

        result = InventoryService().reconcile_marketplace_stock(
            rows=rows,
            warehouse_id=warehouse_id,
            company_id=str(request.user.profile.company_id),
            marketplace_name=marketplace_name,
            dry_run=dry_run,
            business_entity_id=business_entity_id,
        )
        return Response(result, status=200)


class AvgSalesView(APIView):
    """
    GET /api/inventory/avg-sales/
    Query params:
      - days: int (default 30, must be 7 or 30)
      - variant_ids: comma-separated string of variant IDs
                     e.g. ?variant_ids=01ABC,01DEF
    Returns AVG sales/day per variant over the specified window.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        days_param = request.query_params.get("days", "30")
        try:
            days = int(days_param)
        except ValueError:
            return Response(
                {"error": "days must be an integer (7 or 30)"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if days not in [7, 30]:
            return Response(
                {"error": "days must be 7 or 30"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        variant_ids_param = request.query_params.get("variant_ids", "")
        if not variant_ids_param:
            return Response(
                {"error": "variant_ids is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        variant_ids = [v.strip() for v in variant_ids_param.split(",") if v.strip()]
        if not variant_ids:
            return Response(
                {"error": "variant_ids is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.inventory.services.inventory_service import InventoryService

        service = InventoryService()
        results = service.get_avg_sales_per_day(
            variant_ids=variant_ids,
            days=days,
            company_id=str(request.user.profile.company_id),
        )

        from datetime import timedelta

        from django.utils import timezone

        date_from = (timezone.localdate(timezone=COMPANY_TZ) - timedelta(days=days)).isoformat()

        return Response(
            {
                "days": days,
                "date_from": date_from,
                "results": results,
            }
        )


class InventorySummaryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request: Request) -> Response:
        company = request.user.profile.company

        warehouses = list(
            Warehouse.objects.filter(is_active=True, company=company).order_by("name")
        )
        products = (
            # A mirror holds no stock, so it never adds to the valuation.
            Product.objects.filter(is_active=True, company=company, mirror_of__isnull=True)
            .order_by("sku_code")
            .prefetch_related(
                Prefetch(
                    "variants",
                    queryset=InventoryService.with_stock_cost(
                        InventoryService.active_variants_with_unit_cost(company)
                    )
                    .order_by("sku_variant_code")
                    .prefetch_related("warehouse_stocks"),
                    to_attr="active_variants",
                ),
                Prefetch(
                    "photos",
                    queryset=ProductPhoto.objects.filter(is_primary=True),
                    to_attr="primary_photos",
                ),
            )
        )

        total_cogs_stock: Decimal = Decimal("0")
        total_selling_price: Decimal = Decimal("0")
        total_variants = 0

        product_list = []
        for product in products:
            variant_list = []
            for _v in product.active_variants:
                v = cast(ProductVariant, _v)
                pvw_list = list(v.warehouse_stocks.all())
                total_qty = sum(pvw.physical_qty for pvw in pvw_list)
                warehouse_stocks = {str(pvw.warehouse_id): pvw.physical_qty for pvw in pvw_list}  # type: ignore[attr-defined]
                unit_stock_cost, stock_cost_total = InventoryService.stock_cost(v)
                total_cogs_stock += stock_cost_total
                total_selling_price += v.base_price * total_qty
                total_variants += 1
                latest_layer_unit_cost: Decimal | None = getattr(v, "latest_layer_unit_cost")
                variant_list.append(
                    {
                        "variant_id": str(v.id),
                        "sku_variant_code": v.sku_variant_code,
                        "variant_name": v.name,
                        "variant_values": v.variant_values,
                        "total_qty": total_qty,
                        "warehouse_stocks": warehouse_stocks,
                        "current_cogs": round_money_to_int(v.current_cogs),
                        "unit_stock_cost": format(unit_stock_cost, ".2f"),
                        "stock_cost_total": format(stock_cost_total, ".2f"),
                        "latest_layer_unit_cost": (
                            format(latest_layer_unit_cost, ".2f")
                            if latest_layer_unit_cost is not None
                            else None
                        ),
                        "base_price": round_money_to_int(v.base_price),
                    }
                )

            primary_photo = cast(
                ProductPhoto | None, product.primary_photos[0] if product.primary_photos else None
            )
            photo_url = (
                catalog_photo_url(
                    primary_photo.image, str(product.id), PhotoSource.GALLERY, str(primary_photo.id)
                )
                if primary_photo
                else None
            )
            product_list.append(
                {
                    "product_id": str(product.id),
                    "product_name": product.name,
                    "sku_code": product.sku_code,
                    "photo_url": request.build_absolute_uri(photo_url) if photo_url else None,
                    "variants": variant_list,
                }
            )

        return Response(
            {
                "warehouses": [{"id": str(w.id), "name": w.name} for w in warehouses],
                "products": product_list,
                "summary": {
                    "total_cogs_stock": round_money_to_int(total_cogs_stock),
                    "total_selling_price": round_money_to_int(total_selling_price),
                    "total_products": len(product_list),
                    "total_variants": total_variants,
                },
            }
        )


class StockMovementViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = StockMovementSerializer
    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=["get"])
    def closing(self, request: Request) -> Response:
        query = StockClosingQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        warehouse = query.validated_data.get("warehouse")
        rows = InventoryService().stock_closing_report(
            company_id=str(request.user.profile.company_id),
            month=query.validated_data["month"],
            warehouse_id=str(warehouse) if warehouse else None,
        )
        return Response(rows)

    def get_queryset(self) -> QuerySet:
        qs = (
            StockMovement.objects.filter(company=self.request.user.profile.company).select_related(
                "product_variant", "warehouse"
            )
            if self.request.user.is_authenticated
            else StockMovement.objects.none()
        )

        warehouse_id = self.request.query_params.get("warehouse")
        if warehouse_id:
            qs = qs.filter(warehouse_id=warehouse_id)

        product_variant_id = self.request.query_params.get("product_variant")
        if product_variant_id:
            qs = qs.filter(product_variant_id=product_variant_id)

        movement_type = self.request.query_params.get("movement_type")
        if movement_type:
            try:
                short_code = StockMovement.MovementType[movement_type].value
                qs = qs.filter(movement_type=short_code)
            except KeyError:
                qs = qs.filter(movement_type=movement_type)

        cdate_after = self.request.query_params.get("cdate_after")
        if cdate_after:
            qs = qs.filter(cdate__date__gte=cdate_after)

        cdate_before = self.request.query_params.get("cdate_before")
        if cdate_before:
            qs = qs.filter(cdate__date__lte=cdate_before)

        return qs.order_by("-cdate", "-pk")


class WarehouseViewSet(viewsets.ModelViewSet):
    queryset = Warehouse.objects.none()
    serializer_class = WarehouseSerializer
    permission_classes = [IsStaffOrReadOnly]

    def perform_create(self, serializer: Serializer) -> None:
        serializer.save(company=self.request.user.profile.company)

    def perform_destroy(self, instance: Warehouse) -> None:
        assert_no_stock_layers("warehouse", warehouse=instance)
        super().perform_destroy(instance)

    def get_queryset(self) -> QuerySet:
        if not self.request.user.is_authenticated:
            return Warehouse.objects.none()
        return active_unless_asked(
            Warehouse.objects.filter(company=self.request.user.profile.company), self
        ).order_by("pk")
