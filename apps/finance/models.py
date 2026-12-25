from decimal import Decimal

from django.db import models
from django_ulid.models import ULIDField

from core.models import DefaultModel
from core.utils import generate_ulid


class IntercompanyFifoPosting(DefaultModel):
    owner = models.ForeignKey(
        "marketplace.BusinessEntity", on_delete=models.PROTECT, related_name="fifo_receivables"
    )
    seller = models.ForeignKey(
        "marketplace.BusinessEntity", on_delete=models.PROTECT, related_name="fifo_payables"
    )
    sales_order_item_id = models.CharField(max_length=26)
    occurred_at = models.DateTimeField()
    owner_period = models.CharField(max_length=7)
    seller_period = models.CharField(max_length=7)
    amount = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        indexes = [
            models.Index(fields=["company", "owner", "owner_period"], name="fifo_owner_period_idx"),
            models.Index(
                fields=["company", "seller", "seller_period"], name="fifo_seller_period_idx"
            ),
        ]


class HistoricalCogsOrder(DefaultModel):
    business_entity = models.ForeignKey("marketplace.BusinessEntity", on_delete=models.PROTECT)
    order_id = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "business_entity", "order_id"], name="uniq_hc_order"
            )
        ]


class HistoricalCogsCost(DefaultModel):
    business_entity = models.ForeignKey("marketplace.BusinessEntity", on_delete=models.PROTECT)
    sku = models.CharField(max_length=255)
    cost = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "business_entity", "sku"], name="uniq_hc_sku"
            )
        ]


class HistoricalCogsCoverage(DefaultModel):
    business_entity = models.ForeignKey("marketplace.BusinessEntity", on_delete=models.PROTECT)
    start = models.DateTimeField()
    end = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "business_entity", "start", "end"], name="uniq_hc_coverage"
            ),
            models.CheckConstraint(
                condition=models.Q(start__lt=models.F("end")), name="hc_coverage_order"
            ),
        ]


class HeldShopeeOrder(DefaultModel):
    channel = models.ForeignKey("marketplace.MarketplaceConnection", on_delete=models.PROTECT)
    marketplace_order_number = models.CharField(max_length=255)
    payload = models.JSONField()
    resolved_variants = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["channel", "marketplace_order_number"], name="unique_held_shopee_order"
            )
        ]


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
    excludes_shipping_freight = models.BooleanField(default=False)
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
        OPEN = "OPEN", "Open"
        CLOSED = "CLOSED", "Closed"
        STALE = "STALE", "Stale"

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


class PeriodCloseHistory(DefaultModel):
    """Append-only log of closes, reopens and months a reopen marked outdated."""

    class Action(models.TextChoices):
        CLOSED = "CLOSED", "Closed"
        REOPENED = "REOPENED", "Reopened"
        MARKED_OUTDATED = "MARKED_OUTDATED", "Marked outdated"

    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="period_close_history_id"
    )
    business_entity = models.ForeignKey(
        "marketplace.BusinessEntity",
        on_delete=models.PROTECT,
        related_name="period_close_history",
    )
    period = models.CharField(max_length=7)  # "YYYY-MM"
    action = models.CharField(max_length=20, choices=Action.choices)
    user = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reason = models.CharField(max_length=500, null=True, blank=True)
    # The REOPENED row, not its month: one month can be reopened more than once.
    caused_by = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="outdated"
    )

    class Meta:
        ordering = ["-cdate", "-id"]

    def __str__(self) -> str:
        return f"{self.action} {self.period}"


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
    MARKETPLACE_FEE = "MARKETPLACE_FEE", "Marketplace fee"
    TAX = "TAX", "Tax"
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


class ShopeeIncomeEntry(DefaultModel):
    id = ULIDField(
        primary_key=True, default=generate_ulid, editable=False, db_column="shopee_income_entry_id"
    )
    channel = models.ForeignKey("marketplace.MarketplaceConnection", on_delete=models.PROTECT)
    business_entity = models.ForeignKey("marketplace.BusinessEntity", on_delete=models.PROTECT)
    source_key = models.CharField(max_length=261)
    order_number = models.CharField(max_length=255)
    occurred_at = models.DateTimeField()
    payload = models.JSONField()
    hold_details = models.JSONField(default=list, blank=True)
    applied = models.BooleanField(default=False)
    historical_cogs = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    resolution_reason = models.TextField(blank=True, default="")
    sales_order = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.PROTECT, null=True, blank=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["channel", "source_key"], name="unique_shopee_income_source"
            )
        ]


