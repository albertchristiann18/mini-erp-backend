from datetime import datetime
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from rest_framework.test import APITestCase

from apps.catalog.tests.factories import ProductVariantFactory
from apps.finance.models import RecapCategory, RecapTransaction
from apps.finance.period_snapshots import build_period_snapshot
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
    ShopeeIncomeEntryFactory,
)
from apps.inventory.models import StockMovement
from apps.inventory.tests.factories import (
    ProductCogsFactory,
    ProductVariantWarehouseFactory,
    StockMovementFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.services.sales_service import SalesOrderService, SalesReturnService
from apps.sales.tests.factories import (
    SalesOrderCogsDetailFactory,
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
)
from core.factories import (
    CompanyFactory,
    UserFactory,
    UserProfileFactory,
    WarehouseFactory,
)

WIB = ZoneInfo("Asia/Jakarta")


class CogsRegistersTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity
        )
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)

    def get_register(self, name, **params):
        return self.client.get(
            f"/finance/cogs-{name}/",
            {"scope": f"entity:{self.entity.id}", "period": "2026-09", **params},
        )

    def order(self, moment, **kwargs):
        order = SalesOrderFactory(
            company=self.company, sales_channel=self.channel, confirmed_date=moment, **kwargs
        )
        order.refresh_from_db()
        return order

    def confirmed_fifo_sale(self, moment):
        warehouse = WarehouseFactory(company=self.company)
        variant = ProductVariantFactory(total_available_qty=2)
        ProductVariantWarehouseFactory(
            company=self.company, product_variant=variant, warehouse=warehouse, physical_qty=2
        )
        ProductCogsFactory(
            company=self.company,
            product_variant=variant,
            warehouse=warehouse,
            buying_entity=self.entity,
            cogs_amount=Decimal("20"),
            original_qty=2,
            remaining_qty=2,
        )
        order = self.order(None, warehouse=warehouse)
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            product_variant=variant,
            quantity=2,
            line_total=Decimal("200"),
        )
        SalesOrderService().confirm_order(order, moment)
        return order, item

    def receive_one(self, order, item, moment):
        returned = SalesReturnFactory(sales_order=order, status="APPROVED")
        SalesReturnItemFactory(sales_return=returned, sales_order_item=item, quantity=1)
        with patch("django.utils.timezone.now", return_value=moment):
            SalesReturnService().receive_return(returned)

    def sale_values(self):
        row = next(row for row in self.all_rows()[1] if row["event"] == "SALE")
        return {key: row[key] for key in ("quantity", "cogs", "gross", "confirmed")}

    def all_rows(self, **params):
        response = self.get_register("sales", **params)
        self.assertEqual(response.status_code, 200)
        summary = response.json()["summary"]
        rows = response.json()["results"]
        page = 1
        while response.json()["next"]:
            page += 1
            response = self.get_register("sales", page=page, **params)
            rows += response.json()["results"]
        return summary, rows

    def assert_rows_add_up(self, summary, rows):
        for field, total in (("gross", "gross"), ("cogs", "cogs"), ("refund", "refunds")):
            self.assertEqual(
                sum((Decimal(row[field] or "0") for row in rows), Decimal("0")),
                Decimal(summary[total]),
                field,
            )

    def assert_fields(self, row, **expected):
        self.assertEqual({key: row[key] for key in expected}, expected)

    def moment(self, value):
        return datetime.fromisoformat(value)

    def cancel(self, order, item, moment, total_cost):
        order.cancelled_date = moment
        order.cancellation_cogs = [{"item_id": str(item.id), "total_cost": total_cost}]
        order.save(update_fields=["cancelled_date", "cancellation_cogs"])

    def wallet_line(self, company, entity, channel, moment, amount):
        return RecapTransactionFactory(
            company=company,
            cash_account=CashAccountFactory(company=company, business_entity=entity),
            occurred_at=moment,
            category=RecapCategory.SALES,
            subcategory=None,
            direction=RecapTransaction.Direction.IN,
            amount=amount,
            is_system=True,
            go_live_sales_channel=channel,
        )

    def release(self, order, moment, gross, cogs):
        return ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            business_entity=self.entity,
            sales_order=order,
            applied=True,
            occurred_at=moment,
            historical_cogs=cogs,
            payload={
                "gross": gross,
                "marketplace_fee": "0",
                "seller_discounts": "0",
                "tax": "0",
                "return_cost": "0",
            },
        )

    def test_every_event_is_a_row_and_rows_add_up_before_and_after_close(self):
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-08", is_opening=True
        )

        def sale(day, quantity, gross, cogs):
            order = self.order(datetime(2026, 9, day, 12, tzinfo=WIB))
            item = SalesOrderItemFactory(
                sales_order=order,
                business_entity=self.entity,
                quantity=quantity,
                line_total=Decimal(gross),
                actual_cogs_total=Decimal(cogs),
            )
            return order, item

        for day in range(2, 22):
            sale(day, 1, "10", "4")
        cancelled, cancelled_item = sale(5, 2, "100", "0")
        self.cancel(cancelled, cancelled_item, datetime(2026, 9, 22, 12, tzinfo=WIB), "30")
        cancelled.marketplace_order_number = "TYPED-CANCELLED"
        cancelled.save(update_fields=["marketplace_order_number"])
        returned_order, returned_item = sale(6, 2, "200", "40")
        received = SalesReturnFactory(
            sales_order=returned_order,
            status="RECEIVED",
            return_date=datetime(2026, 9, 23, 12, tzinfo=WIB),
        )
        return_line = SalesReturnItemFactory(
            sales_return=received,
            sales_order_item=returned_item,
            quantity=1,
            reversed_cogs_total=Decimal("20"),
        )
        refunded_order, _ = sale(7, 1, "300", "100")
        refunded = SalesReturnFactory(
            sales_order=refunded_order,
            status="APPROVED",
            refund_amount=Decimal("70"),
            refund_date=datetime(2026, 9, 24, 12, tzinfo=WIB),
        )
        old = self.order(datetime(2026, 8, 10, 12, tzinfo=WIB))
        SalesOrderItemFactory(
            sales_order=old, business_entity=self.entity, line_total=Decimal("500")
        )
        entry = self.release(old, datetime(2026, 9, 25, 11, tzinfo=WIB), "500", Decimal("25"))
        wallet = self.wallet_line(
            self.company,
            self.entity,
            self.channel,
            datetime(2026, 9, 25, 12, tzinfo=WIB),
            Decimal("77"),
        )

        def check(status):
            summary, rows = self.all_rows()
            self.assertEqual(
                (summary["gross"], summary["cogs"], summary["refunds"]), ("1277", "245", "70")
            )
            self.assertEqual(len(rows), 28)
            self.assert_rows_add_up(summary, rows)
            moments = [self.moment(row["occurred_at"]) for row in rows]
            self.assertEqual(moments, sorted(moments, reverse=True))
            self.assertEqual({row["status"] for row in rows}, {status})
            self.assertEqual([row["event"] for row in rows].count("SALE"), 23)
            by_event = {row["event"]: row for row in rows[:5]}
            self.assert_fields(
                by_event["CANCELLATION"],
                id=f"{cancelled_item.id}-cancellation",
                order_id=str(cancelled.id),
                order_number=cancelled.order_number,
                marketplace_order_number="TYPED-CANCELLED",
                channel=str(self.channel.id),
                sku=cancelled_item.product_variant.sku_variant_code,
                quantity=-2,
                cogs_per_unit="15",
                cogs="-30",
                gross="-100",
                refund=None,
                fifo_layers=[],
                fifo_layers_complete=True,
                entity=str(self.entity.id),
            )
            self.assert_fields(
                by_event["RETURN"],
                id=str(return_line.id),
                order_number=returned_order.order_number,
                sku=returned_item.product_variant.sku_variant_code,
                quantity=-1,
                cogs_per_unit="20",
                cogs="-20",
                gross="0",
                refund=None,
            )
            self.assert_fields(
                by_event["REFUND"],
                id=str(refunded.id),
                order_number=refunded_order.order_number,
                sku=None,
                quantity=0,
                cogs_per_unit="0",
                cogs="0",
                gross="0",
                refund="70",
            )
            cancelled_sale = next(row for row in rows if row["id"] == str(cancelled_item.id))
            self.assert_fields(
                cancelled_sale, event="SALE", marketplace_order_number="TYPED-CANCELLED"
            )
            release, wallet_row = rows[1], rows[0]
            self.assert_fields(
                release,
                id=str(entry.id),
                event="PRE_GO_LIVE_RELEASE",
                order_id=str(old.id),
                order_number=old.order_number,
                sku=None,
                quantity=0,
                cogs_per_unit="0",
                cogs="25",
                gross="500",
                refund=None,
            )
            self.assertEqual(self.moment(release["confirmed"]), old.confirmed_date)
            self.assert_fields(
                wallet_row,
                id=str(wallet.id),
                event="PRE_GO_LIVE_RELEASE",
                confirmed=None,
                order_id=None,
                order_number=None,
                marketplace_order_number=None,
                channel=str(self.channel.id),
                sku=None,
                quantity=0,
                cogs="0",
                gross="77",
                refund=None,
            )

            def ids(**params):
                return {row["id"] for row in self.all_rows(**params)[1]}

            self.assertEqual(
                ids(sku=returned_item.product_variant.sku_variant_code),
                {str(returned_item.id), str(return_line.id)},
            )
            self.assertEqual(
                ids(date_from="2026-09-23", date_to="2026-09-23"), {str(return_line.id)}
            )
            self.assertEqual(ids(date_from="2026-09-25"), {str(entry.id), str(wallet.id)})
            self.assertEqual(ids(channel=str(self.channel.id)), {row["id"] for row in rows})
            return [row["id"] for row in rows]

        live_ids = check("OPEN")
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot=build_period_snapshot(self.company, self.entity, "2026-09"),
        )
        self.assertEqual(check("CLOSED"), live_ids)

    def test_later_month_event_leaves_the_sale_row_unchanged(self):
        confirmed = datetime(2026, 9, 10, 12, tzinfo=WIB)
        order = self.order(confirmed)
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            quantity=2,
            line_total=Decimal("100"),
            actual_cogs_total=Decimal("40"),
        )
        layer = ProductCogsFactory(company=self.company)
        SalesOrderCogsDetailFactory(
            sales_order_item=item,
            product_cogs=layer,
            quantity_consumed=2,
            cogs_per_unit=Decimal("20"),
            total_cogs=Decimal("40"),
        )
        before = self.get_register("sales").json()["results"]
        order.cancelled_date = datetime(2026, 10, 10, 12, tzinfo=WIB)
        order.cancellation_cogs = [
            {"item_id": str(item.id), "layer_id": str(layer.id), "quantity": 2, "total_cost": "40"}
        ]
        order.save(update_fields=["cancelled_date", "cancellation_cogs"])
        item.actual_cogs_total = Decimal("0")
        item.save(update_fields=["actual_cogs_total"])

        self.assertEqual(self.get_register("sales").json()["results"], before)
        summary, rows = self.all_rows(period="2026-10")
        self.assert_rows_add_up(summary, rows)
        self.assertEqual([row["event"] for row in rows], ["CANCELLATION"])
        self.assertEqual(self.moment(rows[0]["confirmed"]), confirmed)
        self.assertEqual(self.moment(rows[0]["occurred_at"]), order.cancelled_date)

    def test_cancel_after_a_received_return_counts_the_returned_cost_once(self):
        order, item = self.confirmed_fifo_sale(datetime(2026, 9, 10, 12, tzinfo=WIB))
        before = self.sale_values()
        self.receive_one(order, item, datetime(2026, 9, 15, 12, tzinfo=WIB))
        self.assertEqual(self.sale_values(), before)

        SalesOrderService().cancel_order(order, datetime(2026, 9, 20, 12, tzinfo=WIB))

        self.assertEqual(self.sale_values(), before)
        summary, rows = self.all_rows()
        self.assert_rows_add_up(summary, rows)
        self.assertEqual(
            {row["event"]: row["cogs"] for row in rows},
            {"SALE": "40", "RETURN": "-20", "CANCELLATION": "-20"},
        )
        self.assertEqual(summary["cogs"], "0")

    def test_later_return_and_refund_leave_the_sale_row_unchanged(self):
        order, item = self.confirmed_fifo_sale(datetime(2026, 9, 10, 12, tzinfo=WIB))
        before = self.sale_values()

        self.receive_one(order, item, datetime(2026, 10, 5, 12, tzinfo=WIB))
        self.assertEqual(self.sale_values(), before)

        SalesReturnFactory(
            sales_order=order,
            status="APPROVED",
            refund_amount=Decimal("50"),
            refund_date=datetime(2026, 10, 6, 12, tzinfo=WIB),
        )
        self.assertEqual(self.sale_values(), before)
        summary, rows = self.all_rows(period="2026-10")
        self.assert_rows_add_up(summary, rows)
        self.assertEqual([row["event"] for row in rows], ["REFUND", "RETURN"])

    def test_cancel_of_order_confirmed_before_opening_has_no_row(self):
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-08", is_opening=True
        )
        order = self.order(datetime(2026, 8, 10, 12, tzinfo=WIB))
        item = SalesOrderItemFactory(sales_order=order, business_entity=self.entity)
        self.cancel(order, item, datetime(2026, 9, 10, 12, tzinfo=WIB), "30")

        summary, rows = self.all_rows()

        self.assertEqual(rows, [])
        self.assertEqual((summary["gross"], summary["cogs"]), ("0", "0"))

    def test_event_rows_follow_channel_sku_date_and_entity_filters(self):
        other_entity = BusinessEntityFactory(company=self.company)
        other_channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, display_name="Other channel"
        )

        def cancelled(entity, sku):
            order = self.order(datetime(2026, 8, 10, 12, tzinfo=WIB))
            item = SalesOrderItemFactory(
                sales_order=order,
                business_entity=entity,
                product_variant=ProductVariantFactory(sku_variant_code=sku),
            )
            self.cancel(order, item, datetime(2026, 9, 15, 12, tzinfo=WIB), "30")
            return f"{item.id}-cancellation"

        mine = cancelled(self.entity, "EVT-SKU-A")
        theirs = cancelled(other_entity, "EVT-SKU-B")
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=other_channel,
            confirmed_date=datetime(2026, 8, 10, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=self.entity)
        refund = str(
            SalesReturnFactory(
                sales_order=order,
                status="APPROVED",
                refund_amount=Decimal("50"),
                # Still 19 September in UTC.
                refund_date=datetime(2026, 9, 20, 0, 30, tzinfo=WIB),
            ).id
        )

        def ids(**params):
            return {row["id"] for row in self.all_rows(**params)[1]}

        self.assertEqual(ids(), {mine, refund})
        self.assertEqual(ids(channel=str(self.channel.id)), {mine})
        self.assertEqual(ids(channel=str(other_channel.id)), {refund})
        self.assertEqual(ids(channel="SHOPEE"), {mine, refund})
        self.assertEqual(ids(sku="evt-sku"), {mine})
        self.assertEqual(ids(date_from="2026-09-20", date_to="2026-09-20"), {refund})
        self.assertEqual(ids(date_to="2026-09-19"), {mine})
        self.assertEqual(ids(date_from="2026-09-19", date_to="2026-09-19"), set())
        self.assertEqual(ids(scope="company"), {mine, theirs, refund})
        self.assertEqual(ids(scope="company", entity=str(other_entity.id)), {theirs})
        self.assertEqual(self.all_rows(sku="none")[0], self.all_rows()[0])

    def test_another_companys_events_never_appear(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        channel = MarketplaceConnectionFactory(company=company, business_entity=entity)
        order = SalesOrderFactory(
            company=company,
            sales_channel=channel,
            confirmed_date=datetime(2026, 8, 10, 12, tzinfo=WIB),
        )
        item = SalesOrderItemFactory(sales_order=order, business_entity=entity)
        self.cancel(order, item, datetime(2026, 9, 10, 12, tzinfo=WIB), "30")
        returned = SalesReturnFactory(
            sales_order=order,
            status="RECEIVED",
            refund_amount=Decimal("50"),
            refund_date=datetime(2026, 9, 11, 12, tzinfo=WIB),
            return_date=datetime(2026, 9, 12, 12, tzinfo=WIB),
        )
        SalesReturnItemFactory(sales_return=returned, sales_order_item=item)
        self.wallet_line(
            company, entity, channel, datetime(2026, 9, 13, 12, tzinfo=WIB), Decimal("77")
        )

        for scope in (f"entity:{self.entity.id}", "company"):
            summary, rows = self.all_rows(scope=scope)
            self.assertEqual(rows, [])
            self.assertEqual(
                (summary["gross"], summary["cogs"], summary["refunds"]), ("0", "0", "0")
            )

    def test_historical_opening_keeps_undated_rows_and_filters_them_by_date(self):
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=True,
            snapshot={
                "retroloaded": True,
                "cogs_sales": {
                    "summaries": {
                        str(self.channel.pk): {
                            "confirmed_gross": None,
                            "confirmed_cogs": "20",
                        }
                    },
                    "rows": [
                        {
                            "id": "historical-sale",
                            "confirmed": None,
                            "sku": "SKU-A",
                            "channel": str(self.channel.pk),
                            "gross": None,
                            "quantity": None,
                            "cogs": "20",
                            "entity": str(self.entity.pk),
                            "source_month": "2026-09",
                        }
                    ],
                },
                "cogs_endorse": {
                    "rows": [
                        {
                            "id": "historical-endorse",
                            "date": None,
                            "sku": "SKU-B",
                            "quantity": None,
                            "cogs": "5",
                            "entity": str(self.entity.pk),
                            "source_month": "2026-09",
                        }
                    ]
                },
            },
        )
        sales = self.get_register("sales")
        self.assertEqual(sales.status_code, 200)
        self.assertEqual(sales.data["summary"]["cogs"], "20")
        self.assertIsNone(sales.data["results"][0]["confirmed"])
        self.assertEqual(sales.data["results"][0]["event"], "SALE")
        self.assertIsNone(sales.data["results"][0]["occurred_at"])
        self.assertIsNone(sales.data["results"][0]["refund"])
        self.assertIsNone(sales.data["results"][0]["marketplace_order_number"])
        self.assertEqual(sales.data["results"][0]["source_month"], "2026-09")
        self.assertEqual(self.get_register("sales", date_from="2026-09-01").data["count"], 0)
        endorse = self.get_register("endorse")
        self.assertEqual(endorse.status_code, 200)
        self.assertIsNone(endorse.data["results"][0]["date"])
        self.assertEqual(self.get_register("endorse", date_to="2026-09-30").data["count"], 0)

    def test_confirmation_fifo_cancellation_and_channel_card_tie(self):
        order = self.order(datetime(2026, 8, 10, 12, tzinfo=WIB))
        old = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            line_total=Decimal("90"),
            actual_cogs_total=Decimal("0"),
        )
        order.cancelled_date = datetime(2026, 9, 10, 12, tzinfo=WIB)
        order.cancellation_cogs = [{"item_id": str(old.id), "total_cost": "30"}]
        order.save(update_fields=["cancelled_date", "cancellation_cogs"])
        current = self.order(datetime(2026, 9, 11, 12, tzinfo=WIB))
        line = SalesOrderItemFactory(
            sales_order=current,
            business_entity=self.entity,
            quantity=2,
            line_total=Decimal("100"),
            actual_cogs_total=Decimal("40"),
        )
        SalesOrderCogsDetailFactory(
            sales_order_item=line,
            quantity_consumed=2,
            cogs_per_unit=Decimal("20"),
            total_cogs=Decimal("40"),
        )
        response = self.get_register("sales")
        self.assertEqual(response.status_code, 200)
        summary = response.data["summary"]
        self.assertEqual(summary["confirmed_gross"], "100")
        self.assertEqual(summary["confirmed_cogs"], "40")
        self.assertEqual(summary["cancellation_gross"], "-90")
        self.assertEqual(summary["cancellation_cogs"], "-30")
        self.assertEqual(summary["gross"], "10")
        self.assertEqual(summary["cogs"], "10")
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(response.data["results"][0]["id"], str(line.id))
        self.assertEqual(len(response.data["results"][0]["fifo_layers"]), 1)
        self.assert_fields(
            response.data["results"][1],
            id=f"{old.id}-cancellation",
            event="CANCELLATION",
            quantity=-1,
            cogs_per_unit="30",
            cogs="-30",
            gross="-90",
        )
        report = self.client.get(
            "/finance/reports/sales-expenses/",
            {
                "scope": f"entity:{self.entity.id}",
                "period": "2026-09",
            },
        )
        self.assertEqual(summary["gross"], report.data["channels"][0]["gross"])

    def test_cancelled_order_retains_original_fifo_from_snapshot(self):
        order = self.order(datetime(2026, 9, 10, 12, tzinfo=WIB))
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            quantity=2,
            actual_cogs_total=Decimal("0"),
            line_total=Decimal("100"),
        )
        layer = ProductCogsFactory(company=self.company)
        order.cancelled_date = datetime(2026, 12, 10, 12, tzinfo=WIB)
        order.cancellation_cogs = [
            {
                "item_id": str(item.id),
                "layer_id": str(layer.id),
                "quantity": 2,
                "total_cost": "40.00",
            }
        ]
        order.save(update_fields=["cancelled_date", "cancellation_cogs"])
        response = self.get_register("sales")
        self.assertEqual(response.status_code, 200)
        row = response.data["results"][0]
        self.assertEqual(row["id"], str(item.id))
        self.assertEqual(Decimal(row["cogs"]), Decimal("40"))
        self.assertTrue(row["fifo_layers_complete"])
        self.assertEqual(len(row["fifo_layers"]), 1)
        fifo = row["fifo_layers"][0]
        self.assertEqual(fifo["id"], str(layer.id))
        self.assertEqual(fifo["quantity"], 2)
        self.assertEqual(Decimal(fifo["cogs_per_unit"]), Decimal("20"))
        self.assertEqual(Decimal(fifo["cogs"]), Decimal("40"))

    def test_refund_and_exact_received_item_are_recorded_in_their_own_periods(self):
        order = self.order(datetime(2026, 9, 1, 12, tzinfo=WIB))
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            quantity=2,
            actual_cogs_total=Decimal("20"),
            line_total=Decimal("100"),
        )
        SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            actual_cogs_total=Decimal("70"),
            line_total=Decimal("200"),
        )
        returned = SalesReturnFactory(
            sales_order=order,
            status="RECEIVED",
            refund_amount=Decimal("50"),
            refund_date=datetime(2026, 9, 10, 12, tzinfo=WIB),
            return_date=datetime(2026, 10, 10, 12, tzinfo=WIB),
        )
        line = SalesReturnItemFactory(
            sales_return=returned,
            sales_order_item=item,
            quantity=1,
            reversed_cogs_total=Decimal("20"),
        )
        september = self.get_register("sales").data
        october = self.get_register("sales", period="2026-10").data
        self.assertEqual(september["summary"]["refunds"], "50")
        self.assertEqual(september["summary"]["returned_cogs"], "0")
        self.assertEqual(september["count"], 3)
        self.assertEqual([row["refund"] for row in september["results"]], ["50", None, None])
        self.assert_fields(
            september["results"][0],
            id=str(returned.id),
            event="REFUND",
            sku=None,
            quantity=0,
            cogs="0",
            gross="0",
        )
        self.assertEqual(october["summary"]["refunds"], "0")
        self.assertEqual(october["summary"]["returned_cogs"], "-20")
        self.assertEqual(october["count"], 1)
        self.assert_fields(
            october["results"][0],
            id=str(line.id),
            event="RETURN",
            confirmed=order.confirmed_date,
            quantity=-1,
            cogs_per_unit="20",
            cogs="-20",
            gross="0",
            refund=None,
        )

    def test_filters_and_pagination_do_not_change_channel_summary(self):
        for day in range(1, 23):
            order = self.order(datetime(2026, 9, day, 12, tzinfo=WIB))
            SalesOrderItemFactory(
                sales_order=order,
                business_entity=self.entity,
                line_total=Decimal("10"),
                actual_cogs_total=Decimal("4"),
            )
        other_channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, display_name="Other channel"
        )
        other = SalesOrderFactory(
            company=self.company,
            sales_channel=other_channel,
            confirmed_date=datetime(2026, 9, 12, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(
            sales_order=other, business_entity=self.entity, line_total=Decimal("80")
        )
        first = self.get_register("sales", channel=str(self.channel.id))
        second = self.get_register("sales", channel=str(self.channel.id), page=2)
        filtered = self.get_register(
            "sales", channel=str(self.channel.id), date_from="2026-09-10", date_to="2026-09-10"
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.data["count"], 22)
        self.assertEqual(len(second.data["results"]), 2)
        self.assertEqual(filtered.data["count"], 1)
        self.assertEqual(first.data["summary"], second.data["summary"])
        self.assertEqual(first.data["summary"], filtered.data["summary"])
        self.assertEqual(first.data["summary"]["gross"], "220")

    def test_foreign_scope_is_not_found_for_either_register(self):
        foreign = BusinessEntityFactory()
        for register in ("sales", "endorse"):
            self.assertEqual(
                self.get_register(register, scope=f"entity:{foreign.id}").status_code, 404
            )

    def test_incomplete_fifo_layers_are_flagged(self):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            confirmed_date=datetime(2026, 9, 10, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(
            sales_order=order,
            business_entity=self.entity,
            quantity=2,
            line_total=Decimal("100"),
            actual_cogs_total=Decimal("40"),
        )
        response = self.get_register("sales", channel=str(self.channel.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["summary"]["gross"], "100")
        self.assertEqual(response.data["results"][0]["channel"], str(self.channel.id))
        self.assertFalse(response.data["results"][0]["fifo_layers_complete"])

    def test_platform_as_channel_lists_its_sales_and_unknown_channel_is_not_found(self):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            confirmed_date=datetime(2026, 9, 10, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=self.entity)

        for platform, count in (("SHOPEE", 1), ("TIKTOK", 0), ("MANUAL", 0)):
            with self.subTest(platform=platform):
                response = self.get_register("sales", channel=platform)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], count)
        self.assertEqual(self.get_register("sales", channel="not-a-channel").status_code, 404)

    def test_platform_filter_combines_all_its_channels_in_an_open_month(self):
        def sale(company, entity, channel, confirmed, gross, cogs):
            order = SalesOrderFactory(
                company=company, sales_channel=channel, confirmed_date=confirmed
            )
            item = SalesOrderItemFactory(
                sales_order=order,
                business_entity=entity,
                line_total=Decimal(gross),
                actual_cogs_total=Decimal(cogs),
            )
            return order, item

        expected = {}
        for platform, sold, cancelled, totals in (
            ("SHOPEE", ("1000", "400"), ("100", "30"), ("900", "370")),
            ("TIKTOK", ("2000", "500"), ("200", "60"), ("1800", "440")),
            ("MANUAL", ("4000", "700"), ("300", "90"), ("3700", "610")),
        ):
            active, switched_off = (
                MarketplaceConnectionFactory(
                    company=self.company,
                    business_entity=self.entity,
                    platform=platform,
                    display_name=f"{platform} {is_active}",
                    is_active=is_active,
                )
                for is_active in (True, False)
            )
            september = datetime(2026, 9, 10, 12, tzinfo=WIB)
            _, item = sale(self.company, self.entity, active, september, *sold)
            august = datetime(2026, 8, 10, 12, tzinfo=WIB)
            order, old_item = sale(
                self.company, self.entity, switched_off, august, cancelled[0], "0"
            )
            self.cancel(order, old_item, september, cancelled[1])
            expected[platform] = ({str(item.id), f"{old_item.id}-cancellation"}, totals)
        foreign = MarketplaceConnectionFactory()
        sale(
            foreign.company,
            foreign.business_entity,
            foreign,
            datetime(2026, 9, 10, 12, tzinfo=WIB),
            "8000",
            "800",
        )

        for platform, (row_ids, totals) in expected.items():
            with self.subTest(platform=platform):
                summary, rows = self.all_rows(channel=platform)
                self.assertEqual({row["id"] for row in rows}, row_ids)
                self.assertEqual((summary["gross"], summary["cogs"]), totals)

    def test_platform_filter_combines_all_its_channels_in_a_closed_month(self):
        first, second = (
            MarketplaceConnectionFactory(
                company=self.company,
                business_entity=self.entity,
                platform="TIKTOK",
                display_name=name,
            )
            for name in ("First", "Second")
        )
        sales = (
            ("first", first, "100", "40"),
            ("second", second, "200", "50"),
            ("shopee", self.channel, "400", "70"),
        )
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={
                "cogs_sales": {
                    "summaries": {
                        str(channel.pk): {"confirmed_gross": gross, "confirmed_cogs": cogs}
                        for _, channel, gross, cogs in sales
                    },
                    "rows": [
                        {
                            "id": row_id,
                            "channel": str(channel.pk),
                            "confirmed": "2026-09-10T12:00:00+07:00",
                            "sku": "SKU-A",
                        }
                        for row_id, channel, _, _ in sales
                    ],
                }
            },
        )

        summary, rows = self.all_rows(channel="TIKTOK")

        self.assertEqual({row["id"] for row in rows}, {"first", "second"})
        self.assertEqual((summary["gross"], summary["cogs"]), ("300", "90"))

    def test_closed_period_rows_keyed_by_platform_name_are_still_filtered_by_it(self):
        frozen = {
            "id": "frozen-line",
            "channel": "MANUAL",
            "confirmed": "2026-09-10T12:00:00+07:00",
            "sku": "OLD-SKU",
        }
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={
                "cogs_sales": {
                    "summaries": {"MANUAL": {"confirmed_gross": "100", "confirmed_cogs": "40"}},
                    "rows": [frozen],
                }
            },
        )

        response = self.get_register("sales", channel="MANUAL")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["summary"]["gross"], "100")
        self.assertEqual([row["id"] for row in response.data["results"]], ["frozen-line"])
        row = response.data["results"][0]
        self.assertEqual(
            (row["event"], row["occurred_at"], row["refund"]),
            ("SALE", "2026-09-10T12:00:00+07:00", None),
        )
        dated = self.get_register("sales", date_from="2026-09-10", date_to="2026-09-10")
        self.assertEqual(dated.data["count"], 1)
        self.assertEqual(self.get_register("sales", channel="SHOPEE").data["count"], 0)

    def test_company_scope_entity_filter_separates_shared_channel(self):
        other = BusinessEntityFactory(company=self.company)
        for entity, gross in ((self.entity, "100"), (other, "200")):
            order = SalesOrderFactory(
                company=self.company,
                sales_channel=self.channel,
                confirmed_date=datetime(2026, 9, 10, 12, tzinfo=WIB),
            )
            SalesOrderItemFactory(
                sales_order=order, business_entity=entity, line_total=Decimal(gross)
            )
        channel = str(self.channel.id)
        combined = self.get_register("sales", scope="company", channel=channel)
        filtered = self.get_register(
            "sales", scope="company", channel=channel, entity=str(other.id)
        )
        self.assertEqual(combined.data["summary"]["gross"], "300")
        self.assertEqual(combined.data["count"], 2)
        self.assertEqual(filtered.data["summary"]["gross"], "200")
        self.assertEqual(filtered.data["count"], 1)
        foreign = BusinessEntityFactory()
        self.assertEqual(
            self.get_register("sales", scope="company", entity=str(foreign.id)).status_code, 404
        )
        self.assertEqual(self.get_register("sales", entity=str(other.id)).status_code, 404)

    def test_endorse_is_scoped_to_owner_with_fifo_cost_and_lock(self):
        other = BusinessEntityFactory(company=self.company)
        movement = StockMovementFactory(
            company=self.company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            note="sample",
            valuation_by_entity=[
                {"entity_id": str(self.entity.id), "quantity": -2, "amount": "-30.00"},
                {"entity_id": str(other.id), "quantity": -1, "amount": "-40.00"},
            ],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB)
        )
        response = self.get_register("endorse")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        row = response.data["results"][0]
        self.assertEqual(row["quantity"], 2)
        self.assertEqual(Decimal(row["cogs"]), Decimal("30"))
        self.assertEqual(row["notes"], "sample")
        self.assertEqual(row["status"], "OPEN")
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-09", is_opening=False
        )
        self.assertEqual(self.get_register("endorse").data["results"][0]["status"], "CLOSED")

    def test_endorsement_is_listed_in_its_event_month_not_its_entry_month(self):
        movement = StockMovementFactory(
            company=self.company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
            valuation_by_entity=[
                {"entity_id": str(self.entity.id), "quantity": -1, "amount": "-10"}
            ],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            cdate=datetime(2026, 8, 10, 12, tzinfo=WIB)
        )
        response = self.get_register("endorse", date_from="2026-09-01", date_to="2026-09-30")
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["date"], datetime(2026, 9, 10, 12, tzinfo=WIB))
        self.assertEqual(self.get_register("endorse", period="2026-08").data["count"], 0)

    def test_endorse_entity_filter_checks_scope(self):
        other = BusinessEntityFactory(company=self.company)
        foreign = BusinessEntityFactory()
        movement = StockMovementFactory(
            company=self.company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            valuation_by_entity=[
                {"entity_id": str(self.entity.id), "quantity": -1, "amount": "-10"},
                {"entity_id": str(other.id), "quantity": -1, "amount": "-20"},
            ],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            occurred_at=datetime(2026, 9, 10, tzinfo=WIB)
        )
        response = self.get_register("endorse", scope="company", entity=str(other.id))
        self.assertEqual([row["entity"] for row in response.data["results"]], [str(other.id)])
        self.assertEqual(response.data["scope"], "company")
        self.assertEqual(self.get_register("endorse", entity=str(other.id)).status_code, 404)
        self.assertEqual(
            self.get_register("endorse", scope="company", entity=str(foreign.id)).status_code, 404
        )

    def test_company_endorse_combines_frozen_and_live_rows(self):
        other = BusinessEntityFactory(company=self.company)
        movement = StockMovementFactory(
            company=self.company,
            reason=StockMovement.AdjustmentReason.ENDORSE,
            valuation_by_entity=[
                {"entity_id": str(self.entity.id), "quantity": -1, "amount": "-10"},
                {"entity_id": str(other.id), "quantity": -1, "amount": "-20"},
            ],
        )
        StockMovement.objects.filter(pk=movement.pk).update(
            occurred_at=datetime(2026, 9, 10, tzinfo=WIB)
        )
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period="2026-09",
            is_opening=False,
            snapshot={
                "cogs_endorse": {
                    "rows": [
                        {
                            "id": "frozen",
                            "date": "2026-09-11T12:00:00+07:00",
                            "sku": "old",
                            "item": "old",
                            "quantity": 1,
                            "cogs": "30",
                            "notes": "",
                            "entity": str(self.entity.id),
                            "status": "CLOSED",
                        }
                    ]
                }
            },
        )
        response = self.get_register("endorse", scope="company")
        self.assertEqual(
            [row["id"] for row in response.data["results"]], ["frozen", f"{movement.id}:{other.id}"]
        )

    def test_pre_go_live_release_in_summary(self):
        PeriodCloseFactory(
            company=self.company, business_entity=self.entity, period="2026-08", is_opening=True
        )
        order = self.order(datetime(2026, 8, 10, 12, tzinfo=WIB))
        SalesOrderItemFactory(
            sales_order=order, business_entity=self.entity, line_total=Decimal("100")
        )
        ShopeeIncomeEntryFactory(
            company=self.company,
            channel=self.channel,
            business_entity=self.entity,
            sales_order=order,
            applied=True,
            occurred_at=datetime(2026, 9, 10, 12, tzinfo=WIB),
            historical_cogs=Decimal("25"),
            payload={
                "gross": "100",
                "marketplace_fee": "0",
                "seller_discounts": "0",
                "tax": "0",
                "return_cost": "0",
            },
        )
        summary = self.get_register("sales").data["summary"]
        self.assertEqual(summary["pre_go_live_release_gross"], "100")
        self.assertEqual(summary["pre_go_live_release_cogs"], "25")
        self.assertEqual(summary["gross"], "100")
        self.assertEqual(summary["cogs"], "25")
