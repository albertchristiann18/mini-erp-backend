from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from rest_framework.test import APITestCase

from apps.finance.period_snapshots import build_period_snapshot
from apps.finance.tests.factories import (
    CashAccountFactory,
    PeriodCloseFactory,
    RecapTransactionFactory,
)
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class PeriodSnapshotReadsTest(APITestCase):
    def test_dual_purpose_opening_preserves_frozen_position_and_recap(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        user = UserFactory()
        UserProfileFactory(user=user, company=company, role="finance")
        self.client.force_authenticate(user=user)
        account = CashAccountFactory(company=company, business_entity=entity)
        RecapTransactionFactory(
            company=company,
            cash_account=account,
            occurred_at=datetime(2020, 9, 10, 12, tzinfo=ZoneInfo("Asia/Jakarta")),
        )
        snapshot = build_period_snapshot(company, entity, "2020-09")
        snapshot["retroloaded"] = True
        close = PeriodCloseFactory(
            company=company,
            business_entity=entity,
            period="2020-09",
            is_opening=False,
            snapshot=snapshot,
        )
        params = {"scope": f"entity:{entity.id}", "period": "2020-09"}
        baselines = {}
        for scope in (params["scope"], "company"):
            scoped = {**params, "scope": scope}
            position = self.client.get("/finance/reports/financial-position/", scoped)
            recap = self.client.get("/finance/recap/", scoped)
            self.assertEqual(position.status_code, 200)
            self.assertEqual(recap.status_code, 200)
            self.assertEqual(len(recap.data["results"]), 1)
            baselines[scope] = (position.data["assets"], recap.data["results"])
        close.is_opening = True
        close.save(update_fields=["is_opening"])
        for scope in (params["scope"], "company"):
            scoped = {**params, "scope": scope}
            actual_position = self.client.get("/finance/reports/financial-position/", scoped)
            actual_recap = self.client.get("/finance/recap/", scoped)
            self.assertEqual(actual_position.status_code, 200)
            self.assertEqual(actual_recap.status_code, 200)
            self.assertEqual(actual_position.data["assets"], baselines[scope][0])
            self.assertEqual(actual_recap.data["results"], baselines[scope][1])

    def test_reports_and_filtered_cogs_keep_closed_values(self):
        company = CompanyFactory()
        entity = BusinessEntityFactory(company=company)
        channel = MarketplaceConnectionFactory(company=company, business_entity=entity)
        user = UserFactory()
        UserProfileFactory(user=user, company=company, role="finance")
        self.client.force_authenticate(user=user)
        order = SalesOrderFactory(
            company=company,
            sales_channel=channel,
            confirmed_date=datetime(2020, 9, 10, 12, tzinfo=ZoneInfo("Asia/Jakarta")),
        )
        item = SalesOrderItemFactory(
            sales_order=order,
            business_entity=entity,
            line_total=Decimal("100"),
            actual_cogs_total=Decimal("40"),
        )
        params = {"scope": f"entity:{entity.id}", "period": "2020-09"}
        cogs_params = {
            **params,
            "channel": str(channel.id),
            "sku": item.product_variant.sku_variant_code,
            "date_from": "2020-09-10",
            "date_to": "2020-09-10",
        }
        live = self.client.get("/finance/cogs-sales/", cogs_params)
        self.assertEqual(live.status_code, 200)
        self.assertEqual(live.data["count"], 1)
        self.assertEqual(live.data["results"][0]["id"], str(item.id))

        snapshot = build_period_snapshot(company, entity, "2020-09")
        self.assertEqual(Decimal(snapshot["retained_earnings"]), Decimal("60"))
        PeriodCloseFactory(
            company=company,
            business_entity=entity,
            period="2020-09",
            is_opening=False,
            snapshot=snapshot,
        )
        income = self.client.get("/finance/reports/income-statement/", params)
        cogs = self.client.get("/finance/cogs-sales/", cogs_params)
        position = self.client.get("/finance/reports/financial-position/", params)
        self.assertEqual(income.status_code, 200)
        self.assertEqual(cogs.status_code, 200)
        self.assertEqual(position.status_code, 200)
        following = self.client.get(
            "/finance/reports/financial-position/", {**params, "period": "2020-10"}
        )
        self.assertEqual(following.status_code, 200)
        self.assertEqual(following.data["re_statement"]["opening"], "60")
        self.assertEqual(cogs.data["count"], 1)
        self.assertEqual(cogs.data["results"][0]["id"], str(item.id))
        self.assertEqual(
            next(row for row in position.data["assets"] if row["key"] == "inventory")["amount"], "0"
        )

        item.line_total = Decimal("999")
        item.actual_cogs_total = Decimal("888")
        item.save(update_fields=["line_total", "actual_cogs_total"])
        self.assertEqual(
            self.client.get("/finance/reports/income-statement/", params).data, income.data
        )
        self.assertEqual(self.client.get("/finance/cogs-sales/", cogs_params).data, cogs.data)
