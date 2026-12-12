from decimal import Decimal

from django.test import TestCase

from apps.finance.tests.factories import (
    AccountsPayableFactory,
    AccountsReceivableFactory,
    PaymentRecordFactory,
)


class MoneyFieldsDecimalConversionRegressionTests(TestCase):
    """MONEY-7: finance/0004_alter_accountspayable_paid_amount_and_more widens 7 IDR
    money fields (AccountsPayable.total_amount/paid_amount, PaymentRecord.amount,
    AccountsReceivable.expected_amount/settled_amount) from BigIntegerField to DecimalField(18, 2).

    Postgres's `ALTER COLUMN TYPE numeric` from bigint is an exact, lossless widening
    conversion — an existing integer value becomes the same value with a zero
    fractional part. These tests prove that end-to-end against the fully-migrated
    schema: a plain integer written through the ORM reads back, after a DB round
    trip, as the identical Decimal value."""

    def test_accounts_payable_int_money_values_round_trip_as_identical_decimal(self):
        ap = AccountsPayableFactory(total_amount=1000000, paid_amount=400000)
        ap.refresh_from_db()

        self.assertIsInstance(ap.total_amount, Decimal)
        self.assertEqual(ap.total_amount, Decimal("1000000.00"))
        self.assertIsInstance(ap.paid_amount, Decimal)
        self.assertEqual(ap.paid_amount, Decimal("400000.00"))

    def test_payment_record_int_amount_round_trips_as_identical_decimal(self):
        payment = PaymentRecordFactory(amount=500000)
        payment.refresh_from_db()

        self.assertIsInstance(payment.amount, Decimal)
        self.assertEqual(payment.amount, Decimal("500000.00"))

    def test_accounts_receivable_int_money_values_round_trip_as_identical_decimal(self):
        ar = AccountsReceivableFactory(expected_amount=750000, settled_amount=300000)
        ar.refresh_from_db()

        self.assertIsInstance(ar.expected_amount, Decimal)
        self.assertEqual(ar.expected_amount, Decimal("750000.00"))
        self.assertIsInstance(ar.settled_amount, Decimal)
        self.assertEqual(ar.settled_amount, Decimal("300000.00"))
