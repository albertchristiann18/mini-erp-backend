from datetime import date
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db.models import ProtectedError, QuerySet
from django.http import FileResponse, Http404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    PermissionDenied,
    ValidationError as DRFValidationError,
)
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.finance.cogs_register_selectors import (
    cogs_endorse_listing,
    cogs_sales_listing,
    cogs_sales_rows,
)
from apps.finance.financial_position_report import financial_position_report
from apps.finance.models import (
    AccountsPayable,
    AccountsReceivable,
    CashAccount,
    RecapTransaction,
    Subcategory,
)
from apps.finance.performance_report import pnl_performance_report
from apps.finance.report_selectors import pnl_report
from apps.finance.selectors import (
    list_cash_accounts,
    list_finance_scopes,
    list_subcategories,
    period_header,
    recap_listing,
)
from apps.finance.serializers import (
    AccountsPayableSerializer,
    AccountsReceivableSerializer,
    BalanceSheetSerializer,
    CashAccountSerializer,
    CashFlowSerializer,
    CloseCheckSerializer,
    ClosePeriodSerializer,
    CogsQuerySerializer,
    CogsReportSerializer,
    CogsSalesQuerySerializer,
    CompanyCutoffSerializer,
    DashboardKPIQuerySerializer,
    DashboardKPISerializer,
    HeldShopeeOrderFixSerializer,
    IncomeStatementSerializer,
    OpeningsPeriodSerializer,
    OpeningsUploadSerializer,
    OpeningsWriteSerializer,
    PnlPerformanceQuerySerializer,
    RecapBalanceRowSerializer,
    RecapQuerySerializer,
    RecapRowSerializer,
    RecapWriteSerializer,
    RecordPaymentSerializer,
    ReportQuerySerializer,
    SettleReceivableSerializer,
    ShopeeIncomeHoldResolveSerializer,
    ShopeeOrderUploadSerializer,
    StockMovementReportSerializer,
    SubcategorySerializer,
)
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.dashboard_service import dashboard_kpis
from apps.finance.services.openings_service import get_openings, save_openings
from apps.finance.services.openings_upload_service import MAX_UPLOAD_BYTES, upload_openings
from apps.finance.services.period_close_checks import check_period_close
from apps.finance.services.period_close_service import close_period, reopen_period
from apps.finance.services.period_service import period_bounds
from apps.finance.services.recap_service import (
    create_recap,
    delete_recap,
    shopee_withdrawal_warning,
    update_recap,
)
from apps.finance.services.report_service import ReportService
from apps.finance.services.shopee_income_resolution_service import resolve_income_hold
from apps.finance.services.shopee_income_upload_service import (
    list_income_holds,
    upload_income,
)
from apps.finance.services.shopee_order_upload_service import (
    fix_held_orders,
    list_held_orders,
    upload_orders,
)
from apps.finance.services.shopee_saldo_upload_service import upload_saldo
from apps.finance.services.stock_report_service import StockReportService
from apps.finance.services.subcategory_service import (
    create_subcategory,
    delete_subcategory,
    update_subcategory,
)
from apps.marketplace.models import BusinessEntity
from apps.marketplace.selectors import get_company_entity
from core.models import Company, UserProfile
from core.permissions import (
    IsAdminRoleOrReadOnly,
    IsFinanceRoleOrReadOnly,
    IsStaffOrReadOnly,
)
from core.private_media import local_file_response
from core.selectors import get_or_not_found

MAX_OPENINGS_REQUEST_BYTES = MAX_UPLOAD_BYTES + 64 * 1024  # Multipart fields and framing.


class DashboardKPIView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        query = DashboardKPIQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(dashboard_kpis(request.user.profile.company, **query.validated_data))


