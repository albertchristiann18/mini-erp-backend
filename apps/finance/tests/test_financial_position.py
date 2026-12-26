from datetime import datetime, timezone
from decimal import Decimal

import factory
from django.test import TestCase
from rest_framework.test import APITestCase

from apps.finance.financial_position_report import financial_position_cash
from apps.finance.financial_position_selectors import (
    financial_position_adjustments,
    frozen_financial_position,
)
from apps.finance.models import PurchaseOrderUpcomingEntry, RecapCategory, RecapTransaction
from apps.finance.services.period_service import period_bounds
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseBalanceFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
)
from apps.inventory.models import StockMovement, StockValueEntry
from apps.inventory.tests.factories import StockMovementFactory, StockValueEntryFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import PurchaseOrderFreightAdjustment
from apps.purchasing.tests.factories import PurchaseOrderFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class UpcomingFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PurchaseOrderUpcomingEntry


class FreightFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PurchaseOrderFreightAdjustment


class FinancialPositionEndpointTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)

    def test_foreign_entity_returns_404(self):
        foreign = BusinessEntityFactory()
        response = self.client.get(
            "/finance/reports/financial-position/",
            {
                "scope": f"entity:{foreign.id}",
                "period": "2020-09",
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_company_position_shows_entities_with_zero_stock_when_none_was_recorded(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        response = self.client.get(
            "/finance/reports/financial-position/", {"scope": "company", "period": "2020-09"}
        )
        self.assertEqual(response.status_code, 200)
        inventory = next(row for row in response.data["assets"] if row["key"] == "inventory")
        self.assertEqual(inventory["amount"], "0")
        self.assertEqual(
            {row["entity"] for row in inventory["entities"]},
            {str(self.entity.pk), str(other.pk)},
        )
        self.assertEqual(len(inventory["brands"]), 1)

    def test_foreign_brand_returns_404(self):
        foreign = BusinessEntityFactory()
        response = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"brand:{foreign.brand_id}", "period": "2020-09"},
        )
        self.assertEqual(response.status_code, 404)

    def test_legacy_exact_capital_contributes_to_company_liability_total(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        _, end = period_bounds(self.company, "2020-09")
        for entity in (self.entity, other):
            account = CashAccountFactory(company=self.company, business_entity=entity)
            RecapTransactionFactory(
                company=self.company,
                cash_account=account,
                occurred_at=end,
                category=RecapCategory.EQUITY,
                direction=RecapTransaction.Direction.IN,
                amount=Decimal("0.49"),
            )
        position = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"entity:{self.entity.pk}", "period": "2020-09"},
        )
        self.assertEqual(position.status_code, 200)
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2020-09",
            is_opening=False,
            snapshot={
                "financial_position": position.json(),
                "other_payable": "0",
                "loans": [],
                "capital": [{"who": "Owner", "amount": "0.49"}],
                "retained_earnings": "0",
            },
        )
        response = self.client.get(
            "/finance/reports/financial-position/", {"scope": "company", "period": "2020-09"}
        )
        self.assertEqual(response.status_code, 200)
        lines = {row["key"]: row["amount"] for row in response.data["liabilities_equity"]}
        self.assertEqual(lines["capital"], "1")
        self.assertEqual(lines["total"], "1")

    def test_company_position_combines_frozen_and_live_entities(self):
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        _, end = period_bounds(self.company, "2020-09")
        transaction = RecapTransactionFactory(
            company=self.company,
            cash_account=account,
            occurred_at=end,
            category=RecapCategory.EQUITY,
            direction=RecapTransaction.Direction.IN,
            amount=Decimal("10"),
        )
        position_response = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"entity:{self.entity.pk}", "period": "2020-09"},
        )
        self.assertEqual(position_response.status_code, 200)
        position = position_response.json()
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2020-09",
            is_opening=False,
            snapshot={
                "financial_position": {
                    key: position[key]
                    for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
                }
            },
        )
        transaction.amount = Decimal("90")
        transaction.save(update_fields=["amount"])
        other_account = CashAccountFactory(company=self.company, business_entity=other)
        RecapTransactionFactory(
            company=self.company,
            cash_account=other_account,
            occurred_at=end,
            category=RecapCategory.EQUITY,
            direction=RecapTransaction.Direction.IN,
            amount=Decimal("5"),
        )
        response = self.client.get(
            "/finance/reports/financial-position/", {"scope": "company", "period": "2020-09"}
        )
        self.assertEqual(response.status_code, 200)
        cash = next(row for row in response.data["assets"] if row["key"] == "cash")
        self.assertEqual(cash["amount"], "15")

    def test_unfrozen_past_month_without_a_starting_balance_has_stock_values(self):
        response = self.client.get(
            "/finance/reports/financial-position/",
            {
                "scope": f"entity:{self.entity.id}",
                "period": "2020-09",
            },
        )
        self.assertEqual(response.status_code, 200)
        assets = {row["key"]: row["amount"] for row in response.data["assets"]}
        self.assertEqual(assets["inventory"], "0")
        self.assertEqual(assets["upcoming_inventory"], "0")
        self.assertEqual(assets["total"], "0")
        self.assertIsNone(response.data["stock_available_from"])

    def test_opening_cash_and_adjustment_flow_into_report(self):
        close = PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2020-08",
            snapshot={"retained_earnings": "10.30"},
        )
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        PeriodCloseBalanceFactory(
            company=self.company, period_close=close, cash_account=account, amount=Decimal("100")
        )
        _, end = period_bounds(self.company, "2020-09")
        RecapTransactionFactory(
            company=self.company,
            cash_account=account,
            occurred_at=end,
            category=RecapCategory.EQUITY,
            direction=RecapTransaction.Direction.IN,
            amount=Decimal("20"),
        )
        movement = StockMovementFactory(
            company=self.company,
            movement_type=StockMovement.MovementType.ADJUSTMENT,
            reason=StockMovement.AdjustmentReason.ADJUSTMENT,
            valuation_by_entity=[{"entity_id": str(self.entity.id), "amount": "0.50"}],
        )
        StockMovement.objects.filter(pk=movement.pk).update(occurred_at=end)
        StockValueEntryFactory(
            owner=self.entity,
            source_id=str(movement.pk),
            cause=StockValueEntry.Cause.ADJUSTMENT,
            remaining_cost=Decimal("0.50"),
            received_cost=Decimal("0"),
            occurred_at=end,
            owner_period="2020-09",
        )
        response = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"entity:{self.entity.id}", "period": "2020-09"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["assets"][0]["amount"], "120")
        self.assertEqual(response.data["re_statement"]["closing"], "11")
        inventory = next(
            row for row in response.data["ledger_blocks"] if row["block"] == "Inventory"
        )
        self.assertEqual(
            [(row["label"], row["amount"]) for row in inventory["in"]], [("Adjustment", "1")]
        )

    def test_frozen_payload_is_returned(self):
        payload = {"assets": [], "liabilities_equity": [], "re_statement": {}, "ledger_blocks": []}
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2020-09",
            is_opening=False,
            snapshot={"financial_position": {**payload, "scope": "foreign", "period": "bad"}},
        )
        response = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"entity:{self.entity.id}", "period": "2020-09"},
        )
        self.assertEqual(response.status_code, 200)
        for key, value in payload.items():
            self.assertEqual(response.data[key], value)
        self.assertEqual(response.data["scope"], f"entity:{self.entity.id}")
        self.assertIsInstance(response.data["period"], dict)


