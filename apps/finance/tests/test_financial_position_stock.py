from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import factory
from django.db import connection
from django.db.models import F
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.tests.factories import create_mirror_of
from apps.finance.financial_position_report import financial_position_report
from apps.finance.financial_position_stock import (
    financial_position_stock,
    financial_position_stock_rows,
)
from apps.finance.models import (
    PeriodClose,
    PurchaseOrderFinanceAction,
    PurchaseOrderUpcomingEntry,
)
from apps.finance.selectors import resolve_scope
from apps.finance.services.period_service import COMPANY_TZ, period_bounds, period_for
from apps.finance.tests.factories import (
    AccountsPayableFactory,
    CashAccountFactory,
    PaymentRecordFactory,
    PeriodCloseFactory,
)
from apps.finance.tests.test_financial_position import UpcomingFactory
from apps.inventory.models import ProductCogs, StockMovement, StockValueEntry
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.services.stock_value_service import (
    LayerValue,
    stock_change,
    write_stock_values,
)
from apps.inventory.tests.factories import (
    ProductCogsFactory,
    StockMovementFactory,
    StockValueEntryFactory,
)
from apps.inventory.tests.test_stock_value import (
    APRIL,
    MARCH,
    StockValueTestCase,
    write_starting_balances,
)
from apps.marketplace.tests.factories import BusinessEntityFactory
from apps.purchasing.models import PurchaseOrder
from apps.purchasing.services.po_import_service import PurchaseOrderImportService
from apps.purchasing.tests.factories import (
    PurchaseOrderDetailFactory,
    PurchaseOrderFactory,
    SupplierFactory,
)
from apps.sales.models import SalesReturn
from apps.sales.services.sales_service import SalesOrderService, SalesReturnService
from apps.sales.tests.factories import (
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory
from core.models import generate_ulid
from core.parsers.import_purchase_orders_parser import ParsedPoSheet, PoLineRow


class FinanceActionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PurchaseOrderFinanceAction


class FinancialPositionStockTest(TestCase):
    def test_paid_and_received_rows_are_scoped_and_signed(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        other = BusinessEntityFactory(company=company)
        po = PurchaseOrderFactory(company=company, buying_entity=entity)
        other_po = PurchaseOrderFactory(company=company, buying_entity=other)
        detail = PurchaseOrderDetailFactory(company=company, purchase_order=po)
        now = timezone.now()
        UpcomingFactory(
            company=company,
            purchase_order=po,
            occurred_at=now,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("100"),
        )
        UpcomingFactory(
            company=company,
            purchase_order=other_po,
            occurred_at=now,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("500"),
        )
        current = period_for(company, now)
        StockValueEntryFactory(
            owner=entity,
            purchase_order_detail=detail,
            cause=StockValueEntry.Cause.RECEIPT,
            remaining_cost=Decimal("30"),
            received_cost=Decimal("30"),
            occurred_at=now,
            owner_period=current,
        )
        stocks = financial_position_stock(company, [entity], current)
        rows = financial_position_stock_rows(company, [entity], current, stocks)[str(entity.pk)]
        self.assertCountEqual(
            [row["amount"] for row in rows["Upcoming Inventory"]], [Decimal("100"), Decimal("-30")]
        )
        self.assertEqual([row["amount"] for row in rows["Inventory"]], [Decimal("30")])

    def test_endorsement_enters_the_ledger_in_its_event_month_not_its_entry_month(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        movement = StockMovementFactory(
            company=company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            occurred_at=datetime(2026, 9, 10, tzinfo=UTC),
            valuation_by_entity=[{"entity_id": str(entity.id), "amount": "-12.50"}],
        )
        StockValueEntryFactory(
            owner=entity,
            source_id=str(movement.pk),
            cause=StockValueEntry.Cause.ADJUSTMENT,
            remaining_cost=Decimal("-12.50"),
            received_cost=Decimal("0"),
            occurred_at=movement.occurred_at,
            owner_period="2026-09",
        )

        def inventory_rows(period: str) -> list[tuple[str, datetime | None]]:
            stocks = financial_position_stock(company, [entity], period)
            rows = financial_position_stock_rows(company, [entity], period, stocks)
            return [(row["label"], row["timestamp"]) for row in rows[str(entity.pk)]["Inventory"]]

        self.assertEqual(
            inventory_rows("2026-09"), [("Endorse", datetime(2026, 9, 10, tzinfo=UTC))]
        )
        self.assertEqual(inventory_rows("2026-08"), [])

    def test_owned_stock_uses_exact_and_legacy_costs(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        other = BusinessEntityFactory(company=company)
        ProductCogsFactory(
            company=company, buying_entity=entity, remaining_qty=2, remaining_cost=Decimal("15.25")
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            remaining_qty=3,
            remaining_cost=None,
            cogs_amount=Decimal("10"),
        )
        ProductCogsFactory(
            company=company, buying_entity=other, remaining_qty=1, remaining_cost=Decimal("100")
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            remaining_qty=1,
            remaining_cost=Decimal("50"),
            is_active=False,
        )
        write_starting_balances()
        current = period_for(company, timezone.now())
        figures = financial_position_stock(company, [entity], current)[str(entity.pk)]
        self.assertEqual(figures["inventory"], Decimal("95.25"))

    def test_upcoming_deducts_received_stock_once_per_purchase_order(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        po = PurchaseOrderFactory(company=company, buying_entity=entity)
        detail = PurchaseOrderDetailFactory(company=company, purchase_order=po)
        UpcomingFactory(
            company=company,
            purchase_order=po,
            occurred_at=timezone.now(),
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("100"),
        )
        ProductCogsFactory(
            company=company,
            buying_entity=entity,
            purchase_order_detail=detail,
            transaction_date=date.today(),
            original_qty=3,
            original_cost=Decimal("30"),
            remaining_qty=2,
            remaining_cost=Decimal("20"),
            is_active=False,
        )
        write_starting_balances()
        current = period_for(company, timezone.now())
        figures = financial_position_stock(company, [entity], current)[str(entity.pk)]
        self.assertEqual(figures["upcoming_inventory"], Decimal("70"))


class MonthEndStockTestCase(StockValueTestCase):
    client_class = APIClient
    client: APIClient

    def setUp(self) -> None:
        super().setUp()
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="admin")
        self.client.force_authenticate(user=user)

    def position(self, period: str, scope: str = "") -> Any:
        response = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": scope or f"entity:{self.entity.pk}", "period": period},
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def figures(self, period: str, scope: str = "") -> tuple[Any, ...]:
        """Inventory, Upcoming Inventory, Total Assets, Difference."""
        report = self.position(period, scope)
        assets = {row["key"]: row["amount"] for row in report["assets"]}
        liabilities = {row["key"]: row["amount"] for row in report["liabilities_equity"]}
        return (
            assets["inventory"],
            assets["upcoming_inventory"],
            assets["total"],
            liabilities["difference"],
        )

    def order(self, detail_qty: int = 10) -> Any:
        po = PurchaseOrderFactory(
            company=self.company, warehouse=self.warehouse, buying_entity=self.entity
        )
        PurchaseOrderDetailFactory(
            company=self.company,
            purchase_order=po,
            product_variant=self.variant,
            ordered_qty=detail_qty,
            received_qty=detail_qty,
        )
        # A database trigger sets the order number on insert.
        po.refresh_from_db()
        return po

    def receive(self, po: Any, day: date, qty: int, previous: int = 0) -> None:
        InventoryService().update_cogs_on_po(
            po,
            PurchaseOrder.POStatus.DELIVERED,
            [
                {
                    "product_variant_id": str(self.variant.pk),
                    "purchase_order_detail": po.order_details.get(),
                    "unit_price_base": Decimal("100.00"),
                    "received_date": day,
                    "received_qty": qty,
                    "updated_qty": previous,
                }
            ],
            freight_bill=Decimal("0"),
            value_fee_bills=(Decimal("0"), Decimal("0")),
        )

    def pay(self, po: Any, amount: str, occurred_at: datetime) -> None:
        UpcomingFactory(
            company=self.company,
            purchase_order=po,
            occurred_at=occurred_at,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal(amount),
        )

    def sell(self, qty: int, occurred_at: datetime, seller: Any = None) -> Any:
        order = SalesOrderFactory(company=self.company, warehouse=self.warehouse)
        SalesOrderItemFactory(
            sales_order=order,
            product_variant=self.variant,
            business_entity=seller or self.entity,
            quantity=qty,
        )
        SalesOrderService().confirm_order(order, occurred_at)
        return order

    def march_flows(self) -> Any:
        """Hand-worked March: Inventory 1000 + 200 - 400 = 800, Upcoming 500 + 200 + 0 = 700."""
        received, unreceived, overreceived = self.order(), self.order(), self.order(2)
        self.receive(received, date(2026, 3, 5), 10)
        self.pay(received, "1500", MARCH)
        self.pay(unreceived, "200", MARCH)
        self.receive(overreceived, date(2026, 3, 7), 2)
        self.pay(overreceived, "50", MARCH)
        self.sell(4, MARCH)
        return received

    def close(self, period: str, account: Any) -> None:
        response = self.client.post(
            "/finance/periods/close/",
            {
                "entity": str(self.entity.pk),
                "period": period,
                "statement_balances": [{"account": str(account.pk), "amount": "0.00"}],
                "confirm_empty": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def reopen(self, period: str) -> None:
        response = self.client.post(
            "/finance/periods/reopen/",
            {"entity": str(self.entity.pk), "period": period, "reason": "Late adjustment"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def opening(self, period: str) -> Any:
        PeriodCloseFactory(company=self.company, business_entity=self.entity, period=period)
        return CashAccountFactory(company=self.company, business_entity=self.entity)

    def return_one(self, order: Any, occurred_at: datetime) -> None:
        sales_return = SalesReturnFactory(
            sales_order=order, status=SalesReturn.ReturnStatus.APPROVED
        )
        SalesReturnItemFactory(sales_return=sales_return, sales_order_item=order.items.get())
        SalesReturnService().receive_return(sales_return, occurred_at)

    def settle_freight(self, po: Any, amount: str, occurred_at: datetime) -> None:
        InventoryService().update_cogs_on_po(
            po,
            PurchaseOrder.POStatus.COMPLETED,
            [],
            freight_bill=Decimal(amount),
            value_fee_bills=(Decimal("0"), Decimal("0")),
            closing_at=occurred_at,
        )

    def blocks(self, period: str, scope: str = "") -> dict[str, list[tuple[str, Decimal]]]:
        """(label, amount) rows of the two stock ledger blocks."""
        return {
            block["block"]: [
                (row["label"], Decimal(row["amount"])) for row in block["in"] + block["out"]
            ]
            for block in self.position(period, scope)["ledger_blocks"]
            if block["block"] in ("Inventory", "Upcoming Inventory")
        }

    def assert_blocks_tie(
        self, period: str, entity: Any = None, scope: str = "", starting_month: bool = False
    ) -> None:
        """Last month's line + the rows = this month's line, on the exact report."""
        previous = period_for(self.company, period_bounds(self.company, period)[0])
        scope = scope or f"entity:{(entity or self.entity).pk}"
        before, after = (
            financial_position_report(self.company, {"scope": scope, "period": month}, exact=True)
            for month in (previous, period)
        )
        for key, title in (
            ("inventory", "Inventory"),
            ("upcoming_inventory", "Upcoming Inventory"),
        ):
            opening, closing = (
                next(line["amount"] for line in report["assets"] if line["key"] == key)
                for report in (before, after)
            )
            block = next(row for row in after["ledger_blocks"] if row["block"] == title)
            total = sum(
                (Decimal(row["amount"]) for row in block["in"] + block["out"]), Decimal("0")
            )
            if starting_month:
                self.assertIsNone(opening, (period, title))
                opening = "0"
            else:
                self.assertIsNotNone(opening, (period, title))
            self.assertEqual(Decimal(opening) + total, Decimal(closing), (period, title))


class MonthEndStockAPITest(MonthEndStockTestCase):
    def test_past_month_stock_is_unchanged_by_later_sales_corrections_and_settlements(
        self,
    ) -> None:
        received = self.march_flows()
        self.assertEqual(self.figures("2026-03")[:2], ("800", "700"))

        self.sell(1, APRIL)
        self.assertEqual(self.figures("2026-03")[:2], ("800", "700"))
        self.receive(received, date(2026, 3, 5), 8, previous=10)
        self.assertEqual(self.figures("2026-03")[:2], ("800", "700"))
        service = InventoryService()
        service.settle_po_goods_cost(
            received, {str(received.order_details.get().pk): Decimal("2000.00")}, APRIL
        )
        self.assertEqual(self.figures("2026-03")[:2], ("800", "700"))
        service.update_cogs_on_po(
            received,
            PurchaseOrder.POStatus.COMPLETED,
            [],
            freight_bill=Decimal("100.00"),
            value_fee_bills=(Decimal("0"), Decimal("0")),
            closing_at=APRIL,
        )

        self.assertEqual(self.figures("2026-03")[:2], ("800", "700"))
        self.assert_blocks_tie("2026-03")
        self.assert_blocks_tie("2026-04")
        self.assert_blocks_tie(period_for(self.company, timezone.now()))
        causes = set(StockValueEntry.objects.values_list("cause", flat=True))
        self.assertLessEqual(
            {
                StockValueEntry.Cause.RECEIPT_CORRECTION,
                StockValueEntry.Cause.GOODS_SETTLEMENT,
                StockValueEntry.Cause.FREIGHT_SETTLEMENT,
            },
            causes,
        )

    def test_running_month_equals_the_live_layers(self) -> None:
        now = timezone.now()
        today = now.astimezone(COMPANY_TZ).date()
        po = self.order()
        self.receive(po, today, 10)
        self.pay(po, "1500", now)
        self.sell(3, timezone.now())
        SalesOrderService().cancel_order(self.sell(2, timezone.now()), timezone.now())
        base = {"variant_id": str(self.variant.pk), "warehouse_id": str(self.warehouse.pk)}
        InventoryService().adjust_stock_batch(
            [
                {**base, "type": "add", "qty": 2, "unit_cost": Decimal("50.00")},
                {
                    **base,
                    "type": "min",
                    "qty": 1,
                    "reason": StockMovement.AdjustmentReason.ADJUSTMENT,
                },
            ],
            company_id=str(self.company.pk),
            costed=True,
        )
        InventoryService().settle_po_goods_cost(
            po, {str(po.order_details.get().pk): Decimal("1200.00")}, timezone.now()
        )

        live = sum(
            (layer.inventory_cost for layer in ProductCogs.objects.filter(company=self.company)),
            Decimal("0"),
        )
        received = sum(
            (
                layer.received_cost
                for layer in ProductCogs.objects.filter(purchase_order_detail__purchase_order=po)
            ),
            Decimal("0"),
        )

        def rounded(value: Decimal) -> str:
            return str(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        self.assertEqual(
            self.figures(period_for(self.company, timezone.now()))[:2],
            (rounded(live), rounded(max(Decimal("0"), Decimal("1500") - received))),
        )
        self.assert_blocks_tie(period_for(self.company, timezone.now()))

    def test_stock_counts_in_its_owner_period_not_the_month_it_occurred(self) -> None:
        po = self.order()
        self.pay(po, "500", MARCH)
        StockValueEntryFactory(
            owner=self.entity,
            purchase_order_detail=po.order_details.get(),
            cause=StockValueEntry.Cause.RECEIPT,
            remaining_cost=Decimal("100.00"),
            received_cost=Decimal("300.00"),
            occurred_at=MARCH,
            owner_period="2026-04",
        )

        self.assertEqual(self.figures("2026-03")[:2], ("0", "500"))
        self.assertEqual(self.figures("2026-04")[:2], ("100", "200"))

    def test_money_counts_up_to_the_cutoff_and_never_from_the_future(self) -> None:
        po = self.order()
        cutoff = period_bounds(self.company, "2026-03")[1]
        self.pay(po, "100", cutoff)
        self.pay(po, "7", cutoff + timedelta(seconds=1))
        self.pay(po, "9", timezone.now() + timedelta(hours=1))

        self.assertEqual(self.figures("2026-03")[1], "100")
        self.assertEqual(self.figures("2026-04")[1], "107")
        self.assertEqual(self.figures(period_for(self.company, timezone.now()))[1], "107")

    def test_closing_freezes_stock_total_assets_and_difference(self) -> None:
        self.march_flows()
        account = self.opening("2026-02")
        before = self.figures("2026-03")
        self.assertEqual(before[:2], ("800", "700"))
        self.assertIsNotNone(before[3])

        self.close("2026-03", account)

        self.assertEqual(self.figures("2026-03"), before)
        snapshot = PeriodClose.objects.get(period="2026-03").snapshot
        exact = {
            row["key"]: row["amount"] for row in snapshot["financial_position_exact"]["assets"]
        }
        self.assertEqual((exact["inventory"], exact["upcoming_inventory"]), ("800.00", "700.00"))
        self.assertNotIn("stock_available_from", snapshot["financial_position"])

        self.sell(1, APRIL)
        self.pay(self.order(), "300", MARCH)

        self.assertEqual(self.figures("2026-03"), before)
        self.assertIsNone(self.position("2026-03")["stock_available_from"])
        self.assert_blocks_tie("2026-03")

    def test_backdated_adjustment_and_endorsement_leave_difference_unchanged(self) -> None:
        current = period_for(self.company, timezone.now())
        moment = period_bounds(self.company, current)[0] - timedelta(days=1)
        previous = period_for(self.company, moment)
        account = self.opening(period_for(self.company, period_bounds(self.company, previous)[0]))
        base = {
            "variant_id": str(self.variant.pk),
            "warehouse_id": str(self.warehouse.pk),
            "occurred_at": moment,
        }

        def adjust(*updates: dict[str, Any]) -> None:
            InventoryService().adjust_stock_batch(
                [{**base, **update} for update in updates],
                company_id=str(self.company.pk),
                costed=True,
            )

        add = {"type": "add", "qty": 10, "unit_cost": Decimal("100.00")}
        adjust(add)
        # 10 at 100 = 1000 before; +10 at 100 = 2000; endorsing 2 at the FIFO cost 100 = 1800.
        for reason, inventory in (
            (StockMovement.AdjustmentReason.ADJUSTMENT, "2000"),
            (StockMovement.AdjustmentReason.ENDORSE, "1800"),
        ):
            with self.subTest(reason=reason):
                month = self.figures(previous)
                self.close(previous, account)
                running = self.figures(current)
                self.assertIsNotNone(month[3])
                self.assertIsNotNone(running[3])
                self.reopen(previous)

                if reason == StockMovement.AdjustmentReason.ENDORSE:
                    adjust({"type": "min", "qty": 2, "reason": reason})
                else:
                    adjust(add)

                changed = self.figures(previous)
                self.assertEqual(changed[0], inventory)
                self.assertEqual(changed[3], month[3])
                self.assert_blocks_tie(previous)
                self.assert_blocks_tie(current)
                self.close(previous, account)
                self.assertEqual(self.figures(current)[3], running[3])
                self.reopen(previous)


class StockAvailabilityAPITest(MonthEndStockTestCase):
    """`self.entity` has no starting balance; `early` starts in March, `late` in May."""

    # A month closed while its stock was unavailable.
    EMPTY_STOCK_SNAPSHOT = {
        "assets": [
            {"key": key, "label": key, "amount": None}
            for key in ("inventory", "upcoming_inventory", "total")
        ],
        "liabilities_equity": [{"key": "difference", "label": "Difference", "amount": None}],
        "re_statement": {},
        "ledger_blocks": [],
    }

    def setUp(self) -> None:
        super().setUp()
        self.early = self.starting_entity(datetime(2026, 3, 9, 20, tzinfo=UTC))
        self.late = self.starting_entity(datetime(2026, 5, 10, 12, tzinfo=UTC))

    def starting_entity(self, moment: datetime) -> Any:
        entity = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        StockValueEntryFactory(
            owner=entity, occurred_at=moment, owner_period=period_for(self.company, moment)
        )
        return entity

    def test_month_before_the_starting_balance_has_no_stock_values(self) -> None:
        scope = f"entity:{self.early.pk}"

        self.assertEqual(self.figures("2026-02", scope), (None, None, None, None))
        self.assertEqual(self.position("2026-02", scope)["stock_available_from"], "2026-03-10")
        self.assertEqual(self.figures("2026-03", scope)[:2], ("100", "0"))
        self.assertIsNone(self.position("2026-03", scope)["stock_available_from"])

    def test_entity_without_a_starting_balance_has_values_in_every_month(self) -> None:
        self.assertEqual(self.figures("2020-09")[:2], ("0", "0"))
        self.assertIsNone(self.position("2020-09")["stock_available_from"])

    def test_future_month_has_no_stock_values_and_no_date(self) -> None:
        future = period_for(self.company, timezone.now() + timedelta(days=62))
        scope = f"entity:{self.early.pk}"

        self.assertEqual(self.figures(future, scope), (None, None, None, None))
        self.assertIsNone(self.position(future, scope)["stock_available_from"])

    def test_one_unavailable_entity_empties_the_sums_and_the_latest_date_is_returned(
        self,
    ) -> None:
        for scope in ("company", f"brand:{self.entity.brand_id}"):
            with self.subTest(scope=scope):
                for period in ("2026-02", "2026-04"):
                    self.assertEqual(self.figures(period, scope), (None, None, None, None))
                    self.assertEqual(
                        self.position(period, scope)["stock_available_from"], "2026-05-10"
                    )
                self.assertEqual(self.figures("2026-05", scope)[:2], ("200", "0"))
                self.assertIsNone(self.position("2026-05", scope)["stock_available_from"])

    def test_month_closed_with_empty_stock_stays_empty_until_reopened_and_closed(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.early)
        PeriodCloseFactory(company=self.company, business_entity=self.early, period="2026-03")
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.early,
            period="2026-04",
            is_opening=False,
            snapshot={"financial_position": self.EMPTY_STOCK_SNAPSHOT},
        )
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-04",
            is_opening=False,
            snapshot={"financial_position": self.EMPTY_STOCK_SNAPSHOT},
        )
        self.entity, without_balance = self.early, self.entity

        self.assertEqual(self.figures("2026-04"), (None, None, None, None))
        self.assertEqual(self.position("2026-04")["stock_available_from"], "2026-03-10")
        scope = f"entity:{without_balance.pk}"
        self.assertIsNone(self.position("2026-04", scope)["stock_available_from"])
        # Without the May entity, the only date left in the company comes from a frozen month.
        StockValueEntry.objects.filter(owner=self.late).delete()
        self.assertEqual(self.position("2026-04", "company")["stock_available_from"], "2026-03-10")

        self.reopen("2026-04")
        self.close("2026-04", account)

        self.assertEqual(self.figures("2026-04")[:2], ("100", "0"))
        self.assertIsNone(self.position("2026-04")["stock_available_from"])

    def test_month_before_the_starting_balance_stays_empty_after_reopen_and_close(
        self,
    ) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.early)
        PeriodCloseFactory(company=self.company, business_entity=self.early, period="2026-01")
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.early,
            period="2026-02",
            is_opening=False,
            snapshot={"financial_position": self.EMPTY_STOCK_SNAPSHOT},
        )
        self.entity = self.early

        self.reopen("2026-02")
        self.close("2026-02", account)

        self.assertEqual(self.figures("2026-02"), (None, None, None, None))
        self.assertEqual(self.position("2026-02")["stock_available_from"], "2026-03-10")

    def test_stock_queries_do_not_grow_with_the_number_of_entities(self) -> None:
        for entity in (self.early, self.late):
            po = PurchaseOrderFactory(company=self.company, buying_entity=entity)
            self.pay(po, "10", MARCH)

        with self.assertNumQueries(4):
            financial_position_stock(self.company, [self.early], "2026-05")
        with self.assertNumQueries(4):
            financial_position_stock(self.company, [self.entity, self.early, self.late], "2026-05")

        def stock_queries(scope: str) -> int:
            with CaptureQueriesContext(connection) as captured:
                self.position("2026-05", scope)
            table = StockValueEntry._meta.db_table
            return sum(table in query["sql"] for query in captured.captured_queries)

        self.assertEqual(stock_queries("company"), stock_queries(f"entity:{self.early.pk}"))


class SupplierPayableTest(MonthEndStockTestCase):
    def billed(self, po: Any = None) -> Any:
        po = po or self.order()
        AccountsPayableFactory(company=po.company, purchase_order=po)
        return po

    def arrive(self, po: Any, cost: str, occurred_at: datetime = MARCH) -> None:
        StockValueEntryFactory(
            owner=po.buying_entity,
            purchase_order_detail=po.order_details.get(),
            cause=StockValueEntry.Cause.RECEIPT,
            remaining_cost=Decimal(cost),
            received_cost=Decimal(cost),
            occurred_at=occurred_at,
            owner_period=period_for(po.company, occurred_at),
        )

    def plain_pay(self, po: Any, amount: str, day: date = date(2026, 3, 10)) -> Any:
        return PaymentRecordFactory(
            accounts_payable=po.payable, amount=Decimal(amount), payment_date=day
        )

    def stock(self, period: str = "2026-03") -> tuple[Decimal | None, Decimal | None]:
        """Supplier Payable and Upcoming Inventory of `self.entity`."""
        figures = financial_position_stock(self.company, [self.entity], period)[str(self.entity.pk)]
        return figures["supplier_payable"], figures["upcoming_inventory"]

    def test_received_unpaid_order_owes_its_full_value(self) -> None:
        po = self.billed()
        self.arrive(po, "400")

        self.assertEqual(self.stock(), (Decimal("400"), Decimal("0")))

    def test_part_paid_order_with_nothing_received_owes_nothing(self) -> None:
        po = self.billed()
        self.pay(po, "100", MARCH)
        self.plain_pay(po, "50")

        self.assertEqual(self.stock(), (Decimal("0"), Decimal("100")))

    def test_payment_with_a_finance_action_is_counted_once(self) -> None:
        po = self.billed()
        self.arrive(po, "400")
        action = FinanceActionFactory(
            company=self.company,
            purchase_order=po,
            kind=PurchaseOrderFinanceAction.Kind.GOODS_PAYMENT,
            request_id="supplier-payable",
            payload_hash="0" * 64,
            occurred_at=MARCH,
            amount=Decimal("150"),
            payment=self.plain_pay(po, "150"),
        )
        UpcomingFactory(
            company=self.company,
            purchase_order=po,
            action=action,
            occurred_at=MARCH,
            kind=PurchaseOrderUpcomingEntry.Kind.GOODS_PAYMENT,
            amount=Decimal("150"),
        )

        self.assertEqual(self.stock()[0], Decimal("250"))

    def test_order_fully_paid_without_a_finance_action_owes_nothing(self) -> None:
        po = self.billed()
        self.arrive(po, "400")
        self.plain_pay(po, "150")
        self.plain_pay(po, "250")

        self.assertEqual(self.stock()[0], Decimal("0"))

    def test_short_receipt_loss_offsets_the_payment_for_missing_goods(self) -> None:
        po = self.billed()
        self.arrive(po, "400")
        self.plain_pay(po, "500")
        UpcomingFactory(
            company=self.company,
            purchase_order=po,
            occurred_at=MARCH,
            kind=PurchaseOrderUpcomingEntry.Kind.SHORT_RECEIPT_LOSS,
            amount=Decimal("-100"),
        )

        self.assertEqual(self.stock()[0], Decimal("0"))

    def test_overpaid_order_does_not_reduce_another_orders_debt(self) -> None:
        overpaid, unpaid = self.billed(), self.billed()
        self.arrive(overpaid, "100")
        self.plain_pay(overpaid, "900")
        self.arrive(unpaid, "400")

        self.assertEqual(self.stock()[0], Decimal("400"))

    def test_received_order_without_a_bill_owes_nothing(self) -> None:
        self.arrive(self.order(), "400")

        self.assertEqual(self.stock()[0], Decimal("0"))

    def test_other_entities_and_companies_are_not_counted(self) -> None:
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        for entity in (other, BusinessEntityFactory()):
            po = PurchaseOrderFactory(company=entity.company, buying_entity=entity)
            PurchaseOrderDetailFactory(company=entity.company, purchase_order=po)
            self.arrive(self.billed(po), "400")

        self.assertEqual(self.stock()[0], Decimal("0"))

    def test_receipt_and_payment_after_the_cutoff_wait_for_their_period(self) -> None:
        paid_later, received_later = self.billed(), self.billed()
        self.arrive(paid_later, "400")
        self.plain_pay(paid_later, "400", date(2026, 4, 10))
        self.arrive(received_later, "70", APRIL)

        self.assertEqual(self.stock("2026-03")[0], Decimal("400"))
        self.assertEqual(self.stock("2026-04")[0], Decimal("70"))

    def test_report_adds_the_debt_to_liabilities_and_stays_balanced(self) -> None:
        self.arrive(self.billed(), "400")
        other = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        po = PurchaseOrderFactory(company=self.company, buying_entity=other)
        PurchaseOrderDetailFactory(company=self.company, purchase_order=po)
        self.arrive(self.billed(po), "60")

        for scope, debt in ((f"entity:{self.entity.pk}", "400"), ("company", "460")):
            with self.subTest(scope=scope):
                report = self.position("2026-03", scope)
                liabilities = report["liabilities_equity"]
                self.assertEqual(
                    [row["key"] for row in liabilities[:2]], ["other_payable", "supplier_payable"]
                )
                self.assertEqual(liabilities[1]["label"], "Supplier Payable")
                self.assertEqual(liabilities[1]["amount"], debt)
                amounts = {row["key"]: row["amount"] for row in liabilities}
                # The received goods are the only asset and the debt the only liability.
                self.assertEqual(amounts["total"], debt)
                self.assertEqual(amounts["difference"], "0")

    def test_period_without_stock_values_has_no_debt_total_or_difference(self) -> None:
        future = period_for(self.company, timezone.now() + timedelta(days=62))

        report = self.position(future)

        amounts = {row["key"]: row["amount"] for row in report["liabilities_equity"]}
        self.assertEqual(
            (amounts["supplier_payable"], amounts["total"], amounts["difference"]),
            (None, None, None),
        )

    def test_company_scope_keeps_line_order_when_a_frozen_month_predates_the_line(self) -> None:
        BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        # Freeze whichever entity the report reads first.
        first = list(resolve_scope(self.company, "company"))[0]
        report = self.client.get(
            "/finance/reports/financial-position/",
            {"scope": f"entity:{first.pk}", "period": "2026-03"},
        ).json()
        frozen = {
            key: report[key]
            for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
        }
        frozen["liabilities_equity"] = [
            row for row in frozen["liabilities_equity"] if row["key"] != "supplier_payable"
        ]
        PeriodCloseFactory(
            company=self.company,
            business_entity=first,
            period="2026-03",
            is_opening=False,
            snapshot={"financial_position": frozen},
        )

        liabilities = self.position("2026-03", "company")["liabilities_equity"]

        self.assertEqual(
            [row["key"] for row in liabilities[:2]], ["other_payable", "supplier_payable"]
        )
        self.assertIsNone(liabilities[1]["amount"])


class StockLedgerBlocksAPITest(MonthEndStockTestCase):
    maxDiff = None

    def assert_rows(self, period: str, block: str, expected: list[tuple[str, str]]) -> None:
        self.assertCountEqual(
            self.blocks(period)[block], [(label, Decimal(amount)) for label, amount in expected]
        )

    def test_every_cause_has_its_row_and_both_blocks_tie(self) -> None:
        po = self.order()
        number = po.purchase_order_number
        self.receive(po, date(2026, 4, 1), 10)
        self.pay(po, "1500", APRIL)
        InventoryService().update_cogs_on_po(
            po,
            PurchaseOrder.POStatus.DELIVERED,
            [
                {
                    "product_variant_id": str(self.variant.pk),
                    "purchase_order_detail": po.order_details.get(),
                    "unit_price_base": Decimal("100.00"),
                    "received_date": date(2026, 4, 1),
                    "received_qty": 8,
                    "updated_qty": 10,
                }
            ],
            freight_bill=Decimal("0"),
            value_fee_bills=(Decimal("0"), Decimal("0")),
            closing_at=APRIL,
        )
        order = self.sell(3, APRIL)
        SalesOrderService().cancel_order(self.sell(2, APRIL), APRIL)
        self.return_one(order, APRIL)
        base = {
            "variant_id": str(self.variant.pk),
            "warehouse_id": str(self.warehouse.pk),
            "occurred_at": APRIL,
        }
        # A manual add is dated before the existing layers, so it comes after the reductions.
        for update in (
            {"type": "min", "qty": 1, "reason": StockMovement.AdjustmentReason.ADJUSTMENT},
            {"type": "min", "qty": 1, "reason": StockMovement.AdjustmentReason.ENDORSE},
            {"type": "add", "qty": 2, "unit_cost": Decimal("50.00")},
        ):
            InventoryService().adjust_stock_batch(
                [{**base, **update}], company_id=str(self.company.pk), costed=True
            )
        InventoryService().settle_po_goods_cost(
            po, {str(po.order_details.get().pk): Decimal("500.00")}, APRIL
        )
        self.settle_freight(po, "40.00", APRIL)
        # After every reduction, so the FIFO costs above do not move.
        write_stock_values(
            self.company,
            StockValueEntry.Cause.OPENING_STOCK,
            [stock_change(self.layer(original_qty=2, remaining_qty=2), LayerValue(), APRIL)],
        )
        self.import_over(self.paid_and_received_order())

        # 1000 - 200 - 300 + 100 + 100 - 100 - 100 - 300 + 40 = 240, then + 200 opening stock
        # and + 200 - 200 for the replaced order.
        self.assertEqual(self.figures("2026-04")[:2], ("440", "960"))
        self.assert_rows(
            "2026-04",
            "Inventory",
            [
                (f"{number}: Receipt", "1000"),
                (f"{number}: Receipt correction", "-200"),
                (f"Sales COGS {order.sales_channel.pk}", "-200"),
                ("Adjustment", "100"),
                ("Adjustment", "-100"),
                ("Endorse", "-100"),
                (f"{number}: Goods spread into inventory", "-300"),
                (f"{number}: Freight settlement", "40"),
                ("Opening stock", "200"),
                # The import cut the replaced order's link, so its receipt has no number.
                ("Receipt", "200"),
                ("Import reversal", "-200"),
            ],
        )
        self.assert_rows(
            "2026-04",
            "Upcoming Inventory",
            [
                (f"{number}: Goods payment", "1500"),
                (f"{number}: Receipt", "-1000"),
                (f"{number}: Receipt correction", "200"),
                (f"{number}: Goods spread into inventory", "300"),
                (f"{number}: Freight settlement", "-40"),
            ],
        )
        self.assert_blocks_tie("2026-04")

    def paid_and_received_order(self) -> Any:
        po = self.order(2)
        # Received before orders recorded freight: the import refuses to replace any other.
        layer = self.layer(
            reference_number=po.purchase_order_number,
            purchase_order_detail=po.order_details.get(),
            transaction_date=date(2026, 4, 2),
            original_qty=2,
            remaining_qty=2,
        )
        write_stock_values(
            self.company,
            StockValueEntry.Cause.RECEIPT,
            [stock_change(layer, LayerValue(), APRIL)],
        )
        self.pay(po, "300", APRIL)
        return po

    def import_over(self, po: Any) -> None:
        """Replace `po` through the purchase order import, which reuses its number."""
        year, sequence = (int(part) for part in po.purchase_order_number.split("-")[1:])
        sheet = ParsedPoSheet(
            sheet_name="PO Recap",
            po_date=date(year, 4, 2),
            exchange_rate=100,
            rows=[PoLineRow(self.variant.sku_variant_code, 2, Decimal("1"), 0)],
        )
        PurchaseOrderImportService().import_purchase_orders(
            company=self.company,
            warehouse=self.warehouse,
            supplier=SupplierFactory(company=self.company),
            parsed_sheets=[sheet],
            variant_map={self.variant.sku_variant_code: str(self.variant.pk)},
            po_year_counter={year: sequence - 1},
        )

    def test_upcoming_ties_for_a_received_cost_below_zero_without_money(self) -> None:
        po = self.order()
        for cause, amount, occurred_at, period in (
            (StockValueEntry.Cause.RECEIPT_CORRECTION, "-50", MARCH, "2026-03"),
            (StockValueEntry.Cause.RECEIPT, "100", APRIL, "2026-04"),
        ):
            StockValueEntryFactory(
                owner=self.entity,
                purchase_order_detail=po.order_details.get(),
                cause=cause,
                remaining_cost=Decimal(amount),
                received_cost=Decimal(amount),
                occurred_at=occurred_at,
                owner_period=period,
            )
        number = po.purchase_order_number

        self.assertEqual(self.figures("2026-03")[1], "50")
        self.assert_rows("2026-03", "Upcoming Inventory", [(f"{number}: Receipt correction", "50")])
        self.assertEqual(self.figures("2026-04")[1], "0")
        self.assert_rows(
            "2026-04",
            "Upcoming Inventory",
            [(f"{number}: Receipt", "-100"), (f"{number}: Received before payment", "50")],
        )
        self.assert_blocks_tie("2026-03")
        self.assert_blocks_tie("2026-04")

    def test_company_blocks_tie_with_a_closed_and_a_live_entity(self) -> None:
        self.march_flows()
        account = self.opening("2026-02")
        closed = self.entity
        live = BusinessEntityFactory(company=self.company, brand=closed.brand)
        # `order()` buys for `self.entity`.
        self.entity = live
        # After march_flows, so its sale cannot take this older layer.
        earlier = self.order()
        self.receive(earlier, date(2026, 2, 10), 3)
        self.pay(earlier, "700", datetime(2026, 2, 10, 12, tzinfo=UTC))
        po = self.order()
        self.receive(po, date(2026, 3, 8), 10)
        self.pay(po, "1300", MARCH)
        self.entity = closed
        self.close("2026-03", account)

        # February is the live entity alone: 300 stock, 700 - 300 = 400 upcoming.
        self.assertEqual(self.figures("2026-02", "company")[:2], ("300", "400"))
        # March adds closed 800 and 700, live 1000 and 1300 - 1000 = 300.
        self.assertEqual(self.figures("2026-03", "company")[:2], ("2100", "1400"))
        self.assertIn(
            (f"{po.purchase_order_number}: Receipt", Decimal("1000")),
            self.blocks("2026-03", "company")["Inventory"],
        )
        self.assert_blocks_tie("2026-03", scope="company")

    def test_upcoming_block_ties_whatever_order_goods_and_money_arrive(self) -> None:
        paid_first, received_first, never_paid = self.order(), self.order(), self.order()
        self.pay(paid_first, "1500", MARCH)
        self.receive(paid_first, date(2026, 3, 12), 10)
        self.receive(received_first, date(2026, 3, 13), 10)
        self.receive(never_paid, date(2026, 3, 14), 10)
        self.pay(received_first, "1000", APRIL)

        self.assertEqual(self.figures("2026-03")[1], "500")
        self.assert_rows(
            "2026-03",
            "Upcoming Inventory",
            [
                (f"{paid_first.purchase_order_number}: Goods payment", "1500"),
                (f"{paid_first.purchase_order_number}: Receipt", "-1000"),
                (f"{received_first.purchase_order_number}: Receipt", "-1000"),
                (f"{received_first.purchase_order_number}: Received before payment", "1000"),
                (f"{never_paid.purchase_order_number}: Receipt", "-1000"),
                (f"{never_paid.purchase_order_number}: Received before payment", "1000"),
            ],
        )
        self.assertEqual(self.figures("2026-04")[1], "500")
        self.assert_rows(
            "2026-04",
            "Upcoming Inventory",
            [
                (f"{received_first.purchase_order_number}: Goods payment", "1000"),
                (f"{received_first.purchase_order_number}: Received before payment", "-1000"),
            ],
        )
        self.assert_blocks_tie("2026-03")
        self.assert_blocks_tie("2026-04")

    def test_starting_month_holds_everything_before_in_one_row(self) -> None:
        paid, unpaid = self.order(), self.order()
        self.pay(paid, "500", MARCH)
        for po, remaining, received in ((paid, "300", "400"), (unpaid, "200", "200")):
            StockValueEntryFactory(
                owner=self.entity,
                purchase_order_detail=po.order_details.get(),
                remaining_cost=Decimal(remaining),
                received_cost=Decimal(received),
                occurred_at=APRIL,
                owner_period="2026-04",
            )
        self.pay(paid, "50", APRIL)
        earlier = self.order()
        StockValueEntryFactory(
            owner=self.entity,
            purchase_order_detail=earlier.order_details.get(),
            cause=StockValueEntry.Cause.RECEIPT,
            occurred_at=MARCH,
            owner_period="2026-03",
        )

        self.assertEqual(self.figures("2026-04")[:2], ("600", "150"))
        self.assert_rows("2026-04", "Inventory", [("Starting balance", "600")])
        # 500 paid before - 700 received = -200; the two unpaid orders add back 200 and 100.
        self.assert_rows(
            "2026-04",
            "Upcoming Inventory",
            [
                ("Starting balance", "-200"),
                (f"{paid.purchase_order_number}: Goods payment", "50"),
                (f"{unpaid.purchase_order_number}: Received before payment", "200"),
                (f"{earlier.purchase_order_number}: Received before payment", "100"),
            ],
        )
        self.assert_rows(
            "2026-03",
            "Upcoming Inventory",
            [
                (f"{paid.purchase_order_number}: Goods payment", "500"),
                (f"{earlier.purchase_order_number}: Receipt", "-100"),
            ],
        )
        self.assert_blocks_tie("2026-04", starting_month=True)

    def test_sale_of_another_entitys_stock_lowers_the_owners_block_not_the_sellers(
        self,
    ) -> None:
        seller = BusinessEntityFactory(company=self.company)
        po = self.order()
        self.receive(po, date(2026, 3, 5), 10)
        self.pay(po, "1000", MARCH)
        self.sell(4, MARCH, seller=seller)

        self.assert_rows(
            "2026-03",
            "Inventory",
            [(f"{po.purchase_order_number}: Receipt", "1000"), ("Stock transfer", "-400")],
        )
        self.assertEqual(self.blocks("2026-03", f"entity:{seller.pk}")["Inventory"], [])
        self.assert_blocks_tie("2026-03")
        self.assert_blocks_tie("2026-03", seller)

    def test_closing_freezes_the_receipt_rows(self) -> None:
        received = self.march_flows()
        account = self.opening("2026-02")

        def ledger() -> Any:
            return self.client.get(
                "/finance/reports/financial-position/",
                {"scope": f"entity:{self.entity.pk}", "period": "2026-03"},
            ).json()["ledger_blocks"]

        before = ledger()
        self.close("2026-03", account)

        self.assertEqual(ledger(), before)
        self.assertIn(
            (f"{received.purchase_order_number}: Receipt", Decimal("1000")),
            self.blocks("2026-03")["Inventory"],
        )
        self.assert_blocks_tie("2026-03")

        def live_rows() -> Any:
            stocks = financial_position_stock(self.company, [self.entity], "2026-03")
            return financial_position_stock_rows(self.company, [self.entity], "2026-03", stocks)

        live = live_rows()
        self.assertTrue(
            StockValueEntry.objects.filter(owner=self.entity, owner_period="2026-03").update(
                remaining_cost=F("remaining_cost") + 7
            )
        )
        self.assertTrue(
            PurchaseOrderUpcomingEntry.objects.filter(
                purchase_order__buying_entity=self.entity, occurred_at=MARCH
            ).update(amount=F("amount") + 7)
        )

        self.assertNotEqual(live_rows(), live)
        self.assertEqual(ledger(), before)

    def test_rows_of_a_deleted_item_movement_or_order_stay_with_a_plain_label(self) -> None:
        for cause, amount in (
            (StockValueEntry.Cause.RECEIPT, "100"),
            (StockValueEntry.Cause.SALE, "-30"),
            (StockValueEntry.Cause.ADJUSTMENT, "-5"),
        ):
            StockValueEntryFactory(
                owner=self.entity,
                source_id=generate_ulid(),
                cause=cause,
                remaining_cost=Decimal(amount),
                received_cost=Decimal("0"),
                occurred_at=MARCH,
                owner_period="2026-03",
            )

        self.assert_rows(
            "2026-03",
            "Inventory",
            [("Receipt", "100"), ("Sales COGS", "-30"), ("Adjustment", "-5")],
        )
        self.assert_blocks_tie("2026-03")

    def test_two_months_with_a_cancel_and_a_freight_settlement_close_in_order(self) -> None:
        march, april, may = MARCH, APRIL, datetime(2026, 5, 10, 12, tzinfo=UTC)
        first, second, unreceived = self.order(), self.order(), self.order()
        one, two, three = (po.purchase_order_number for po in (first, second, unreceived))
        # Purchases for both months are entered first, then the dated sales.
        self.pay(first, "1500", march)
        self.receive(first, date(2026, 3, 5), 10)
        self.receive(second, date(2026, 3, 7), 10)
        self.pay(second, "1000", april)
        self.pay(unreceived, "300", april)
        march_sale = self.sell(4, march)
        self.sell(8, april)
        SalesOrderService().cancel_order(self.sell(3, april), april)
        self.settle_freight(second, "80.00", april)
        sales = f"Sales COGS {march_sale.sales_channel.pk}"

        def exact_inventory(period: str) -> Decimal:
            params = {"scope": f"entity:{self.entity.pk}", "period": period}
            report = financial_position_report(self.company, params, exact=True)
            return Decimal(
                next(row["amount"] for row in report["assets"] if row["key"] == "inventory")
            )

        def assert_months() -> None:
            # March: 1000 + 1000 received - 400 sold = 1600.
            self.assertEqual(exact_inventory("2026-03"), Decimal("1600.00"))
            # April: 1600 - 800 sold - 300 sold + 300 cancelled + 80 freight = 880.
            self.assertEqual(exact_inventory("2026-04"), Decimal("880.00"))
            # Upcoming: 1500 - 1000 = 500; April adds only the unreceived 300.
            self.assertEqual(self.figures("2026-03")[1], "500")
            self.assertEqual(self.figures("2026-04")[1], "800")
            self.assert_rows(
                "2026-03",
                "Inventory",
                [(f"{one}: Receipt", "1000"), (f"{two}: Receipt", "1000"), (sales, "-400")],
            )
            self.assert_rows(
                "2026-04", "Inventory", [(sales, "-800"), (f"{two}: Freight settlement", "80")]
            )
            self.assert_rows(
                "2026-04",
                "Upcoming Inventory",
                [
                    (f"{two}: Goods payment", "1000"),
                    (f"{three}: Goods payment", "300"),
                    (f"{two}: Freight settlement", "-80"),
                    (f"{two}: Received before payment", "-920"),
                ],
            )
            self.assert_blocks_tie("2026-03")
            self.assert_blocks_tie("2026-04")

        def activity_after_the_cutoff() -> None:
            self.sell(1, may)
            self.pay(self.order(), "50", may)

        assert_months()
        open_april = self.figures("2026-04")
        activity_after_the_cutoff()
        self.assertEqual(self.figures("2026-04"), open_april)

        account = self.opening("2026-02")
        self.close("2026-03", account)
        self.close("2026-04", account)
        assert_months()

        def months() -> list[Any]:
            return [(self.figures(m), self.blocks(m)) for m in ("2026-03", "2026-04")]

        closed = months()
        activity_after_the_cutoff()
        self.assertEqual(months(), closed)


class MirrorSaleLedgerTest(MonthEndStockTestCase):
    def test_owners_block_shows_a_mirrors_sale_and_the_sellers_is_unchanged(self) -> None:
        seller = BusinessEntityFactory(company=self.company, brand=self.entity.brand)
        received = self.order()
        self.receive(received, date(2026, 3, 5), 10)
        copy = create_mirror_of(self.variant.product, seller).variants.get()
        before = self.blocks("2026-03", f"entity:{seller.pk}")
        order = SalesOrderFactory(company=self.company, warehouse=self.warehouse)
        SalesOrderItemFactory(
            sales_order=order, product_variant=copy, business_entity=seller, quantity=4
        )

        SalesOrderService().confirm_order(order, MARCH)

        self.assertIn(("Stock transfer", Decimal("-400")), self.blocks("2026-03")["Inventory"])
        self.assert_blocks_tie("2026-03")
        self.assertEqual(self.blocks("2026-03", f"entity:{seller.pk}"), before)
        layer = ProductCogs.objects.get(product_variant=self.variant)
        rows = StockValueEntry.objects.filter(layer_id=str(layer.pk))
        self.assertEqual(sum(row.remaining_cost for row in rows), layer.remaining_cost)
        self.assertEqual(sum(row.quantity for row in rows), layer.remaining_qty)