class CogsRegisterView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request, register: str) -> Response:
        query_class = CogsSalesQuerySerializer if register == "sales" else CogsQuerySerializer
        query = query_class(data=request.query_params)
        query.is_valid(raise_exception=True)
        selector = cogs_sales_listing if register == "sales" else cogs_endorse_listing
        listing = selector(request.user.profile.company, query.validated_data)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(listing.pop("rows"), request)
        if register == "sales":
            statuses = {item["entity"]: item["status"] for item in listing["statuses"]}
            page = cogs_sales_rows(page, statuses)
        response = paginator.get_paginated_response(page)
        response.data.update(listing)
        return response


class FinancialPositionView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        query = ReportQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(
            financial_position_report(request.user.profile.company, query.validated_data)
        )


class PnlReportView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request, report: str) -> Response:
        query = ReportQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = pnl_report(
            request.user.profile.company, query.validated_data, details=report == "sales-expenses"
        )
        if report == "income-statement":
            result.pop("channels")
            result.pop("expenses")
        else:
            result.pop("lines")
        return Response(result)


class PnlPerformanceView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        query = PnlPerformanceQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response(pnl_performance_report(request.user.profile.company, query.validated_data))


class HeldShopeeOrderView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        return Response(list_held_orders(request.user.profile.company))


class HeldShopeeOrderFixView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def post(self, request: Request) -> Response:
        serializer = HeldShopeeOrderFixSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(fix_held_orders(request.user.profile.company, **serializer.validated_data))


class ShopeeOrderUploadView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]
    parser_classes = [MultiPartParser]

    def post(self, request: Request) -> Response:
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return Response({"file": "Provide a valid upload content length."}, status=411)
        if length > MAX_OPENINGS_REQUEST_BYTES:
            return Response({"file": "The upload request exceeds the supported size."}, status=413)
        serializer = ShopeeOrderUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(self.upload(request.user.profile.company, **serializer.validated_data))

    def upload(self, company: Company, channel: str, file: UploadedFile) -> dict[str, Any]:
        return upload_orders(company, channel, file)


class ShopeeIncomeUploadView(ShopeeOrderUploadView):
    def upload(self, company: Company, channel: str, file: UploadedFile) -> dict[str, Any]:
        return upload_income(company, channel, file)


class ShopeeSaldoUploadView(ShopeeOrderUploadView):
    def upload(self, company: Company, channel: str, file: UploadedFile) -> dict[str, Any]:
        return upload_saldo(company, channel, file)


class ShopeeIncomeHoldsView(APIView):
    def get(self, request: Request) -> Response:
        permission = IsFinanceRoleOrReadOnly()
        if (
            not permission.has_permission(request, self)
            or request.user.profile.role not in permission.write_roles
        ):
            self.permission_denied(request)
        return Response(list_income_holds(request.user.profile.company))


class ShopeeIncomeHoldResolveView(APIView):
    permission_classes = [IsAdminRoleOrReadOnly]

    def post(self, request: Request, hold_id: str) -> Response:
        serializer = ShopeeIncomeHoldResolveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            resolve_income_hold(request.user.profile.company, hold_id, **serializer.validated_data)
        )


