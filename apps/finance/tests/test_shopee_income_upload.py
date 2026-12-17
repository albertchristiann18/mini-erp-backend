from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.finance.models import AccountsReceivable, RecapTransaction, ShopeeIncomeEntry
from apps.finance.services.shopee_income_upload_service import (
    _apply_income_rows,
    retry_unknown_income_holds,
)
from apps.finance.tests.factories import (
    AccountsReceivableFactory,
    CashAccountFactory,
    HistoricalCostFactory,
    HistoricalCoverageFactory,
    HistoricalOrderFactory,
    PeriodCloseFactory,
    ShopeeIncomeEntryFactory,
)
from apps.inventory.models import StockMovement
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import UserProfileFactory
from core.parsers.shopee_income_export import IncomeRow

URL = "/finance/uploads/shopee/penghasilan/"


class ShopeeIncomeUploadAPITest(APITestCase):
    def setUp(self) -> None:
        self.profile = UserProfileFactory(role="finance")
        self.client.force_authenticate(user=self.profile.user)

    def test_adjustment_upload_posts_known_fee_and_holds_unknown_on_replay(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        channel.cash_account = CashAccountFactory(
            company=self.profile.company, business_entity=channel.business_entity
        )
        channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        order = SalesOrderFactory(
            company=self.profile.company,
            sales_channel=channel,
            marketplace_order_number="ADJUSTED",
            confirmed_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=channel.business_entity)
        book = Workbook()
        book.active.title = "Penghasilan"
        book.active.append(
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"]
        )
        sheet = book.create_sheet("Adjustment")
        sheet.append(
            [
                "Tanggal Penyesuaian Dibuat",
                "Tipe Penyesuaian | Deskripsi",
                "Biaya Penyesuaian",
                "No. Pesanan Terhubung",
            ]
        )
        sheet.append(["2026-04-03", "Biaya Komisi AMS", -12, "ADJUSTED"])
        sheet.append(["2026-04-03", "Unknown fee", -5, "ADJUSTED"])
        sheet.append(["Total Biaya"])
        data = BytesIO()
        book.save(data)
        for _ in range(2):
            response = self.client.post(
                URL,
                {
                    "channel": str(channel.pk),
                    "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
                },
                format="multipart",
            )
            self.assertEqual(response.status_code, 200, response.data)
            rows = RecapTransaction.objects.filter(company=self.profile.company, is_system=True)
            self.assertEqual(rows.count(), 1)
            row = rows.get()
            self.assertEqual(row.category, "MARKETING")
            self.assertEqual(row.shopee_income_entry.sales_order, order)
            self.assertEqual(row.amount, Decimal("12"))
            self.assertEqual(row.direction, "OUT")
            self.assertEqual(row.occurred_at, datetime(2026, 4, 2, 17, tzinfo=timezone.utc))
            hold = ShopeeIncomeEntry.objects.get(channel=channel, applied=False)
            self.assertEqual(hold.hold_details[0]["type"], "unknown_adjustment")
            self.assertFalse(hold.recap_rows.exists())

    def test_aggregate_posting_overflow_rolls_back(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        channel.cash_account = CashAccountFactory(
            company=self.profile.company, business_entity=channel.business_entity
        )
        channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        order = SalesOrderFactory(
            company=self.profile.company,
            sales_channel=channel,
            marketplace_order_number="OVER",
            subtotal=Decimal("100"),
            confirmed_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=channel.business_entity)
        receivable = AccountsReceivableFactory(company=self.profile.company, sales_order=order)
        row = IncomeRow(
            order_number="OVER",
            released_at=datetime(2026, 4, 3, tzinfo=timezone.utc),
            gross=Decimal("100"),
            net=Decimal("100"),
            refund=Decimal("0"),
            seller_discounts=Decimal("10000000000000000"),
            marketplace_fee=Decimal("-9999999999999999"),
            marketing=Decimal("-1"),
            tax=Decimal("0"),
            return_cost=Decimal("0"),
            unknown={},
        )
        with self.assertRaises(ValidationError):
            _apply_income_rows(self.profile.company, str(channel.pk), [row], [])
        self.assertFalse(ShopeeIncomeEntry.objects.filter(channel=channel).exists())
        self.assertFalse(
            RecapTransaction.objects.filter(cash_account=channel.cash_account).exists()
        )
        receivable.refresh_from_db()
        self.assertEqual(receivable.status, AccountsReceivable.SettlementStatus.PENDING)

    def test_register_match_posts_without_flat_cost(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        channel.cash_account = CashAccountFactory(
            company=self.profile.company, business_entity=channel.business_entity
        )
        channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        paid = datetime(2025, 11, 2, tzinfo=timezone.utc)
        order = SalesOrderFactory(
            company=self.profile.company,
            sales_channel=channel,
            marketplace_order_number="FOUND",
            subtotal=Decimal("100"),
            confirmed_date=paid,
            shopee_paid_date=paid,
        )
        SalesOrderItemFactory(sales_order=order, business_entity=channel.business_entity)
        HistoricalOrderFactory(
            company=self.profile.company, business_entity=channel.business_entity, order_id="FOUND"
        )
        book = Workbook()
        sheet = book.active
        sheet.title = "Penghasilan"
        sheet.append(
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"]
        )
        sheet.append(["FOUND", "2026-04-03", 100, 100])
        data = BytesIO()
        book.save(data)
        response = self.client.post(
            URL,
            {
                "channel": str(channel.pk),
                "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        entry = ShopeeIncomeEntry.objects.get(channel=channel)
        self.assertTrue(entry.applied)
        self.assertIsNone(entry.historical_cogs)

    def test_historical_release_retries_after_evidence_and_does_not_move_stock(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        wallet = CashAccountFactory(
            company=self.profile.company, business_entity=channel.business_entity
        )
        channel.cash_account = wallet
        channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        paid = datetime(2025, 11, 2, tzinfo=timezone.utc)
        order = SalesOrderFactory(
            company=self.profile.company,
            sales_channel=channel,
            marketplace_order_number="HIST",
            subtotal=Decimal("100"),
            confirmed_date=paid,
            shopee_paid_date=paid,
        )
        item = SalesOrderItemFactory(
            sales_order=order, business_entity=channel.business_entity, quantity=2
        )
        book = Workbook()
        sheet = book.active
        sheet.title = "Penghasilan"
        sheet.append(
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"]
        )
        sheet.append(["HIST", "2026-04-03", 100, 100])
        data = BytesIO()
        book.save(data)

        def upload():
            return self.client.post(
                URL,
                {
                    "channel": str(channel.pk),
                    "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
                },
                format="multipart",
            )

        stock_count = StockMovement.objects.count()
        foreign = MarketplaceConnectionFactory()
        HistoricalOrderFactory(
            company=foreign.company, business_entity=foreign.business_entity, order_id="HIST"
        )
        self.assertEqual(upload().data["held"], 1)
        HistoricalCoverageFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            start=datetime(2025, 1, 1, tzinfo=timezone.utc),
            end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(upload().data["held"], 1)
        HistoricalCostFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            sku=item.product_variant.sku_variant_code,
            cost=Decimal("12.50"),
        )
        self.assertEqual(upload().status_code, 200)
        entry = ShopeeIncomeEntry.objects.get(channel=channel)
        self.assertTrue(entry.applied)
        self.assertEqual(entry.historical_cogs, Decimal("25.00"))
        self.assertEqual(StockMovement.objects.count(), stock_count)
        cash = sum(
            (
                row.amount if row.direction == "IN" else -row.amount
                for row in RecapTransaction.objects.filter(shopee_income_entry=entry)
            ),
            Decimal(0),
        )
        self.assertEqual(cash, Decimal("100"))
        self.assertEqual(upload().data["created"], 0)
        entry.refresh_from_db()
        self.assertEqual(entry.historical_cogs, Decimal("25.00"))

    def test_other_company_channel_returns_not_found(self) -> None:
        channel = MarketplaceConnectionFactory()
        workbook = Workbook()
        workbook.active.title = "Penghasilan"
        data = BytesIO()
        workbook.save(data)
        response = self.client.post(
            URL,
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 404)

    def test_invalid_workbook_is_rejected(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        response = self.client.post(
            URL,
            {"channel": str(channel.id), "file": SimpleUploadedFile("income.xlsx", b"invalid")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    def test_finance_cannot_resolve_hold(self) -> None:
        response = self.client.post(
            URL + "holds/missing/resolve/", {"reason": "reviewed"}, format="json"
        )
        self.assertEqual(response.status_code, 403)

    def test_other_role_cannot_list_holds(self) -> None:
        profile = UserProfileFactory(role="staff")
        self.client.force_authenticate(user=profile.user)
        self.assertEqual(self.client.get(URL + "holds/").status_code, 403)

    def test_admin_cannot_resolve_other_company_hold(self) -> None:
        channel = MarketplaceConnectionFactory()
        hold = ShopeeIncomeEntryFactory(
            company=channel.company,
            channel=channel,
            business_entity=channel.business_entity,
            source_key="order:foreign",
            order_number="foreign",
            occurred_at=datetime(2026, 4, 3, tzinfo=timezone.utc),
            payload={},
            hold_details=[{"type": "unknown_order"}],
        )
        admin = UserProfileFactory(company=self.profile.company, role="admin")
        self.client.force_authenticate(user=admin.user)
        response = self.client.post(
            URL + f"holds/{hold.id}/resolve/", {"reason": "reviewed"}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_unknown_order_retries_only_matching_channel(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        channel.cash_account = CashAccountFactory(
            company=self.profile.company, business_entity=channel.business_entity
        )
        channel.save(update_fields=["cash_account"])
        other = MarketplaceConnectionFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            cash_account=channel.cash_account,
            display_name="Other",
        )
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        book = Workbook()
        sheet = book.active
        sheet.title = "Penghasilan"
        sheet.append(
            ["No. Pesanan", "Tanggal Dana Dilepaskan", "Harga Produk", "Total Penghasilan"]
        )
        sheet.append(["SYNTHETIC", "2026-04-03", 100, 100])
        data = BytesIO()
        book.save(data)
        for target in (channel, other):
            response = self.client.post(
                URL,
                {
                    "channel": str(target.pk),
                    "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
                },
                format="multipart",
            )
            self.assertEqual(response.status_code, 200, response.data)
        entry = ShopeeIncomeEntry.objects.get(channel=channel)
        other_entry = ShopeeIncomeEntry.objects.get(channel=other)
        self.assertEqual(entry.hold_details[0]["type"], "unknown_order")
        order = SalesOrderFactory(
            company=self.profile.company,
            sales_channel=channel,
            marketplace_order_number="SYNTHETIC",
            subtotal=100,
            confirmed_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=channel.business_entity)
        receivable = AccountsReceivableFactory(
            company=self.profile.company, sales_order=order, expected_amount=100
        )
        retry_unknown_income_holds(self.profile.company, str(channel.pk), {"SYNTHETIC"})
        entry.refresh_from_db()
        other_entry.refresh_from_db()
        receivable.refresh_from_db()
        self.assertTrue(entry.applied)
        self.assertEqual(entry.hold_details, [])
        self.assertEqual(receivable.status, AccountsReceivable.SettlementStatus.SETTLED)
        self.assertFalse(other_entry.applied)
        self.assertEqual(other_entry.hold_details[0]["type"], "unknown_order")

    def test_upload_settles_once_and_posts_net_cash(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.profile.company)
        wallet = CashAccountFactory(
            company=self.profile.company, business_entity=channel.business_entity
        )
        channel.cash_account = wallet
        channel.save(update_fields=["cash_account"])
        PeriodCloseFactory(
            company=self.profile.company,
            business_entity=channel.business_entity,
            period="2025-12",
            is_opening=True,
        )
        order = SalesOrderFactory(
            company=self.profile.company,
            sales_channel=channel,
            marketplace_order_number="SYNTHETIC",
            subtotal=100,
            confirmed_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        SalesOrderItemFactory(sales_order=order, business_entity=channel.business_entity)
        receivable = AccountsReceivableFactory(
            company=self.profile.company, sales_order=order, expected_amount=100
        )
        book = Workbook()
        sheet = book.active
        sheet.title = "Penghasilan"
        sheet.append(
            [
                "Lihat berdasarkan",
                "No. Pesanan",
                "Tanggal Dana Dilepaskan",
                "Harga Produk",
                "Biaya Administrasi",
                "Biaya Komisi AMS",
                "PPh 22",
                "Voucher disponsor oleh Penjual",
                "Total Penghasilan",
            ]
        )
        sheet.append(["Order", "SYNTHETIC", "2026-04-03", 100, -10, -10, -5, -8, 67])
        data = BytesIO()
        book.save(data)
        for index in range(2):
            response = self.client.post(
                URL,
                {
                    "channel": str(channel.id),
                    "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
                },
                format="multipart",
            )
            self.assertEqual(response.status_code, 200, response.data)
            rows = RecapTransaction.objects.filter(
                company=self.profile.company, cash_account=wallet, is_system=True
            )
            if index == 0:
                count = rows.count()
                self.assertGreater(count, 0)
            else:
                self.assertEqual(rows.count(), count)
        net = sum(
            (row.amount if row.direction == "IN" else -row.amount for row in rows), Decimal(0)
        )
        self.assertEqual(net, Decimal("67"))
        receivable.refresh_from_db()
        self.assertEqual(receivable.status, AccountsReceivable.SettlementStatus.SETTLED)
        sheet.cell(row=2, column=9, value=66)
        changed = BytesIO()
        book.save(changed)
        response = self.client.post(
            URL,
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("income.xlsx", changed.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn("rejected_reason", response.data)
        response = self.client.post(
            URL,
            {
                "channel": str(channel.id),
                "file": SimpleUploadedFile("income.xlsx", data.getvalue()),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(rows.count(), count)
        self.assertFalse(
            ShopeeIncomeEntry.objects.filter(company=self.profile.company)
            .exclude(hold_details=[])
            .exists()
        )