class RecapTransaction(DefaultModel):
    """One cash movement in or out of one Cash Account; the entity is its account's."""

    class Direction(models.TextChoices):
        IN = "IN", "In"
        OUT = "OUT", "Out"

    class Purpose(models.TextChoices):
        """Why money moved between two entities; set on both rows of the transfer."""

        PAY_BACK_STOCK = "PAY_BACK_STOCK", "Pay back stock"
        LOAN = "LOAN", "Loan"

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
    shopee_income_entry = models.ForeignKey(
        ShopeeIncomeEntry,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="recap_rows",
    )
    go_live_sales_channel = models.ForeignKey(
        "marketplace.MarketplaceConnection",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    transfer_pair = models.OneToOneField(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    purpose = models.CharField(max_length=20, choices=Purpose.choices, null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0), name="recap_transaction_amount_positive"
            )
        ]
        indexes = [models.Index(fields=["cash_account", "occurred_at"])]

    def __str__(self) -> str:
        return f"{self.direction} {self.category} {self.amount} at {self.occurred_at}"


class PurchaseOrderFinanceAction(DefaultModel):
    """Idempotent finance action against a PO, with links to its cash and payable records."""

    class Kind(models.TextChoices):
        GOODS_PAYMENT = "GOODS_PAYMENT", "Goods payment"
        FREIGHT_PAYMENT = "FREIGHT_PAYMENT", "Freight payment"
        SUPPLIER_REFUND = "SUPPLIER_REFUND", "Supplier refund"
        CREDIT_WRITE_OFF = "CREDIT_WRITE_OFF", "Supplier credit write-off"

    id = ULIDField(primary_key=True, default=generate_ulid, editable=False)
    purchase_order = models.ForeignKey(
        "purchasing.PurchaseOrder", on_delete=models.CASCADE, related_name="finance_actions"
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    request_id = models.CharField(max_length=128)
    payload_hash = models.CharField(max_length=64)
    occurred_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    payment = models.OneToOneField(
        PaymentRecord, on_delete=models.CASCADE, null=True, related_name="finance_action"
    )
    recap = models.OneToOneField(
        RecapTransaction, on_delete=models.RESTRICT, null=True, related_name="po_finance_action"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "request_id"], name="unique_po_finance_request"
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="po_finance_amount_gt_0"),
        ]


class PurchaseOrderUpcomingEntry(DefaultModel):
    """Signed Upcoming amount and any change to spendable supplier credit."""

    class Kind(models.TextChoices):
        GOODS_PAYMENT = "GOODS_PAYMENT", "Goods payment"
        FREIGHT_PAYMENT = "FREIGHT_PAYMENT", "Freight payment"
        SUPPLIER_REFUND = "SUPPLIER_REFUND", "Supplier refund"
        CREDIT_CONFIRMED = "CREDIT_CONFIRMED", "Credit confirmed"
        CREDIT_OUT = "CREDIT_OUT", "Credit transferred out"
        CREDIT_IN = "CREDIT_IN", "Credit transferred in"
        CREDIT_WRITE_OFF = "CREDIT_WRITE_OFF", "Supplier credit write-off"
        SHORT_RECEIPT_LOSS = "SHORT_RECEIPT_LOSS", "Short receipt loss"
        GOODS_SPREAD = "GOODS_SPREAD", "Goods spread into inventory"

    id = ULIDField(primary_key=True, default=generate_ulid, editable=False)
    purchase_order = models.ForeignKey(
        "purchasing.PurchaseOrder", on_delete=models.CASCADE, related_name="upcoming_entries"
    )
    detail = models.ForeignKey(
        "purchasing.PurchaseOrderDetail", on_delete=models.RESTRICT, null=True
    )
    action = models.ForeignKey(
        PurchaseOrderFinanceAction,
        on_delete=models.CASCADE,
        null=True,
        related_name="upcoming_entries",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    occurred_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    credit_delta = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        indexes = [models.Index(fields=["purchase_order", "occurred_at"])]


class ShopeeSaldoBalance(DefaultModel):
    channel = models.ForeignKey("marketplace.MarketplaceConnection", on_delete=models.PROTECT)
    occurred_at = models.DateTimeField()
    balance = models.DecimalField(max_digits=18, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["channel", "occurred_at"], name="uniq_shopee_saldo_time"
            )
        ]
