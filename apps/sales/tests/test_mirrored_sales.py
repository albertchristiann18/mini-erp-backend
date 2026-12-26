from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from openpyxl import Workbook
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.models import ProductVariant
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory, create_mirror_of
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from apps.sales.models import SalesOrder
from apps.sales.services.sales_import_service import build_sales_variant_map
from apps.sales.services.sales_service import SalesOrderService
from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.parsers.import_sales_parser import ParsedSalesItem, ParsedSalesOrder


class MirroredSaleTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(company=self.company)
        owner_channel = MarketplaceConnectionFactory(
            company=self.company, display_name="Owner Shopee Connection"
        )
        self.owner = owner_channel.business_entity
        product = ProductFactory(
            company=self.company, category__company=self.company, business_entity=self.owner
        )
        self.variant = ProductVariantFactory(product=product, sku_variant_code="SHIRT-S")
        self.copy = create_mirror_of(product, self.channel.business_entity).variants.get()
        self.owner_channel = owner_channel
        profile = UserProfileFactory(company=self.company, user=UserFactory(is_staff=True))
        self.client.force_authenticate(user=profile.user)

    def test_confirming_through_the_api_or_a_status_update_is_refused(self) -> None:
        order = SalesOrderFactory(
            company=self.company, warehouse=self.warehouse, sales_channel=self.channel
        )
        SalesOrderItemFactory(sales_order=order, product_variant=self.copy)

        for response in (
            self.client.post(f"/sales-orders/{order.id}/confirm/"),
            self.client.patch(f"/sales-orders/{order.id}/", {"status": "CONFIRMED"}, format="json"),
        ):
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("mirrored", str(response.data))
        order.refresh_from_db()
        self.assertEqual(order.status, SalesOrder.OrderStatus.PENDING)

    def test_a_synced_order_for_a_mirror_stays_pending(self) -> None:
        order = SalesOrderService().create_sales_order(
            {
                "company_id": str(self.company.id),
                "warehouse_id": str(self.warehouse.id),
                "sales_channel_id": self.channel.pk,
                "order_date": timezone.now(),
                "status": "CONFIRMED",
                "items": [
                    {"product_variant_id": str(self.copy.id), "quantity": 1, "selling_price": 1}
                ],
            }
        )

        self.assertEqual(order.status, SalesOrder.OrderStatus.PENDING)

    def _parsed(self, sku: str) -> list[ParsedSalesOrder]:
        return [
            ParsedSalesOrder(
                order_number="PKG-1",
                status="COMPLETED",
                is_stock_affecting=True,
                order_date=datetime(2026, 1, 1, tzinfo=UTC),
                customer_name="",
                courier_name="",
                tracking_number="",
                subtotal=1,
                net_revenue=1,
                sheet_name="Sales",
                items=[ParsedSalesItem(sku_code=sku, quantity=1, selling_price=1, line_total=1)],
            )
        ]

    def test_import_refuses_a_mirrors_code_also_after_it_was_renamed(self) -> None:
        for code in ("SHIRT-S", "SELL-S"):
            ProductVariant.objects.filter(pk=self.copy.pk).update(sku_variant_code=code)
            for channel in (self.channel, self.owner_channel):
                if code == "SHIRT-S" and channel is self.owner_channel:
                    continue
                with self.subTest(code=code, channel=channel.pk):
                    with self.assertRaisesMessage(ValidationError, "mirrored"):
                        build_sales_variant_map(self.company, str(channel.id), self._parsed(code))

    def test_refused_import_leaves_existing_orders_intact(self) -> None:
        existing = SalesOrderFactory(
            company=self.company, warehouse=self.warehouse, sales_channel=self.channel
        )
        book = Workbook()
        assert book.active is not None
        book.active.title = "Sales May 2025"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sales.xlsx"
            book.save(path)

            with patch(
                "core.management.commands.import_sales.parse_sales_sheet",
                return_value=self._parsed("SHIRT-S"),
            ):
                with self.assertRaisesMessage(CommandError, "mirrored"):
                    call_command(
                        "import_sales",
                        file=str(path),
                        channel=str(self.channel.id),
                        company=self.company.name,
                        stdout=StringIO(),
                    )

        self.assertTrue(SalesOrder.objects.filter(pk=existing.pk).exists())

    def test_import_on_the_source_entitys_channel_matches_the_source(self) -> None:
        matches = build_sales_variant_map(
            self.company, str(self.owner_channel.id), self._parsed("SHIRT-S")
        )

        self.assertEqual(matches, {"SHIRT-S": str(self.variant.id)})