class FinancialPositionCashTest(TestCase):
    def test_internal_transfer_changes_balances_but_not_cash_ledger(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        first = CashAccountFactory(company=company, business_entity=entity, name="A")
        second = CashAccountFactory(company=company, business_entity=entity, name="B")
        close = PeriodCloseFactory(company=company, business_entity=entity)
        PeriodCloseBalanceFactory(
            company=company, period_close=close, cash_account=first, amount=Decimal("1000")
        )
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        end = datetime(2026, 10, 1, tzinfo=timezone.utc)
        outgoing = RecapTransactionFactory(
            company=company,
            cash_account=first,
            occurred_at=end,
            category=RecapCategory.TRANSFER,
            subcategory=None,
            direction=RecapTransaction.Direction.OUT,
            amount=Decimal("150"),
        )
        incoming = RecapTransactionFactory(
            company=company,
            cash_account=second,
            occurred_at=end,
            category=RecapCategory.TRANSFER,
            subcategory=None,
            direction=RecapTransaction.Direction.IN,
            amount=Decimal("150"),
            transfer_pair=outgoing,
        )
        outgoing.transfer_pair = incoming
        outgoing.save(update_fields=["transfer_pair"])
        balances, rows = financial_position_cash(company, entity, close, start, end)
        self.assertEqual([row["amount"] for row in balances], [Decimal("850"), Decimal("150")])
        self.assertEqual(rows, [])
        RecapTransactionFactory(
            company=company,
            cash_account=first,
            occurred_at=end,
            direction=RecapTransaction.Direction.IN,
            amount=Decimal("20"),
            label="Deposit",
        )
        balances, rows = financial_position_cash(company, entity, close, start, end)
        self.assertEqual([row["amount"] for row in balances], [Decimal("870"), Decimal("150")])
        self.assertEqual(rows, [{"timestamp": end, "label": "Deposit", "amount": Decimal("20")}])


class FinancialPositionAdjustmentsTest(TestCase):
    def test_frozen_position_uses_exact_entity_and_period(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        payload = {"assets": [], "liabilities_equity": [], "re_statement": [], "ledger_blocks": []}
        PeriodCloseFactory(
            company=company,
            business_entity=entity,
            period="2026-09",
            is_opening=False,
            snapshot={"financial_position": payload},
        )
        self.assertEqual(frozen_financial_position(company, entity, "2026-09"), payload)
        self.assertIsNone(frozen_financial_position(company, entity, "2026-10"))
        self.assertIsNone(frozen_financial_position(CompanyFactory(), entity, "2026-09"))

    def test_opening_marker_does_not_supply_a_frozen_report(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        PeriodCloseFactory(
            company=company,
            business_entity=entity,
            period="2026-09",
            is_opening=True,
            snapshot={"financial_position": {"assets": []}},
        )
        self.assertIsNone(frozen_financial_position(company, entity, "2026-09"))

    def test_adjustment_counts_in_its_event_month_not_its_entry_month(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        august, september, october = (
            datetime(2026, month, 1, tzinfo=timezone.utc) for month in (8, 9, 10)
        )
        movement = StockMovementFactory(
            company=company,
            movement_type=StockMovement.MovementType.ADJUSTMENT,
            reason=StockMovement.AdjustmentReason.ADJUSTMENT,
            occurred_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
            valuation_by_entity=[{"entity_id": str(entity.id), "amount": "5"}],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            cdate=datetime(2026, 8, 10, tzinfo=timezone.utc)
        )
        rows = financial_position_adjustments(company, [entity], september, october)
        self.assertEqual(
            [(row["amount"], row["timestamp"]) for row in rows],
            [(Decimal("5"), datetime(2026, 9, 10, tzinfo=timezone.utc))],
        )
        self.assertEqual(financial_position_adjustments(company, [entity], august, september), [])

    def test_adjustments_are_signed_scoped_and_dated(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        other = BusinessEntityFactory(company=company)
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        end = datetime(2026, 10, 1, tzinfo=timezone.utc)
        po = PurchaseOrderFactory(company=company, buying_entity=entity)
        movement = StockMovementFactory(
            company=company,
            movement_type=StockMovement.MovementType.ADJUSTMENT,
            reason=StockMovement.AdjustmentReason.ADJUSTMENT,
            valuation_by_entity=[
                {"entity_id": str(entity.id), "amount": "25.50"},
                {"entity_id": str(other.id), "amount": "99"},
            ],
        )
        StockMovement.objects.filter(pk=movement.pk).update(occurred_at=end)
        endorsed = StockMovementFactory(
            company=company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            valuation_by_entity=movement.valuation_by_entity,
        )
        StockMovement.objects.filter(pk=endorsed.pk).update(occurred_at=end)
        FreightFactory(company=company, purchase_order=po, occurred_at=end, amount=Decimal("7"))
        for kind, amount in [
            ("SHORT_RECEIPT_LOSS", "-10"),
            ("CREDIT_WRITE_OFF", "-4"),
            ("CREDIT_CONFIRMED", "3"),
            ("CREDIT_CONFIRMED", "0"),
            ("CREDIT_IN", "20"),
            ("CREDIT_OUT", "20"),
            ("GOODS_PAYMENT", "20"),
            ("FREIGHT_PAYMENT", "20"),
            ("SUPPLIER_REFUND", "20"),
            ("GOODS_SPREAD", "20"),
        ]:
            UpcomingFactory(
                company=company,
                purchase_order=po,
                occurred_at=end,
                kind=kind,
                amount=Decimal(amount),
            )
        UpcomingFactory(
            company=company,
            purchase_order=po,
            occurred_at=start,
            kind="SHORT_RECEIPT_LOSS",
            amount=Decimal("-50"),
        )
        other_po = PurchaseOrderFactory(company=company, buying_entity=other)
        UpcomingFactory(
            company=company,
            purchase_order=other_po,
            occurred_at=end,
            kind="SHORT_RECEIPT_LOSS",
            amount=Decimal("-60"),
        )
        foreign_company = CompanyFactory()
        foreign_po = PurchaseOrderFactory(company=foreign_company, buying_entity=entity)
        UpcomingFactory(
            company=foreign_company,
            purchase_order=foreign_po,
            occurred_at=end,
            kind="SHORT_RECEIPT_LOSS",
            amount=Decimal("-70"),
        )
        rows = financial_position_adjustments(company, [entity], start, end)
        self.assertCountEqual(
            [(row["block"], row["amount"]) for row in rows],
            [
                ("Inventory", Decimal("25.50")),
                ("Inventory", Decimal("-7")),
                ("Upcoming Inventory", Decimal("-10")),
                ("Upcoming Inventory", Decimal("-4")),
                ("Upcoming Inventory", Decimal("3")),
            ],
        )
        self.assertTrue(
            all(
                row["entity_id"] == str(entity.id)
                and row["timestamp"] == end
                and row["label"] == "Adjustment"
                for row in rows
            )
        )
