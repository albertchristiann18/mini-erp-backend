from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.finance.views import (
    AccountsPayableViewSet,
    AccountsReceivableViewSet,
    CashAccountViewSet,
    CashTransactionViewSet,
    CompanyCutoffView,
    ExpenseCategoryViewSet,
    ExpenseViewSet,
    OpeningsViewSet,
    ReportViewSet,
)

router = DefaultRouter()
router.register(r"accounts-payable", AccountsPayableViewSet, basename="accounts-payable")
router.register(r"accounts-receivable", AccountsReceivableViewSet, basename="accounts-receivable")
router.register(r"reports", ReportViewSet, basename="reports")
router.register(r"expense-categories", ExpenseCategoryViewSet, basename="expense-category")
router.register(r"expenses", ExpenseViewSet, basename="expense")
router.register(r"cash-transactions", CashTransactionViewSet, basename="cash-transaction")
router.register(r"finance/cash-accounts", CashAccountViewSet, basename="cash-account")
router.register(r"finance/openings", OpeningsViewSet, basename="openings")

urlpatterns = [
    path("finance/cutoff/", CompanyCutoffView.as_view()),
    *router.urls,
]
