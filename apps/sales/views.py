from datetime import date, datetime, time, timedelta
from typing import Any, Type

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.db.models.functions import Coalesce
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer

from apps.finance.serializers import OccurredAtSerializer
from apps.finance.services.period_service import COMPANY_TZ
from apps.marketplace.selectors import get_company_channel
from apps.sales.models import SalesOrder, SalesReturn
from apps.sales.selectors import filter_by_platform, sales_order_summary
from apps.sales.serializers import (
    SalesOrderCreateSerializer,
    SalesOrderDetailSerializer,
    SalesOrderListSerializer,
    SalesOrderPaymentSerializer,
    SalesOrderQuerySerializer,
    SalesOrderUpdateSerializer,
    SalesReturnCreateSerializer,
    SalesReturnRefundDateSerializer,
    SalesReturnSerializer,
)
from apps.sales.services.manual_payment_service import record_manual_payment
from apps.sales.services.sales_service import SalesOrderService, SalesReturnService
from core.permissions import IsFinanceRoleOrReadOnly, IsStaffOrReadOnly


class SalesOrderPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class SalesOrderViewSet(viewsets.ModelViewSet):
    queryset = SalesOrder.objects.none()
    http_method_names = ["get", "post", "patch"]
    permission_classes = [IsStaffOrReadOnly]
    pagination_class = SalesOrderPagination

    def get_serializer_class(self) -> Type[Serializer]:
        if self.action == "create":
            return SalesOrderCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return SalesOrderUpdateSerializer
        elif self.action == "list":
            return SalesOrderListSerializer
        else:
            return SalesOrderDetailSerializer

    def get_queryset(self) -> QuerySet[SalesOrder]:
        if not self.request.user.is_authenticated:
            return SalesOrder.objects.none()
        qs = SalesOrder.objects.filter(company=self.request.user.profile.company)
        # blank parameters mean "no filter", so they are dropped before validation
        query = SalesOrderQuerySerializer(
            data={key: value for key, value in self.request.query_params.items() if value}
        )
        query.is_valid(raise_exception=True)
        status_filter = query.validated_data.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)
        platform = query.validated_data.get("platform")
        if platform:
            qs = filter_by_platform(qs, platform)
        channel_id = self.request.query_params.get("sales_channel")
        if channel_id:
            company = self.request.user.profile.company
            qs = qs.filter(sales_channel=get_company_channel(company, channel_id))
        if self.action in ("list", "retrieve"):
            qs = qs.select_related("sales_channel", "warehouse")
        date_from = query.validated_data.get("date_from")
        date_to = query.validated_data.get("date_to")
        if date_from:
            start = datetime.combine(date_from, time.min, tzinfo=COMPANY_TZ)
            qs = qs.filter(order_date__gte=start)
        # date.max has no next day, and no upper bound means the same thing
        if date_to and date_to < date.max:
            end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=COMPANY_TZ)
            qs = qs.filter(order_date__lt=end)
        return qs  # type: ignore[no-any-return]

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = self.filter_queryset(self.get_queryset()).order_by("-order_date", "-pk")
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request: Request) -> Response:
        return Response(sales_order_summary(self.filter_queryset(self.get_queryset())))

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            orders = serializer.save()
            data = SalesOrderDetailSerializer(orders, many=True).data
            return Response(
                data[0] if len(data) == 1 else {"orders": data}, status=status.HTTP_201_CREATED
            )
        except ValidationError as e:
            return Response(
                getattr(e, "message_dict", {"error": e.messages}),
                status=status.HTTP_400_BAD_REQUEST,
            )

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        serializer = SalesOrderDetailSerializer(instance)
        return Response(serializer.data)

    @action(
        detail=True,
        methods=["post"],
        url_path="record-payment",
        permission_classes=[IsFinanceRoleOrReadOnly],
    )
    def record_payment(self, request: Request, pk: Any = None) -> Response:
        order = self.get_object()
        serializer = SalesOrderPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = record_manual_payment(order, **serializer.validated_data)
        return Response(SalesOrderDetailSerializer(order).data)

    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            service = SalesOrderService()
            so = service.update_sales_order(instance, serializer.validated_data)
            return Response(SalesOrderDetailSerializer(so).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"])
    def confirm(self, request: Request, pk: Any = None) -> Response:
        so = self.get_object()
        serializer = OccurredAtSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            service = SalesOrderService()
            so = service.confirm_order_at(so, **serializer.validated_data)
            return Response(SalesOrderDetailSerializer(so).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"])
    def cancel(self, request: Request, pk: Any = None) -> Response:
        so = self.get_object()
        serializer = OccurredAtSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            service = SalesOrderService()
            so = service.cancel_order_at(so, **serializer.validated_data)
            return Response(SalesOrderDetailSerializer(so).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)


class SalesReturnViewSet(viewsets.ModelViewSet):
    queryset = SalesReturn.objects.none()
    http_method_names = ["get", "post", "patch"]
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet:
        if not self.request.user.is_authenticated:
            return SalesReturn.objects.none()
        return SalesReturn.objects.filter(company=self.request.user.profile.company)

    def get_serializer_class(self) -> Type[Serializer]:
        if self.action == "create":
            return SalesReturnCreateSerializer
        return SalesReturnSerializer

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # return_date stays empty until receipt, so an open return sorts by its creation.
        queryset = self.filter_queryset(self.get_queryset()).order_by(
            Coalesce("return_date", "cdate").desc(), "-pk"
        )
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = SalesReturnSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = SalesReturnSerializer(queryset, many=True)
        return Response(serializer.data)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        serializer = SalesReturnSerializer(instance)
        return Response(serializer.data)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            sales_order = SalesOrder.objects.get(
                id=serializer.validated_data["sales_order_id"],
                company=request.user.profile.company,
            )
            service = SalesReturnService()
            sales_return = service.create_return(
                sales_order,
                {
                    "reason": serializer.validated_data.get("reason", ""),
                    "refund_amount": serializer.validated_data.get("refund_amount", 0),
                    "note": serializer.validated_data.get("note", ""),
                    "items": serializer.validated_data["items"],
                },
            )
            return Response(
                SalesReturnSerializer(sales_return).data, status=status.HTTP_201_CREATED
            )
        except SalesOrder.DoesNotExist:
            return Response({"error": "Sales order not found."}, status=status.HTTP_404_NOT_FOUND)
        except ValidationError as e:
            return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"])
    def receive(self, request: Request, pk: Any = None) -> Response:
        sales_return = self.get_object()
        serializer = OccurredAtSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            service = SalesReturnService()
            sales_return = service.receive_return(sales_return, **serializer.validated_data)
            return Response(SalesReturnSerializer(sales_return).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    @action(
        detail=True,
        methods=["patch"],
        url_path="refund-date",
        permission_classes=[IsFinanceRoleOrReadOnly],
    )
    def refund_date(self, request: Request, pk: Any = None) -> Response:
        sales_return = self.get_object()
        serializer = SalesReturnRefundDateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            sales_return = SalesReturnService().correct_refund_date(
                sales_return, serializer.validated_data["refund_date"]
            )
            return Response(SalesReturnSerializer(sales_return).data)
        except ValidationError:
            return Response(
                {"error": "Unable to correct refund date."}, status=status.HTTP_400_BAD_REQUEST
            )
