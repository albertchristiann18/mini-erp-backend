# mypy: disable-error-code="no-untyped-call"

from datetime import date
from decimal import Decimal

import factory
from django.utils import timezone

from apps.finance.models import (
    AccountsPayable,
    AccountsReceivable,
    CashAccount,
    HistoricalCogsCost,
    HistoricalCogsCoverage,
    HistoricalCogsOrder,
    IntercompanyFifoPosting,
    PaymentRecord,
    PeriodClose,
    PeriodCloseBalance,
    RecapCategory,
    RecapTransaction,
    ShopeeIncomeEntry,
    Subcategory,
)
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.purchasing.tests.factories import PurchaseOrderFactory
from apps.sales.tests.factories import SalesOrderFactory
from core.factories import CompanyFactory


class HistoricalCoverageFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = HistoricalCogsCoverage


class HistoricalCostFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = HistoricalCogsCost


class HistoricalOrderFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = HistoricalCogsOrder


class IntercompanyFifoPostingFactory(factory.django.DjangoModelFactory):
    """`seller` owes `owner` the cost; pass company, owner, seller, occurred_at and amount."""

    class Meta:
        model = IntercompanyFifoPosting

    sales_order_item_id = factory.Sequence(lambda n: f"item-{n}")
    owner_period = "2026-09"
    seller_period = "2026-09"


class AccountsPayableFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = AccountsPayable

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    purchase_order = factory.SubFactory(PurchaseOrderFactory)  # type: ignore[no-untyped-call]
    total_amount = 1000000
    paid_amount = 0
    status = AccountsPayable.PaymentStatus.UNPAID


class PaymentRecordFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PaymentRecord

    company = factory.LazyAttribute(lambda o: o.accounts_payable.company)  # type: ignore[no-untyped-call]
    accounts_payable = factory.SubFactory(AccountsPayableFactory)  # type: ignore[no-untyped-call]
    amount = 500000
    payment_date = factory.LazyFunction(lambda: date.today())  # type: ignore[no-untyped-call]
    payment_method = PaymentRecord.PaymentMethod.TRANSFER


class AccountsReceivableFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = AccountsReceivable

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    sales_order = factory.SubFactory(SalesOrderFactory)  # type: ignore[no-untyped-call]
    expected_amount = 500000
    settled_amount = 0
    status = AccountsReceivable.SettlementStatus.PENDING


class ShopeeIncomeEntryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ShopeeIncomeEntry

    company = factory.SubFactory(CompanyFactory)
    channel = factory.SubFactory(
        MarketplaceConnectionFactory, company=factory.SelfAttribute("..company")
    )
    business_entity = factory.SelfAttribute("channel.business_entity")
    source_key = factory.Sequence(lambda n: f"order:synthetic-{n}")
    order_number = factory.Sequence(lambda n: f"synthetic-{n}")
    occurred_at = factory.LazyFunction(timezone.now)
    payload = factory.LazyFunction(dict)


class SubcategoryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Subcategory

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    category = RecapCategory.OPERATIONAL
    name = factory.Sequence(lambda n: f"Subcategory {n}")  # type: ignore[no-untyped-call]
    is_active = True


class RecapTransactionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = RecapTransaction

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    cash_account = factory.SubFactory(  # type: ignore[no-untyped-call]
        "apps.finance.tests.factories.CashAccountFactory",
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )
    occurred_at = factory.LazyFunction(timezone.now)  # type: ignore[no-untyped-call]
    category = RecapCategory.OPERATIONAL
    subcategory = factory.SubFactory(  # type: ignore[no-untyped-call]
        SubcategoryFactory,
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
        category=factory.SelfAttribute("..category"),  # type: ignore[no-untyped-call]
    )
    label = ""
    direction = RecapTransaction.Direction.OUT
    amount = Decimal("1000.00")


class CashAccountFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = CashAccount

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    business_entity = factory.SubFactory(  # type: ignore[no-untyped-call]
        "apps.marketplace.tests.factories.BusinessEntityFactory",
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )
    name = factory.Sequence(lambda n: f"Cash Account {n}")  # type: ignore[no-untyped-call]
    account_number = ""
    is_active = True


class PeriodCloseFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PeriodClose

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    business_entity = factory.SubFactory(  # type: ignore[no-untyped-call]
        "apps.marketplace.tests.factories.BusinessEntityFactory",
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )
    period = "2026-09"
    is_opening = True


class PeriodCloseBalanceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PeriodCloseBalance

    company = factory.SubFactory(CompanyFactory)  # type: ignore[no-untyped-call]
    period_close = factory.SubFactory(  # type: ignore[no-untyped-call]
        PeriodCloseFactory,
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )
    cash_account = factory.SubFactory(  # type: ignore[no-untyped-call]
        CashAccountFactory,
        company=factory.SelfAttribute("..company"),  # type: ignore[no-untyped-call]
    )
    amount = Decimal("0.00")
