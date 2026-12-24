from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from rest_framework.test import APITestCase

from apps.finance.tests.factories import PeriodCloseFactory, ShopeeIncomeEntryFactory
from apps.inventory.models import StockMovement
from apps.inventory.tests.factories import ProductCogsFactory, StockMovementFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.tests.factories import (
    SalesOrderCogsDetailFactory,
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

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
        return SalesOrderFactory(
            company=self.company, sales_channel=self.channel, confirmed_date=moment, **kwargs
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
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], str(line.id))
        self.assertEqual(len(response.data["results"][0]["fifo_layers"]), 1)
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
        SalesReturnItemFactory(
            sales_return=returned,
            sales_order_item=item,
            quantity=1,
            reversed_cogs_total=Decimal("20"),
        )
        september = self.get_register("sales").data
        october = self.get_register("sales", period="2026-10").data
        self.assertEqual(september["summary"]["refunds"], "50")
        self.assertEqual(september["summary"]["returned_cogs"], "0")
        self.assertEqual(september["count"], 2)
        for row in september["results"]:
            self.assertNotIn("refund", row)
        self.assertEqual(october["summary"]["refunds"], "0")
        self.assertEqual(october["summary"]["returned_cogs"], "-20")
        self.assertEqual(october["count"], 0)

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

    def test_platform_name_as_channel_is_empty_and_unknown_channel_is_not_found(self):
        order = SalesOrderFactory(
            company=self.company,
            sales_channel=self.channel,
            confirmed_date=datetime(2026, 9, 10, 12, tzinfo=WIB),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=self.entity)

        for platform in ("SHOPEE", "TIKTOK", "MANUAL"):
            with self.subTest(platform=platform):
                response = self.get_register("sales", channel=platform)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 0)
        self.assertEqual(self.get_register("sales", channel="not-a-channel").status_code, 404)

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
            cdate=datetime(2026, 9, 10, 12, tzinfo=WIB)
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
        StockMovement.objects.filter(pk=movement.pk).update(cdate=datetime(2026, 9, 10, tzinfo=WIB))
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
        StockMovement.objects.filter(pk=movement.pk).update(cdate=datetime(2026, 9, 10, tzinfo=WIB))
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
