from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.finance.views import (
    AccountsPayableViewSet,
    AccountsReceivableViewSet,
    CashAccountViewSet,
    CloseCheckView,
    ClosePeriodView,
    CogsRegisterView,
    CompanyCutoffView,
    DashboardKPIView,
    FinanceScopesView,
    FinancialPositionView,
    HeldShopeeOrderFixView,
    HeldShopeeOrderView,
    IntercompanyBalanceView,
    OpeningsViewSet,
    PeriodCloseHistoryView,
    PnlPerformanceView,
    PnlReportView,
    RecapViewSet,
    ReopenPeriodView,
    ShopeeIncomeHoldResolveView,
    ShopeeIncomeHoldsView,
    ShopeeIncomeUploadView,
    ShopeeOrderUploadView,
    ShopeeSaldoUploadView,
    SubcategoryViewSet,
)

router = DefaultRouter()
router.register(r"accounts-payable", AccountsPayableViewSet, basename="accounts-payable")
router.register(r"accounts-receivable", AccountsReceivableViewSet, basename="accounts-receivable")
router.register(r"finance/cash-accounts", CashAccountViewSet, basename="cash-account")
router.register(r"finance/openings", OpeningsViewSet, basename="openings")
router.register(r"finance/recap", RecapViewSet, basename="recap")
router.register(r"finance/subcategories", SubcategoryViewSet, basename="subcategory")

urlpatterns = [
    path("finance/dashboard-kpis/", DashboardKPIView.as_view()),
    path("finance/intercompany/balance/", IntercompanyBalanceView.as_view()),
    path("finance/periods/close-check/", CloseCheckView.as_view()),
    path("finance/periods/close/", ClosePeriodView.as_view()),
    path("finance/periods/reopen/", ReopenPeriodView.as_view()),
    path("finance/periods/history/", PeriodCloseHistoryView.as_view()),
    path("finance/reports/financial-position/", FinancialPositionView.as_view()),
    path("finance/reports/pnl-performance/", PnlPerformanceView.as_view()),
    path("finance/cogs-sales/", CogsRegisterView.as_view(), {"register": "sales"}),
    path("finance/cogs-endorse/", CogsRegisterView.as_view(), {"register": "endorse"}),
    path(
        "finance/reports/income-statement/", PnlReportView.as_view(), {"report": "income-statement"}
    ),
    path("finance/reports/sales-expenses/", PnlReportView.as_view(), {"report": "sales-expenses"}),
    path("finance/held-orders/", HeldShopeeOrderView.as_view()),
    path("finance/held-orders/fix/", HeldShopeeOrderFixView.as_view()),
    path("finance/uploads/shopee/pesanan/", ShopeeOrderUploadView.as_view()),
    path("finance/uploads/shopee/penghasilan/", ShopeeIncomeUploadView.as_view()),
    path("finance/uploads/shopee/saldo/", ShopeeSaldoUploadView.as_view()),
    path("finance/uploads/shopee/penghasilan/holds/", ShopeeIncomeHoldsView.as_view()),
    path(
        "finance/uploads/shopee/penghasilan/holds/<str:hold_id>/resolve/",
        ShopeeIncomeHoldResolveView.as_view(),
    ),
    path("finance/cutoff/", CompanyCutoffView.as_view()),
    path("finance/scopes/", FinanceScopesView.as_view()),
    *router.urls,
]
