from typing import Any, Type

from django.db.models import QuerySet
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer

from apps.marketplace.models import (
    Brand,
    BusinessEntity,
    Marketplace,
    MarketplaceConnection,
)
from apps.marketplace.selectors import list_business_entities
from apps.marketplace.serializers import (
    BrandSerializer,
    BrandWriteSerializer,
    BusinessEntityCreateSerializer,
    BusinessEntitySerializer,
    BusinessEntityUpdateSerializer,
    MarketplaceConnectionSerializer,
    MarketplaceSerializer,
)
from apps.marketplace.services.business_entity_service import (
    create_business_entity,
    update_business_entity,
)
from core.models import UserProfile
from core.permissions import IsAdminRoleOrReadOnly

BRAND_NAME_TAKEN = "Brand with this name already exists for this company"


class MarketplaceViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Marketplace.objects.filter(is_active=True).order_by("pk")
    serializer_class = MarketplaceSerializer


class MarketplaceConnectionViewSet(viewsets.ModelViewSet):
    serializer_class = MarketplaceConnectionSerializer

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        profile = getattr(request.user, "profile", None)
        sets_cash_account = request.method not in SAFE_METHODS and "cash_account_id" in request.data
        if sets_cash_account and (profile is None or profile.role != UserProfile.ROLE_ADMIN):
            self.permission_denied(
                request, message="Only an admin can set a channel's cash account"
            )
        sets_warehouse = (
            request.method not in SAFE_METHODS and "default_warehouse_id" in request.data
        )
        if sets_warehouse and (profile is None or profile.role != UserProfile.ROLE_ADMIN):
            self.permission_denied(
                request, message="Only an admin can set a channel's default warehouse"
            )

    def get_queryset(self) -> QuerySet[MarketplaceConnection]:
        profile = getattr(self.request.user, "profile", None)
        if profile is None:
            return MarketplaceConnection.objects.none()
        return MarketplaceConnection.objects.filter(company=profile.company).order_by("pk")

    def perform_create(self, serializer: MarketplaceConnectionSerializer) -> None:
        user = self.request.user
        profile = getattr(user, "profile", None) if user.is_authenticated else None
        company = profile.company if profile else None
        serializer.save(company=company)

    @action(detail=True, methods=["post"])
    def toggle_active(self, request: Request, pk: str | None = None) -> Response:
        conn = self.get_object()
        conn.is_active = not conn.is_active
        conn.save()
        return Response(self.get_serializer(conn).data)


class BrandViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminRoleOrReadOnly]
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_serializer_class(self) -> Type[Serializer]:
        if self.action in ("create", "update", "partial_update"):
            return BrandWriteSerializer
        return BrandSerializer

    def get_queryset(self) -> QuerySet[Brand]:
        if not self.request.user.is_authenticated:
            return Brand.objects.none()
        qs = Brand.objects.filter(company=self.request.user.profile.company).order_by("name")
        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(name__icontains=search)
        return qs

    def perform_create(self, serializer: BrandWriteSerializer) -> None:
        serializer.save(company=self.request.user.profile.company)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        from django.db import IntegrityError

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            self.perform_create(serializer)
        except IntegrityError:
            return Response(
                {"error": BRAND_NAME_TAKEN},
                status=status.HTTP_400_BAD_REQUEST,
            )
        read_serializer = BrandSerializer(serializer.instance)
        return Response(read_serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        from django.db import IntegrityError

        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        try:
            self.perform_update(serializer)
        except IntegrityError:
            return Response(
                {"error": BRAND_NAME_TAKEN},
                status=status.HTTP_400_BAD_REQUEST,
            )
        read_serializer = BrandSerializer(serializer.instance)
        return Response(read_serializer.data)


class BusinessEntityViewSet(viewsets.ModelViewSet):
    serializer_class = BusinessEntitySerializer
    permission_classes = [IsAdminRoleOrReadOnly]
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self) -> QuerySet[BusinessEntity]:
        return list_business_entities(
            self.request.user.profile.company, self.request.query_params.get("search")
        )

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = BusinessEntityCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        entity = create_business_entity(request.user.profile.company, **serializer.validated_data)
        return Response(BusinessEntitySerializer(entity).data, status=status.HTTP_201_CREATED)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        # Without partial, a form-encoded PATCH that omits is_active reads it as False.
        serializer = BusinessEntityUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        entity = update_business_entity(
            request.user.profile.company, instance.pk, serializer.validated_data
        )
        return Response(BusinessEntitySerializer(entity).data)
