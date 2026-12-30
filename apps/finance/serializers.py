from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.urls import reverse
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import serializers

from apps.finance.models import (
    AccountsPayable,
    AccountsReceivable,
    CashAccount,
    PaymentRecord,
    PeriodCloseHistory,
    RecapCategory,
    RecapTransaction,
    Subcategory,
)
from apps.finance.services.period_service import MAX_REPORT_MONTHS
from apps.finance.services.recap_service import RULES
from apps.marketplace.selectors import (
    ENTITY_SWITCHED_OFF_MESSAGE,
    get_company_entity,
    is_switched_off_choice,
)
from core.models import Company
from core.utils import user_display_name


class ShopeeOrderUploadSerializer(serializers.Serializer):
    channel = serializers.CharField()
    file = serializers.FileField()


class ShopeeIncomeHoldResolveSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, trim_whitespace=True)
    category = serializers.ChoiceField(choices=RecapCategory.choices, required=False)


class HeldShopeeOrderFixSerializer(serializers.Serializer):
    sku = serializers.CharField(max_length=255)
    product = serializers.CharField(max_length=255)


class PaymentRecordSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    accounts_payable = serializers.CharField(source="accounts_payable_id", read_only=True)

    def to_representation(self, instance: PaymentRecord) -> dict[str, Any]:
        ret: dict[str, Any] = super().to_representation(instance)
        if settings.MEDIA_STORAGE == "local" and ret["proof_file"]:
            ret["proof_file"] = reverse(
                "accounts-payable-download-proof-file",
                kwargs={"pk": ret["accounts_payable"], "payment_id": instance.pk},
            )
        return ret

    class Meta:
        model = PaymentRecord
        fields = [
            "id",
            "accounts_payable",
            "amount",
            "payment_date",
            "payment_method",
            "reference_number",
            "proof_file",
            "note",
            "cdate",
            "udate",
        ]
        read_only_fields = ["id", "accounts_payable", "cdate", "udate"]


class AccountsPayableSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    po_number = serializers.CharField(source="purchase_order.purchase_order_number", read_only=True)
    purchase_order = serializers.CharField(source="purchase_order.id", read_only=True)
    supplier_name = serializers.CharField(source="purchase_order.supplier_name", read_only=True)
    buying_entity_id = serializers.CharField(
        source="purchase_order.buying_entity.id", read_only=True, allow_null=True
    )
    buying_entity_name = serializers.CharField(
        source="purchase_order.buying_entity.name", read_only=True, allow_null=True
    )
    remaining_amount = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)
    payments = PaymentRecordSerializer(many=True, read_only=True)

    class Meta:
        model = AccountsPayable
        fields = [
            "id",
            "purchase_order",
            "po_number",
            "supplier_name",
            "buying_entity_id",
            "buying_entity_name",
            "total_amount",
            "paid_amount",
            "remaining_amount",
            "status",
            "due_date",
            "note",
            "payments",
            "cdate",
            "udate",
        ]
        read_only_fields = [
            "id",
            "purchase_order",
            "total_amount",
            "paid_amount",
            "status",
            "cdate",
            "udate",
        ]


class OffsetDateTimeField(serializers.DateTimeField):
    def to_internal_value(self, value: Any) -> datetime:
        try:
            parsed = parse_datetime(value) if isinstance(value, str) else None
        except ValueError:
            parsed = None
        if parsed is None or parsed.utcoffset() is None:
            raise serializers.ValidationError("Enter an ISO 8601 timestamp with a UTC offset.")
        return cast(datetime, super().to_internal_value(parsed))


class OccurredAtSerializer(serializers.Serializer):
    occurred_at = OffsetDateTimeField(required=False)


class PurchaseOrderAmountSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    request_id = serializers.CharField(max_length=128)


class PurchaseOrderCashSerializer(PurchaseOrderAmountSerializer):
    cash_account_id = serializers.CharField()
    occurred_at = OffsetDateTimeField()


class PurchaseOrderRefundSerializer(PurchaseOrderCashSerializer):
    detail_id = serializers.CharField()


class SelectedSupplierCreditSerializer(serializers.Serializer):
    source_po_id = serializers.CharField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))


class RecordPaymentSerializer(PurchaseOrderCashSerializer):
    cash_account_id = serializers.CharField(required=False)
    occurred_at = OffsetDateTimeField(required=False)
    request_id = serializers.CharField(max_length=128, required=False)
    payment_date = serializers.DateField()
    payment_method = serializers.ChoiceField(
        choices=PaymentRecord.PaymentMethod.choices, required=False
    )
    supplier_credits = SelectedSupplierCreditSerializer(many=True, required=False)
    reference_number = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    proof_file = serializers.FileField(required=False)
    note = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if {"request_id", "occurred_at", "cash_account_id", "supplier_credits"} & attrs.keys():
            missing = [field for field in ("request_id", "occurred_at") if field not in attrs]
            if missing:
                raise serializers.ValidationError(
                    {field: "This field is required." for field in missing}
                )
        elif "payment_method" not in attrs:
            raise serializers.ValidationError({"payment_method": "This field is required."})
        return attrs


class AccountsReceivableSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    order_number = serializers.CharField(source="sales_order.order_number", read_only=True)
    sales_order = serializers.CharField(source="sales_order.id", read_only=True)

    class Meta:
        model = AccountsReceivable
        fields = [
            "id",
            "sales_order",
            "order_number",
            "expected_amount",
            "settled_amount",
            "status",
            "settlement_date",
            "marketplace_settlement_id",
            "note",
            "cdate",
            "udate",
        ]
        read_only_fields = [
            "id",
            "sales_order",
            "expected_amount",
            "cdate",
            "udate",
        ]


class SettleReceivableSerializer(serializers.Serializer):
    settled_amount = serializers.DecimalField(
        max_digits=18, decimal_places=2, min_value=Decimal("0")
    )
    settlement_date = serializers.DateField()
    marketplace_settlement_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )


class CompanyCutoffSerializer(serializers.ModelSerializer):
    class Meta:
        model = Company
        fields = ["cutoff_day", "cutoff_time", "accounting_basis"]


class CashAccountSerializer(serializers.ModelSerializer):
    business_entity_id = serializers.CharField()

    def validate_business_entity_id(self, value: str) -> str:
        company = self.context["request"].user.profile.company
        entity = get_company_entity(company, value)
        if self.instance is None:
            if is_switched_off_choice(entity):
                raise serializers.ValidationError(ENTITY_SWITCHED_OFF_MESSAGE)
        elif entity.id != self.instance.business_entity_id:
            raise serializers.ValidationError("An account cannot move to another entity")
        return str(entity.id)

    class Meta:
        model = CashAccount
        fields = ["id", "business_entity_id", "name", "account_number", "is_active"]
        read_only_fields = ["id"]


class OpeningsPeriodSerializer(serializers.Serializer):
    entity = serializers.CharField()
    period = serializers.RegexField(r"^\d{4}-(0[1-9]|1[0-2])$")


class ReopenPeriodSerializer(OpeningsPeriodSerializer):
    reason = serializers.CharField(max_length=500)


class StatementBalanceSerializer(serializers.Serializer):
    account = serializers.CharField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2)


class ClosePeriodSerializer(OpeningsPeriodSerializer):
    statement_balances = StatementBalanceSerializer(many=True)
    confirm_empty = serializers.BooleanField(default=False)


class CloseCheckSerializer(serializers.Serializer):
    scope = serializers.RegexField(r"^entity:.+$")
    period = serializers.RegexField(r"^\d{4}-(0[1-9]|1[0-2])$")


class PeriodCloseHistorySerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    user_name = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(source="cdate", read_only=True)
    caused_by_period = serializers.CharField(
        source="caused_by.period", default=None, read_only=True
    )
    outdated_periods = serializers.SerializerMethodField()

    class Meta:
        model = PeriodCloseHistory
        fields = [
            "id",
            "action",
            "user_name",
            "created_at",
            "reason",
            "caused_by_period",
            "outdated_periods",
        ]
        read_only_fields = fields

    def get_user_name(self, obj: PeriodCloseHistory) -> str | None:
        return user_display_name(obj.user)

    def get_outdated_periods(self, obj: PeriodCloseHistory) -> list[str]:
        return [row.period for row in obj.outdated.all()]


class OpeningsWriteSerializer(OpeningsPeriodSerializer):
    fresh_start = serializers.BooleanField()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs["fresh_start"] or self.initial_data.keys() & {"accounts", "lines"}:
            raise serializers.ValidationError(
                {"fresh_start": "Confirm a fresh start or upload the previous workbook."}
            )
        return attrs


class OpeningsUploadSerializer(OpeningsPeriodSerializer):
    file = serializers.FileField()
    cash_account = serializers.CharField(required=False)


class SubcategorySerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)

    def validate_category(self, value: str) -> str:
        if value == RecapCategory.TRANSFER:
            raise serializers.ValidationError("Transfer has no subcategories")
        return value

    class Meta:
        model = Subcategory
        fields = ["id", "category", "name", "is_active"]


class RecapWriteSerializer(serializers.Serializer):
    cash_account = serializers.CharField()
    occurred_at = serializers.DateTimeField()
    category = serializers.ChoiceField(choices=RecapCategory.choices)
    subcategory = serializers.CharField(required=False, allow_null=True)
    label = serializers.CharField(required=False, allow_blank=True, max_length=255)
    direction = serializers.ChoiceField(choices=RecapTransaction.Direction.choices, required=False)
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    to_account = serializers.CharField(required=False)
    purpose = serializers.ChoiceField(
        choices=RecapTransaction.Purpose.choices, required=False, allow_null=True
    )


