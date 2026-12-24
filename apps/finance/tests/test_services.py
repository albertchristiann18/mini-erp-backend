from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.finance.models import AccountsPayable, AccountsReceivable, PaymentRecord
from apps.finance.services.accounts_payable_service import AccountsPayableService
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    AccountsReceivableFactory,
)
from apps.purchasing.tests.factories import PurchaseOrderFactory
from apps.sales.tests.factories import SalesOrderFactory
from core.factories import CompanyFactory


class AccountsPayableServiceTest(TestCase):
    def setUp(self):
        self.service = AccountsPayableService()
        self.company = CompanyFactory()

    def test_create_payable_from_po(self):
        po = PurchaseOrderFactory(
            company=self.company, total_order_amount=2000000, total_amount=2100000
        )
        ap = self.service.create_payable_from_po(po)
        self.assertEqual(ap.total_amount, 2000000)
        self.assertEqual(ap.paid_amount, 0)
        self.assertEqual(ap.status, AccountsPayable.PaymentStatus.UNPAID)
        self.assertEqual(ap.company, self.company)

    def test_record_payment_updates_status_to_partial(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        payment = self.service.record_payment(
            ap,
            {
                "amount": 400000,
                "payment_date": date.today(),
                "payment_method": PaymentRecord.PaymentMethod.TRANSFER,
            },
        )
        ap.refresh_from_db()
        self.assertEqual(payment.amount, 400000)
        self.assertEqual(ap.paid_amount, 400000)
        self.assertEqual(ap.status, AccountsPayable.PaymentStatus.PARTIAL)

    def test_record_payment_updates_status_to_paid(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        self.service.record_payment(
            ap,
            {
                "amount": 1000000,
                "payment_date": date.today(),
                "payment_method": PaymentRecord.PaymentMethod.CASH,
            },
        )
        ap.refresh_from_db()
        self.assertEqual(ap.paid_amount, 1000000)
        self.assertEqual(ap.status, AccountsPayable.PaymentStatus.PAID)

    def test_record_payment_exceeds_remaining_raises_error(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        with self.assertRaises(ValidationError):
            self.service.record_payment(
                ap,
                {
                    "amount": 1500000,
                    "payment_date": date.today(),
                    "payment_method": PaymentRecord.PaymentMethod.TRANSFER,
                },
            )

    def test_get_outstanding_returns_unpaid_and_partial(self):
        ap1 = AccountsPayableFactory(
            company=self.company, status=AccountsPayable.PaymentStatus.UNPAID
        )
        ap2 = AccountsPayableFactory(
            company=self.company, status=AccountsPayable.PaymentStatus.PARTIAL
        )
        AccountsPayableFactory(company=self.company, status=AccountsPayable.PaymentStatus.PAID)
        qs = self.service.get_outstanding(str(self.company.id))
        self.assertEqual(qs.count(), 2)
        ids = set(qs.values_list("id", flat=True))
        self.assertIn(ap1.id, ids)
        self.assertIn(ap2.id, ids)

    def test_create_receivable_from_so(self):
        so = SalesOrderFactory(company=self.company, net_revenue=750000)
        ar = self.service.create_receivable_from_so(so)
        self.assertEqual(ar.expected_amount, 750000)
        self.assertEqual(ar.status, AccountsReceivable.SettlementStatus.PENDING)

    def test_create_receivable_from_so_preserves_fractional_net_revenue_exactly(self):
        so = SalesOrderFactory(company=self.company, net_revenue=Decimal("750000.60"))
        ar = self.service.create_receivable_from_so(so)
        self.assertEqual(ar.expected_amount, Decimal("750000.60"))

    def test_settle_receivable(self):
        ar = AccountsReceivableFactory(company=self.company, expected_amount=500000)
        result = self.service.settle_receivable(
            ar,
            {
                "settled_amount": 500000,
                "settlement_date": date.today(),
                "marketplace_settlement_id": "MKP-123",
            },
        )
        result.refresh_from_db()
        self.assertEqual(result.status, AccountsReceivable.SettlementStatus.SETTLED)
        self.assertEqual(result.settled_amount, 500000)
        self.assertEqual(result.marketplace_settlement_id, "MKP-123")


class EdgeCaseFinanceTests(TestCase):
    """Tests for edge case fixes in finance."""

    def setUp(self):
        self.service = AccountsPayableService()
        self.company = CompanyFactory()

    # Fix 3: Lock AP in record_payment (test that payment still works correctly)
    def test_record_payment_with_lock(self):
        ap = AccountsPayableFactory(company=self.company, total_amount=1000000)
        payment = self.service.record_payment(
            ap,
            {
                "amount": 500000,
                "payment_date": date.today(),
                "payment_method": PaymentRecord.PaymentMethod.TRANSFER,
            },
        )
        self.assertEqual(payment.amount, 500000)
        ap.refresh_from_db()
        self.assertEqual(ap.paid_amount, 500000)

    # Fix 4: get_or_create for AP (idempotent)
    def test_create_payable_from_po_idempotent(self):
        from apps.purchasing.tests.factories import PurchaseOrderFactory as POFactory

        po = POFactory(company=self.company, total_amount=2000000)
        ap1 = self.service.create_payable_from_po(po)
        ap2 = self.service.create_payable_from_po(po)
        self.assertEqual(ap1.id, ap2.id)
        self.assertEqual(AccountsPayable.objects.filter(purchase_order=po).count(), 1)

    # Fix 4: get_or_create for AR (idempotent)
    def test_create_receivable_from_so_idempotent(self):
        so = SalesOrderFactory(company=self.company, net_revenue=500000)
        ar1 = self.service.create_receivable_from_so(so)
        ar2 = self.service.create_receivable_from_so(so)
        self.assertEqual(ar1.id, ar2.id)
        self.assertEqual(AccountsReceivable.objects.filter(sales_order=so).count(), 1)