class AccountsPayableViewSet(viewsets.ModelViewSet):
    serializer_class = AccountsPayableSerializer
    http_method_names = ["get", "patch", "post"]
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet:
        if not self.request.user.is_authenticated:
            return AccountsPayable.objects.none()
        return AccountsPayable.objects.filter(
            company=self.request.user.profile.company
        ).select_related("purchase_order")

    @action(detail=True, methods=["get"], url_path=r"payments/(?P<payment_id>[^/.]+)/proof-file")
    def download_proof_file(
        self, request: Request, pk: str | None = None, payment_id: str = ""
    ) -> FileResponse:
        if settings.MEDIA_STORAGE != "local" or getattr(request.user, "profile", None) is None:
            raise Http404

        payable: AccountsPayable = self.get_object()
        payment = get_or_not_found(
            payable.payments.all(),
            "Payment not found.",
            pk=payment_id,
            company_id=getattr(payable, "company_id"),
        )
        return local_file_response(payment.proof_file, as_attachment=True)

    @action(
        detail=True,
        methods=["post"],
        url_path="record-payment",
        permission_classes=[IsStaffOrReadOnly | IsFinanceRoleOrReadOnly],
    )
    def record_payment(self, request: Request, pk: str | None = None) -> Response:
        """POST /accounts-payable/{id}/record-payment/"""
        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        permission = (
            IsFinanceRoleOrReadOnly()
            if "request_id" in serializer.validated_data
            else IsStaffOrReadOnly()
        )
        if not permission.has_permission(request, self):
            self.permission_denied(request)
        payable = self.get_object()

        try:
            service = AccountsPayableService()
            payment = service.record_payment(payable, serializer.validated_data)
            amount = (
                f"{payment.amount:.2f}"
                if "request_id" in serializer.validated_data
                else payment.amount
            )
            return Response(
                {"id": str(payment.id), "amount": amount},
                status=status.HTTP_201_CREATED,
            )
        except ValidationError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class AccountsReceivableViewSet(viewsets.ModelViewSet):
    serializer_class = AccountsReceivableSerializer
    http_method_names = ["get", "patch", "post"]
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self) -> QuerySet:
        if not self.request.user.is_authenticated:
            return AccountsReceivable.objects.none()
        return AccountsReceivable.objects.filter(
            company=self.request.user.profile.company
        ).select_related("sales_order")

    @action(detail=True, methods=["post"])
    def settle(self, request: Request, pk: str | None = None) -> Response:
        """POST /accounts-receivable/{id}/settle/"""
        receivable = self.get_object()
        serializer = SettleReceivableSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            service = AccountsPayableService()
            service.settle_receivable(receivable, serializer.validated_data)
            return Response(
                AccountsReceivableSerializer(receivable).data,
                status=status.HTTP_200_OK,
            )
        except ValidationError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class ReportViewSet(viewsets.ViewSet):
    """All report endpoints — read only."""

    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=["get"], url_path="income-statement")
    def income_statement(self, request: Request) -> Response:
        """GET /reports/income-statement/?start_date=&end_date="""
        company_id = str(request.user.profile.company.id)
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")
        if not start_date or not end_date:
            return Response(
                {"error": "start_date and end_date are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = ReportService().income_statement(
            company_id, date.fromisoformat(start_date), date.fromisoformat(end_date)
        )
        return Response(IncomeStatementSerializer(data).data)

    @action(detail=False, methods=["get"], url_path="balance-sheet")
    def balance_sheet(self, request: Request) -> Response:
        """GET /reports/balance-sheet/?as_of_date="""
        company_id = str(request.user.profile.company.id)
        as_of_date = request.query_params.get("as_of_date")
        if not as_of_date:
            return Response(
                {"error": "as_of_date is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = ReportService().balance_sheet(company_id, date.fromisoformat(as_of_date))
        return Response(BalanceSheetSerializer(data).data)

    @action(detail=False, methods=["get"], url_path="cash-flow")
    def cash_flow(self, request: Request) -> Response:
        """GET /reports/cash-flow/?start_date=&end_date="""
        company_id = str(request.user.profile.company.id)
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")
        if not start_date or not end_date:
            return Response(
                {"error": "start_date and end_date are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = ReportService().cash_flow_statement(
            company_id, date.fromisoformat(start_date), date.fromisoformat(end_date)
        )
        return Response(CashFlowSerializer(data).data)

    @action(detail=False, methods=["get"])
    def dashboard(self, request: Request) -> Response:
        """GET /reports/dashboard/"""
        company_id = str(request.user.profile.company.id)
        data = ReportService().dashboard_kpis(company_id)
        return Response(DashboardKPISerializer(data).data)

    @action(detail=False, methods=["get"], url_path="stock-movement")
    def stock_movement(self, request: Request) -> Response:
        """GET /reports/stock-movement/?start_date=&end_date=&warehouse_id=&variant_id="""
        company_id = str(request.user.profile.company.id)
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")
        if not start_date or not end_date:
            return Response(
                {"error": "start_date and end_date are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = StockReportService().stock_movement_report(
            company_id=company_id,
            start_date=date.fromisoformat(start_date),
            end_date=date.fromisoformat(end_date),
            warehouse_id=request.query_params.get("warehouse_id"),
            product_variant_id=request.query_params.get("variant_id"),
        )
        return Response(StockMovementReportSerializer(data, many=True).data)

    @action(detail=False, methods=["get"])
    def cogs(self, request: Request) -> Response:
        """GET /reports/cogs/?start_date=&end_date=&sales_order_id="""
        company_id = str(request.user.profile.company.id)
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")
        if not start_date or not end_date:
            return Response(
                {"error": "start_date and end_date are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = StockReportService().cogs_report(
            company_id=company_id,
            start_date=date.fromisoformat(start_date),
            end_date=date.fromisoformat(end_date),
            sales_order_id=request.query_params.get("sales_order_id"),
        )
        return Response(CogsReportSerializer(data, many=True).data)


class FinanceScopesView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        return Response(list_finance_scopes(request.user.profile.company))


class CompanyCutoffView(APIView):
    permission_classes = [IsAdminRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        return Response(CompanyCutoffSerializer(request.user.profile.company).data)

    def put(self, request: Request) -> Response:
        serializer = CompanyCutoffSerializer(request.user.profile.company, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class CashAccountViewSet(viewsets.ModelViewSet):
    serializer_class = CashAccountSerializer
    permission_classes = [IsAdminRoleOrReadOnly]

    def get_queryset(self) -> QuerySet[CashAccount]:
        return list_cash_accounts(
            self.request.user.profile.company, self.request.query_params.get("entity")
        )

    def perform_create(self, serializer: CashAccountSerializer) -> None:
        serializer.save(company=self.request.user.profile.company)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {"error": "Account is in use — archive it instead"},
                status=status.HTTP_409_CONFLICT,
            )


class CloseCheckView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def get(self, request: Request) -> Response:
        if request.user.profile.role not in (UserProfile.ROLE_ADMIN, UserProfile.ROLE_FINANCE):
            raise PermissionDenied()
        serializer = CloseCheckSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        company = request.user.profile.company
        entity = get_company_entity(company, data["scope"].partition(":")[2])
        try:
            period_bounds(company, data["period"])
        except ValueError as error:
            raise DRFValidationError({"period": "Period must have valid cutoff dates"}) from error
        return Response(check_period_close(company, entity, data["period"]))


class ClosePeriodView(APIView):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def post(self, request: Request) -> Response:
        serializer = ClosePeriodSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        company = request.user.profile.company
        entity = get_company_entity(company, data["entity"])
        balances = [(row["account"], row["amount"]) for row in data["statement_balances"]]
        _, warnings = close_period(
            entity, data["period"], request.user, balances, data["confirm_empty"]
        )
        return Response(
            {
                **period_header(company, f"entity:{entity.id}", data["period"], [entity]),
                "warnings": warnings,
            }
        )


class ReopenPeriodView(APIView):
    permission_classes = [IsAdminRoleOrReadOnly]

    def post(self, request: Request) -> Response:
        serializer = OpeningsPeriodSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        entity = get_company_entity(
            request.user.profile.company, serializer.validated_data["entity"]
        )
        reopen_period(entity, serializer.validated_data["period"])
        return Response(status=status.HTTP_200_OK)


class OpeningsViewSet(viewsets.ViewSet):
    permission_classes = [IsAdminRoleOrReadOnly]

    def _validated_openings_data(
        self, request: Request, serializer: OpeningsPeriodSerializer
    ) -> tuple[BusinessEntity, dict[str, Any]]:
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        entity = get_company_entity(request.user.profile.company, data["entity"])
        return entity, data

    def list(self, request: Request) -> Response:
        """GET /finance/openings/?entity=<id> — has_openings false is the 'Set up openings' gate."""
        entity = get_company_entity(
            request.user.profile.company, request.query_params.get("entity")
        )
        return Response(get_openings(entity))

    def create(self, request: Request) -> Response:
        entity, data = self._validated_openings_data(
            request, OpeningsWriteSerializer(data=request.data)
        )
        result, created = save_openings(entity, data["period"], True, [], {}, request.user)
        return Response(result, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @action(detail=False, methods=["post"], parser_classes=[MultiPartParser])
    def upload(self, request: Request) -> Response:
        try:
            content_length = int(request.META.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            content_length = 0
        if content_length <= 0:
            return Response(
                {"file": "Provide a valid upload content length."},
                status=status.HTTP_411_LENGTH_REQUIRED,
            )
        if content_length > MAX_OPENINGS_REQUEST_BYTES:
            return Response(
                {"file": "The upload request exceeds the supported size."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        entity, data = self._validated_openings_data(
            request, OpeningsUploadSerializer(data=request.data)
        )
        result, created = upload_openings(
            entity, data["period"], data["file"], data.get("cash_account"), request.user
        )
        return Response(result, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class SubcategoryViewSet(viewsets.ModelViewSet):
    serializer_class = SubcategorySerializer
    permission_classes = [IsFinanceRoleOrReadOnly]
    http_method_names = ["get", "post", "patch", "delete"]

    def get_queryset(self) -> QuerySet[Subcategory]:
        params = self.request.query_params
        is_active = params.get("is_active")
        return list_subcategories(
            self.request.user.profile.company,
            params.get("category"),
            None if is_active is None else is_active.lower() == "true",
        )

    def perform_create(self, serializer: SubcategorySerializer) -> None:
        serializer.instance = create_subcategory(
            self.request.user.profile.company, serializer.validated_data
        )

    def perform_update(self, serializer: SubcategorySerializer) -> None:
        serializer.instance = update_subcategory(serializer.instance, serializer.validated_data)

    def perform_destroy(self, instance: Subcategory) -> None:
        delete_subcategory(instance)


class RecapViewSet(viewsets.ViewSet):
    permission_classes = [IsFinanceRoleOrReadOnly]

    def _row(self, request: Request, pk: str) -> RecapTransaction:
        return get_or_not_found(
            RecapTransaction.objects.select_related("cash_account__business_entity", "subcategory"),
            "Recap transaction not found",
            id=pk,
            company=request.user.profile.company,
        )

    def list(self, request: Request) -> Response:
        """GET /finance/recap/?scope=&period=[&date_from&date_to&account&category&subcategory&direction]"""
        from apps.finance.recap_snapshots import frozen_recap_listing

        query = RecapQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        listing = frozen_recap_listing(request.user.profile.company, query.validated_data)
        frozen = listing is not None
        if listing is None:
            listing = recap_listing(request.user.profile.company, query.validated_data)
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(listing.pop("rows"), request)
        row_serializer = (
            RecapRowSerializer if listing["opening"] is None else RecapBalanceRowSerializer
        )
        rows = page if frozen else row_serializer(page, many=True).data
        response = paginator.get_paginated_response(rows)
        response.data.update(listing)
        return response

    def create(self, request: Request) -> Response:
        serializer = RecapWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        row = create_recap(request.user.profile.company, serializer.validated_data)
        data = RecapRowSerializer(row).data
        warning = shopee_withdrawal_warning(row)
        if warning:
            data["warnings"] = [warning]
        return Response(data, status=status.HTTP_201_CREATED)

    def partial_update(self, request: Request, pk: str) -> Response:
        serializer = RecapWriteSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        row = update_recap(self._row(request, pk), serializer.validated_data)
        data = RecapRowSerializer(row).data
        warning = shopee_withdrawal_warning(row)
        if warning:
            data["warnings"] = [warning]
        return Response(data)

    def destroy(self, request: Request, pk: str) -> Response:
        delete_recap(self._row(request, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)
