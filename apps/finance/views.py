from datetime import date
from typing import Any, Type

from django.core.exceptions import ValidationError
from django.db.models import ProtectedError, QuerySet
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.views import APIView

from apps.finance.models import (
    AccountsPayable,
    AccountsReceivable,
    CashAccount,
    CashTransaction,
    Expense,
    ExpenseCategory,
)
from apps.finance.selectors import list_cash_accounts
from apps.finance.serializers import (
    AccountsPayableSerializer,
    AccountsReceivableSerializer,
    BalanceSheetSerializer,
    CashAccountSerializer,
    CashFlowSerializer,
    CashTransactionSerializer,
    CogsReportSerializer,
    CompanyCutoffSerializer,
    DashboardKPISerializer,
    ExpenseCategorySerializer,
    ExpenseListSerializer,
    ExpenseSerializer,
    ExpenseSummarySerializer,
    IncomeStatementSerializer,
    OpeningsPeriodSerializer,
    OpeningsUploadSerializer,
    OpeningsWriteSerializer,
    RecordPaymentSerializer,
    SettleReceivableSerializer,
    StockMovementReportSerializer,
)
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.services.expense_service import ExpenseService
from apps.finance.services.openings_service import get_openings, save_openings
from apps.finance.services.openings_upload_service import MAX_UPLOAD_BYTES, upload_openings
from apps.finance.services.report_service import ReportService
from apps.finance.services.stock_report_service import StockReportService
from apps.marketplace.models import BusinessEntity
from apps.marketplace.selectors import get_company_entity
from core.permissions import IsAdminRoleOrReadOnly, IsStaffOrReadOnly

MAX_OPENINGS_REQUEST_BYTES = MAX_UPLOAD_BYTES + 64 * 1024  # Multipart fields and framing.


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

    @action(detail=True, methods=["post"], url_path="record-payment")
    def record_payment(self, request: Request, pk: str | None = None) -> Response:
        """POST /accounts-payable/{id}/record-payment/"""
        payable = self.get_object()
        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            service = AccountsPayableService()
            payment = service.record_payment(payable, serializer.validated_data)
            return Response(
                {"id": str(payment.id), "amount": payment.amount},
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


class ExpenseCategoryViewSet(viewsets.ModelViewSet):
    queryset = ExpenseCategory.objects.all()
    serializer_class = ExpenseCategorySerializer
    http_method_names = ["get", "post", "patch"]
    permission_classes = [IsStaffOrReadOnly]


class ExpenseViewSet(viewsets.ModelViewSet):
    queryset = Expense.objects.none()
    http_method_names = ["get", "post", "patch", "delete"]
    permission_classes = [IsStaffOrReadOnly]

    def get_serializer_class(self) -> Type[Serializer]:
        if self.action == "list":
            return ExpenseListSerializer
        if self.action == "summary":
            return ExpenseSummarySerializer
        return ExpenseSerializer

    def get_queryset(self) -> QuerySet[Expense]:
        if not self.request.user.is_authenticated:
            return Expense.objects.none()
        qs = Expense.objects.filter(company=self.request.user.profile.company).select_related(
            "category"
        )
        category = self.request.query_params.get("category")
        start_date = self.request.query_params.get("start_date")
        end_date = self.request.query_params.get("end_date")

        if category:
            qs = qs.filter(category_id=category)
        if start_date:
            qs = qs.filter(expense_date__gte=start_date)
        if end_date:
            qs = qs.filter(expense_date__lte=end_date)
        return qs  # type: ignore[no-any-return]

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        service = ExpenseService()
        expense = service.create_expense(serializer.validated_data)
        return Response(ExpenseSerializer(expense).data, status=status.HTTP_201_CREATED)

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        serializer = self.get_serializer(
            instance, data=request.data, partial=kwargs.pop("partial", False)
        )
        serializer.is_valid(raise_exception=True)
        service = ExpenseService()
        expense = service.update_expense(instance, serializer.validated_data)
        return Response(ExpenseSerializer(expense).data)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        service = ExpenseService()
        service.delete_expense(instance)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CashTransactionViewSet(viewsets.ModelViewSet):
    """CRUD for CashTransaction. Supports filtering by transaction_type, category, date range."""

    serializer_class = CashTransactionSerializer
    permission_classes = [IsStaffOrReadOnly]
    http_method_names = ["get", "post", "patch", "delete"]

    def get_queryset(self) -> QuerySet:
        if not self.request.user.is_authenticated:
            return CashTransaction.objects.none()
        qs = CashTransaction.objects.filter(company=self.request.user.profile.company)
        tx_type = self.request.query_params.get("transaction_type")
        category = self.request.query_params.get("category")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")
        if tx_type:
            qs = qs.filter(transaction_type=tx_type)
        if category:
            qs = qs.filter(category=category)
        if date_from:
            qs = qs.filter(transaction_date__gte=date_from)
        if date_to:
            qs = qs.filter(transaction_date__lte=date_to)
        return qs

    def perform_create(self, serializer: CashTransactionSerializer) -> None:
        serializer.save(company=self.request.user.profile.company)

    @action(detail=False, methods=["get"])
    def summary(self, request: Request) -> Response:
        """Returns expense summary grouped by category for a date range.
        Query params: start_date, end_date"""
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")

        if not all([start_date, end_date]):
            return Response(
                {"error": "start_date and end_date are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company_id = str(request.user.profile.company.id)
        service = ExpenseService()
        summary = service.get_expense_summary_by_category(company_id, start_date, end_date)
        serializer = ExpenseSummarySerializer(summary, many=True)
        return Response(serializer.data)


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