class IntercompanyBalanceQuerySerializer(serializers.Serializer):
    from_entity = serializers.CharField()
    to_entity = serializers.CharField()
    as_of = serializers.DateTimeField()

    def validate_as_of(self, value: datetime) -> datetime:
        # A bare date would mean midnight and miss that day's sales.
        if parse_date(self.initial_data["as_of"]) is not None:
            raise serializers.ValidationError("Give a date and a time")
        return value


class RecapRowSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    cash_account = serializers.CharField(source="cash_account_id", read_only=True)
    entity = serializers.CharField(source="cash_account.business_entity_id", read_only=True)
    subcategory = serializers.CharField(source="subcategory_id", read_only=True)
    subcategory_name = serializers.CharField(
        source="subcategory.name", default=None, read_only=True
    )
    transfer_pair = serializers.CharField(source="transfer_pair_id", read_only=True)
    report_line = serializers.SerializerMethodField()
    counterparty_entity = serializers.SerializerMethodField()

    def get_report_line(self, obj: RecapTransaction) -> str | None:
        return RULES[obj.category].report_line

    def get_counterparty_entity(self, obj: RecapTransaction) -> str | None:
        if obj.purpose is None or obj.transfer_pair is None:
            return None
        return str(getattr(obj.transfer_pair.cash_account, "business_entity_id"))

    class Meta:
        model = RecapTransaction
        fields = [
            "id",
            "cash_account",
            "entity",
            "occurred_at",
            "category",
            "report_line",
            "subcategory",
            "subcategory_name",
            "label",
            "direction",
            "amount",
            "is_system",
            "transfer_pair",
            "purpose",
            "counterparty_entity",
        ]
        read_only_fields = fields


class RecapBalanceRowSerializer(RecapRowSerializer):
    """Row with the account's running balance; the selector annotates `balance` in SQL."""

    balance = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)

    class Meta(RecapRowSerializer.Meta):
        fields = [*RecapRowSerializer.Meta.fields, "balance"]
        read_only_fields = fields


class DashboardKPIQuerySerializer(serializers.Serializer):
    start_date = serializers.DateField()
    end_date = serializers.DateField()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["start_date"] == date.min:
            raise serializers.ValidationError(
                {"start_date": "Date is outside the supported range."}
            )
        if attrs["start_date"] > attrs["end_date"]:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})
        start, end = attrs["start_date"], attrs["end_date"]
        # Match the P&L performance report's limit on touched months.
        if (end.year - start.year) * 12 + end.month - start.month + 1 > MAX_REPORT_MONTHS:
            raise serializers.ValidationError(
                {"end_date": f"The range cannot exceed {MAX_REPORT_MONTHS} months."}
            )
        return attrs


class ReportQuerySerializer(serializers.Serializer):
    scope = serializers.CharField()
    period = serializers.RegexField(r"^\d{4}-(0[1-9]|1[0-2])$")


class PnlPerformanceQuerySerializer(serializers.Serializer):
    scope = serializers.CharField()
    to = serializers.RegexField(r"^\d{4}-(0[1-9]|1[0-2])$", required=False)

    def get_fields(self) -> dict[str, Any]:
        fields = cast(dict[str, Any], super().get_fields())
        fields["from"] = serializers.RegexField(r"^\d{4}-(0[1-9]|1[0-2])$", required=False)
        return fields

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if any(value < "0001-03" for key, value in attrs.items() if key in {"from", "to"}):
            raise serializers.ValidationError("Month is outside the supported range.")
        if attrs.get("from") and attrs.get("to") and attrs["from"] > attrs["to"]:
            raise serializers.ValidationError({"to": "Must be on or after from."})
        return attrs


class CogsQuerySerializer(ReportQuerySerializer):
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    sku = serializers.CharField(required=False)
    entity = serializers.CharField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if (
            attrs.get("date_from")
            and attrs.get("date_to")
            and attrs["date_from"] > attrs["date_to"]
        ):
            raise serializers.ValidationError({"date_to": "Must be on or after date_from."})
        if attrs.get("date_to") == date.max:
            raise serializers.ValidationError({"date_to": "Date exceeds the supported range."})
        return attrs


class CogsSalesQuerySerializer(CogsQuerySerializer):
    channel = serializers.CharField(required=False)


class RecapQuerySerializer(ReportQuerySerializer):
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    account = serializers.CharField(required=False)
    entity = serializers.CharField(required=False)
    category = serializers.ChoiceField(choices=RecapCategory.choices, required=False)
    subcategory = serializers.CharField(required=False)
    direction = serializers.ChoiceField(choices=RecapTransaction.Direction.choices, required=False)
