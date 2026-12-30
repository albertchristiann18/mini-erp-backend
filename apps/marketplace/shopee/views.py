import json
import logging
import re

from django.db.models import QuerySet
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from apps.marketplace.shopee.models import ShopeeShop, ShopeeSyncLog, ShopeeWebhookLog
from apps.marketplace.shopee.serializers import (
    ShopeeShopSerializer,
    ShopeeSyncLogSerializer,
    ShopeeWebhookLogSerializer,
)
from apps.marketplace.shopee.utils import verify_webhook_signature
from apps.marketplace.shopee.webhook_handler import WebhookProcessor
from core.permissions import IsStaffOrReadOnly

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def shopee_webhook(request: HttpRequest) -> JsonResponse:
    """
    Receive Shopee webhook events.
    URL: POST /shopee/webhook/
    """
    raw_body = request.body

    try:
        payload = json.loads(raw_body.decode())
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        return JsonResponse({"error": "invalid json"}, status=400)

    shop_id = payload.get("shop_id") or payload.get("shopid")
    event_code = payload.get("code", 0)
    shopee_signature = request.headers.get("Authorization", "")

    # Only an int or a digit string that fits a BigIntegerField may reach the query.
    shop_id_text = str(shop_id) if type(shop_id) in (int, str) else ""
    shop = None
    if re.fullmatch(r"[0-9]{1,19}", shop_id_text) and int(shop_id_text) < 2**63:
        shop = ShopeeShop.objects.filter(shop_id=int(shop_id_text), is_active=True).first()

    if shop is None or not verify_webhook_signature(
        shop.partner_key, request.build_absolute_uri(), raw_body, shopee_signature
    ):
        logger.warning(
            f"Shopee webhook refused (shop_id={shop_id_text[:64]!r}, found={shop is not None})"
        )
        return JsonResponse({"error": "invalid signature"}, status=401)

    log = ShopeeWebhookLog.objects.create(
        shop_id=shop.shop_id,
        event_code=event_code,
        payload=payload,
        signature=shopee_signature,
        processed=False,
    )

    processor = WebhookProcessor()
    processor.process(log)

    return JsonResponse({"message": "ok"})


class ShopeeShopViewSet(viewsets.ModelViewSet):
    serializer_class = ShopeeShopSerializer
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet[ShopeeShop]:
        profile = getattr(self.request.user, "profile", None)
        if not profile:
            return ShopeeShop.objects.none()
        return ShopeeShop.objects.filter(company=profile.company).order_by("pk")

    @action(detail=True, methods=["post"], url_path="refresh-token")
    def refresh_token(self, request: Request, pk: str | None = None) -> Response:
        shop = self.get_object()
        from apps.marketplace.shopee.client import ShopeeAPIError, ShopeeClient

        try:
            client = ShopeeClient(shop)
            client.refresh_access_token()
            return Response({"message": "Token refreshed"})
        except ShopeeAPIError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="sync-orders")
    def sync_orders(self, request: Request, pk: str | None = None) -> Response:
        shop = self.get_object()
        from apps.marketplace.shopee.order_sync import ShopeeOrderSyncer

        try:
            count = ShopeeOrderSyncer(shop).sync_recent_orders()
            return Response({"synced": count})
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=["post"], url_path="sync-stock")
    def sync_stock(self, request: Request, pk: str | None = None) -> Response:
        shop = self.get_object()
        from apps.marketplace.shopee.stock_sync import ShopeeStockSyncService

        try:
            service = ShopeeStockSyncService()
            result = service.sync_all_variants(shop)
            return Response({"updated": result["success"]})
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=["post"], url_path="shipping-document")
    def shipping_document(self, request: Request, pk: str | None = None) -> Response:
        shop = self.get_object()
        order_sns = request.data.get("order_sns", [])
        if not isinstance(order_sns, list) or not order_sns:
            return Response(
                {"error": "order_sns must be a non-empty list"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from apps.marketplace.shopee.client import ShopeeAPIError, ShopeeClient

        try:
            client = ShopeeClient(shop)
            result = client.get_shipping_document_result(order_sns)
            return Response(result)
        except ShopeeAPIError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ShopeeWebhookLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ShopeeWebhookLogSerializer
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet[ShopeeWebhookLog]:
        profile = getattr(self.request.user, "profile", None)
        if not profile:
            return ShopeeWebhookLog.objects.none()
        qs = ShopeeWebhookLog.objects.filter(
            shop_id__in=ShopeeShop.objects.filter(company=profile.company).values_list(
                "shop_id", flat=True
            )
        ).order_by("-cdate", "-pk")
        shop_id = self.request.query_params.get("shop_id")
        processed = self.request.query_params.get("processed")
        if shop_id:
            qs = qs.filter(shop_id=shop_id)
        if processed is not None:
            qs = qs.filter(processed=processed.lower() == "true")
        return qs


class ShopeeSyncLogViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ShopeeSyncLog.objects.all().order_by("-started_at", "-pk")
    serializer_class = ShopeeSyncLogSerializer
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet[ShopeeSyncLog]:
        profile = getattr(self.request.user, "profile", None)
        if not profile:
            return ShopeeSyncLog.objects.none()
        logs: QuerySet[ShopeeSyncLog] = super().get_queryset()
        return logs.filter(shop__company=profile.company)
