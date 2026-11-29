from decimal import Decimal

from django.db import models
from django_ulid.models import ULIDField

from core.models import DefaultModel
from core.utils import generate_ulid


class AccountsPayable(DefaultModel):
    """Tracks PO payment status. Auto-created when PO moves to ORDERED."""

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIAL = "PARTIAL", "Partially Paid"
        PAID = "PAID", "Paid"

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="accounts_payable_id"
    )
    purchase_order = models.OneToOneField(
        "purchasing.PurchaseOrder", on_delete=models.CASCADE, related_name="payable"
    )
    total_amount = models.DecimalField(max_digits=18, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status = models.CharField(
        max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    due_date = models.DateField(null=True, blank=True)
    note = models.TextField(blank=True, default="")

    @property
    def remaining_amount(self) -> Decimal:
        return self.total_amount - self.paid_amount

    def __str__(self) -> str:
        return f"AP-{self.purchase_order.pk} ({self.status})"


class PaymentRecord(DefaultModel):
    """Individual payments against an AccountsPayable."""

    class PaymentMethod(models.TextChoices):
        TRANSFER = "TRANSFER", "Bank Transfer"
        CASH = "CASH", "Cash"
        EWALLET = "EWALLET", "E-Wallet"

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="payment_record_id"
    )
    accounts_payable = models.ForeignKey(
        AccountsPayable, on_delete=models.CASCADE, related_name="payments"
    )
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    payment_date = models.DateField()
    payment_method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    reference_number = models.CharField(max_length=255, blank=True, default="")
    proof_file = models.FileField(upload_to="finance/payment_proofs/", null=True, blank=True)
    note = models.TextField(blank=True, default="")

    def __str__(self) -> str:
        return f"Payment {self.amount} for {self.accounts_payable}"


class AccountsReceivable(DefaultModel):
    """Marketplace settlement tracking. Auto-created when SO moves to COMPLETED."""

    class SettlementStatus(models.TextChoices):
        PENDING = "PENDING", "Pending Settlement"
        SETTLED = "SETTLED", "Settled"

    id = ULIDField(
        primary_key=True,
        default=generate_ulid,
        editable=False,
        db_column="accounts_receivable_id",
    )
    sales_order = models.OneToOneField(
        "sales.SalesOrder", on_delete=models.CASCADE, related_name="receivable"
    )
    expected_amount = models.DecimalField(max_digits=18, decimal_places=2)
    settled_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status = models.CharField(
        max_length=20, choices=SettlementStatus.choices, default=SettlementStatus.PENDING
    )
    settlement_date = models.DateField(null=True, blank=True)
    marketplace_settlement_id = models.CharField(max_length=255, blank=True, default="")
    note = models.TextField(blank=True, default="")

    def __str__(self) -> str:
        return f"AR-{self.sales_order.pk} ({self.status})"


class CashAccount(DefaultModel):
    """A bank account or marketplace wallet; owned by exactly one Business Entity."""

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="cash_account_id"
    )
    business_entity = models.ForeignKey(
        "marketplace.BusinessEntity", on_delete=models.PROTECT, related_name="cash_accounts"
    )
    name = models.CharField(max_length=255)
    account_number = models.CharField(max_length=100, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class PeriodClose(DefaultModel):
    """An entity's closed period; the opening is the close of the period before go-live."""

    class Status(models.TextChoices):
        CLOSED = "CLOSED", "Closed"

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="period_close_id"
    )
    business_entity = models.ForeignKey(
        "marketplace.BusinessEntity", on_delete=models.PROTECT, related_name="period_closes"
    )
    period = models.CharField(max_length=7)  # "YYYY-MM"
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.CLOSED)
    closed_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    snapshot = models.JSONField(default=dict, blank=True)
    is_opening = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["business_entity", "period"], name="uniq_period_close_entity_period"
            ),
            models.UniqueConstraint(
                fields=["business_entity"],
                condition=models.Q(is_opening=True),
                name="uniq_period_close_one_opening_per_entity",
            ),
        ]

    def __str__(self) -> str:
        return f"PeriodClose {self.period}"


class PeriodCloseBalance(DefaultModel):
    """Per-account Statement Balance kept with a period close."""

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="period_close_balance_id"
    )
    period_close = models.ForeignKey(PeriodClose, on_delete=models.CASCADE, related_name="balances")
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.PROTECT, related_name="period_balances"
    )
    amount = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["period_close", "cash_account"], name="uniq_period_balance_account"
            )
        ]


class RecapCategory(models.TextChoices):
    SALES = "SALES", "Sales"
    OTHERS = "OTHERS", "Others"
    EQUITY = "EQUITY", "Equity"
    LOAN = "LOAN", "Loan"
    ORDER = "ORDER", "Order"
    SHIPPING = "SHIPPING", "Shipping"
    OPERATIONAL = "OPERATIONAL", "Operational"
    MARKETING = "MARKETING", "Marketing"
    SALARY = "SALARY", "Salary"
    LOAN_INTEREST = "LOAN_INTEREST", "Loan interest"
    EQUIPMENT = "EQUIPMENT", "Equipment"
    TRANSFER = "TRANSFER", "Transfer"


class Subcategory(DefaultModel):
    """A user-defined label under a Recap category; required on every typed row but Transfer."""

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="subcategory_id"
    )
    category = models.CharField(max_length=30, choices=RecapCategory.choices)
    name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "category", "name"], name="uniq_subcategory_company_cat_name"
            )
        ]

    def __str__(self) -> str:
        return f"{self.category}/{self.name}"


class RecapTransaction(DefaultModel):
    """One cash movement in or out of one Cash Account; the entity is its account's."""

    class Direction(models.TextChoices):
        IN = "IN", "In"
        OUT = "OUT", "Out"

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="recap_transaction_id"
    )
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.PROTECT, related_name="recap_transactions"
    )
    occurred_at = models.DateTimeField()
    category = models.CharField(max_length=30, choices=RecapCategory.choices)
    subcategory = models.ForeignKey(
        Subcategory, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    label = models.CharField(max_length=255, blank=True, default="")
    direction = models.CharField(max_length=3, choices=Direction.choices)
    amount = models.DecimalField(max_digits=18, decimal_places=2)  # always positive
    is_system = models.BooleanField(default=False)
    transfer_pair = models.OneToOneField(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0), name="recap_transaction_amount_positive"
            )
        ]
        indexes = [models.Index(fields=["cash_account", "occurred_at"])]

    def __str__(self) -> str:
        return f"{self.direction} {self.category} {self.amount} at {self.occurred_at}"
