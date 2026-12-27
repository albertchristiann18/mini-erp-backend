from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Sum
from django.utils import timezone
from openpyxl import Workbook
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.catalog.models import Product, ProductVariant
from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory, create_mirror_of
from apps.finance.models import IntercompanyFifoPosting
from apps.finance.services.period_service import period_for
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import ProductCogs, ProductVariantWarehouse, StockMovement
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.models import SalesOrder, SalesReturn
from apps.sales.services.sales_import_service import build_sales_variant_map
from apps.sales.services.sales_service import SalesOrderService
from apps.sales.tests.factories import (
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.parsers.import_sales_parser import ParsedSalesItem, ParsedSalesOrder


class MirroredSaleTest(APITestCase):
    REFUSED = "SKU codes of mirrored products cannot be imported by this command"

    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(company=self.company)
        self.seller = self.channel.business_entity
        owner_channel = MarketplaceConnectionFactory(
            company=self.company, display_name="Owner Shopee Connection"
        )
        self.owner = owner_channel.business_entity
        product = ProductFactory(
            company=self.company, category__company=self.company, business_entity=self.owner
        )
        self.variant = ProductVariantFactory(
            product=product, sku_variant_code="SHIRT-S", total_available_qty=10
        )
        ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse=self.warehouse, physical_qty=10
        )
        self.mirror = create_mirror_of(product, self.seller)
        self.copy = self.mirror.variants.get()
        self.owner_channel = owner_channel
        profile = UserProfileFactory(
            company=self.company, user=UserFactory(is_staff=True), role="admin"
        )
        self.client.force_authenticate(user=profile.user)

    def _layer(self, qty: int = 10, unit_cost: int = 100, **fields: object) -> ProductCogs:
        cost = Decimal(qty * unit_cost)
        defaults: dict[str, object] = {
            "company": self.company,
            "warehouse": self.warehouse,
            "product_variant": self.variant,
            "buying_entity": self.owner,
            "original_qty": qty,
            "remaining_qty": qty,
            "original_cost": cost,
            "remaining_cost": cost,
        }
        return ProductCogsFactory(**{**defaults, **fields})

    def _order(self, *lines: tuple[ProductVariant, int]) -> SalesOrder:
        order = SalesOrderFactory(
            company=self.company, warehouse=self.warehouse, sales_channel=self.channel
        )
        for variant, quantity in lines:
            SalesOrderItemFactory(
                sales_order=order,
                product_variant=variant,
                business_entity=variant.product.business_entity,
                quantity=quantity,
            )
        return order

    def _confirm(self, order: SalesOrder) -> Response:
        return self.client.post(f"/sales-orders/{order.id}/confirm/")

    def _assert_stock(self, quantity: int) -> None:
        stock = ProductVariantWarehouse.objects.get(product_variant=self.variant)
        self.variant.refresh_from_db()
        self.assertEqual(
            (stock.physical_qty, self.variant.total_available_qty), (quantity, quantity)
        )
        self.assertFalse(ProductVariantWarehouse.objects.filter(product_variant=self.copy).exists())
        self.assertFalse(StockMovement.objects.filter(product_variant=self.copy).exists())
        self.assertFalse(ProductCogs.objects.filter(product_variant=self.copy).exists())

    def _debt(self, owner: object) -> Decimal:
        total = IntercompanyFifoPosting.objects.filter(owner=owner, seller=self.seller).aggregate(
            total=Sum("amount")
        )["total"]
        return total or Decimal("0")

    def _stop(self) -> None:
        Product.objects.filter(pk=self.mirror.pk).update(is_active=False)

    def test_confirming_a_mirror_sale_takes_the_sources_stock_and_owes_its_cost(self) -> None:
        layer = self._layer()
        order = self._order((self.copy, 3))

        response = self._confirm(order)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self._assert_stock(7)
        layer.refresh_from_db()
        self.assertEqual((layer.remaining_qty, layer.remaining_cost), (7, Decimal("700")))
        movement = StockMovement.objects.get()
        self.assertEqual(
            (movement.product_variant, movement.balance_before, movement.balance_after),
            (self.variant, 10, 7),
        )
        item = order.items.get()
        self.assertEqual((item.product_variant, item.business_entity), (self.copy, self.seller))
        self.assertEqual(item.actual_cogs_total, Decimal("300"))
        self.assertEqual(self._debt(self.owner), Decimal("300"))

    def test_a_sale_from_two_layers_owes_each_layers_owner(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        self._layer(1, 100, transaction_date="2026-01-01")
        self._layer(9, 200, buying_entity=other, transaction_date="2026-02-01")

        self._confirm(self._order((self.copy, 3)))

        self.assertEqual(
            (self._debt(self.owner), self._debt(other)), (Decimal("100"), Decimal("400"))
        )

    def test_cancel_puts_stock_cost_and_debt_back_also_after_a_stop(self) -> None:
        layer = self._layer()
        order = self._order((self.copy, 3))
        self._confirm(order)
        self._stop()

        response = self.client.post(f"/sales-orders/{order.id}/cancel/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self._assert_stock(10)
        layer.refresh_from_db()
        self.assertEqual((layer.remaining_qty, layer.remaining_cost), (10, Decimal("1000")))
        self.assertEqual(self._debt(self.owner), Decimal("0"))

    def test_return_puts_stock_cost_and_debt_back_also_after_a_stop(self) -> None:
        layer = self._layer()
        order = self._order((self.copy, 1))
        self._confirm(order)
        self._stop()
        sales_return = SalesReturnFactory(
            sales_order=order, status=SalesReturn.ReturnStatus.APPROVED
        )
        returned = SalesReturnItemFactory(
            sales_return=sales_return, sales_order_item=order.items.get()
        )

        response = self.client.post(f"/sales-returns/{sales_return.id}/receive/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self._assert_stock(10)
        layer.refresh_from_db()
        self.assertEqual((layer.remaining_qty, layer.remaining_cost), (10, Decimal("1000")))
        self.assertEqual(self._debt(self.owner), Decimal("0"))
        returned.refresh_from_db()
        self.assertEqual(returned.product_variant, self.copy)

    def test_source_and_mirror_lines_are_checked_together(self) -> None:
        self._layer()
        order = self._order((self.variant, 6), (self.copy, 6))

        response = self._confirm(order)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Required: 12", response.data["error"])
        self._assert_stock(10)
        self.assertFalse(StockMovement.objects.exists())

    def test_two_lines_of_one_variant_are_checked_together_and_chain_balances(self) -> None:
        self._layer()
        refused = self._confirm(self._order((self.variant, 6), (self.variant, 6)))
        self.assertEqual(refused.status_code, status.HTTP_400_BAD_REQUEST)

        accepted = self._confirm(self._order((self.variant, 4), (self.copy, 6)))

        self.assertEqual(accepted.status_code, status.HTTP_200_OK, accepted.data)
        self._assert_stock(0)
        balances = StockMovement.objects.values_list("balance_before", "balance_after")
        self.assertCountEqual([after - before for before, after in balances], [-4, -6])
        self.assertIn(10, [before for before, _ in balances])
        self.assertIn(0, [after for _, after in balances])

    def test_an_entry_split_into_two_orders_refuses_the_second_confirm(self) -> None:
        self._layer()
        for channel in (self.channel, self.owner_channel):
            channel.platform = "MANUAL"
            channel.save(update_fields=["platform"])
        response = self.client.post(
            "/sales-orders/",
            {
                "warehouse_id": str(self.warehouse.id),
                "marketplace_order_number": "M-1",
                "order_date": timezone.now().isoformat(),
                "items": [
                    {"product_variant_id": str(v.id), "quantity": 6, "selling_price": 1}
                    for v in (self.variant, self.copy)
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        first, second = SalesOrder.objects.order_by("pk")

        self.assertEqual(self._confirm(first).status_code, status.HTTP_200_OK)
        self.assertEqual(self._confirm(second).status_code, status.HTTP_400_BAD_REQUEST)
        self._assert_stock(4)

    def test_a_stopped_mirror_is_refused_until_it_is_turned_on_again(self) -> None:
        self._layer()
        sold = self._order((self.copy, 1))
        self._confirm(sold)
        url = f"/product/{self.mirror.id}/mirror/"
        self.assertEqual(
            self.client.patch(url, {"is_active": False}, format="json").status_code,
            status.HTTP_200_OK,
        )
        order = self._order((self.copy, 1))

        for response in (
            self._confirm(order),
            self.client.patch(f"/sales-orders/{order.id}/", {"status": "CONFIRMED"}, format="json"),
        ):
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("stopped", str(response.data))
        self.assertEqual(
            self._confirm(self._order((self.variant, 1))).status_code, status.HTTP_200_OK
        )
        past = self.client.get(f"/sales-orders/{sold.id}/")
        self.assertEqual(past.data["status"], "CONFIRMED")
        report = self.client.get(
            "/finance/reports/income-statement/",
            {
                "scope": f"entity:{self.seller.pk}",
                "period": period_for(self.company, timezone.now()),
            },
        )
        lines = {line["label"]: line["amount"] for line in report.data["lines"]}
        self.assertEqual(Decimal(lines["COGS"]), Decimal("100"))

        self.client.patch(url, {"is_active": True}, format="json")

        self.assertEqual(self._confirm(order).status_code, status.HTTP_200_OK)
        self._assert_stock(7)

    def _synced(self, sent_status: str) -> SalesOrder:
        return SalesOrderService().create_sales_order(
            {
                "company_id": str(self.company.id),
                "warehouse_id": str(self.warehouse.id),
                "sales_channel_id": self.channel.pk,
                "order_date": timezone.now(),
                "status": sent_status,
                "items": [
                    {
                        "product_variant_id": str(self.copy.id),
                        "quantity": 1,
                        "selling_price": 1,
                    }
                ],
            }
        )

    def test_a_synced_mirror_order_takes_stock_and_keeps_the_sent_status(self) -> None:
        self._layer()
        for sent in ("CONFIRMED", "SHIPPING", "DELIVERED", "COMPLETED"):
            with self.subTest(sent=sent):
                order = self._synced(sent)
                order.refresh_from_db()
                self.assertEqual(order.status, sent)
                self.assertIsNotNone(order.confirmed_date)
        self._assert_stock(6)

    def test_a_synced_mirror_order_first_seen_as_returned_stays_pending(self) -> None:
        self._layer()

        self.assertEqual(self._synced("RETURNED").status, SalesOrder.OrderStatus.PENDING)
        self._assert_stock(10)

    def test_a_synced_order_in_a_closed_month_stays_pending(self) -> None:
        self._layer()
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.seller,
            period=period_for(self.company, timezone.now()),
        )

        with self.assertLogs("apps.sales.services.sales_service", "WARNING"):
            order = self._synced("SHIPPING")

        order.refresh_from_db()
        self.assertEqual(order.status, SalesOrder.OrderStatus.PENDING)
        self._assert_stock(10)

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

    def test_import_refuses_a_renamed_mirrors_code_on_another_entitys_channel(self) -> None:
        ProductVariant.objects.filter(pk=self.copy.pk).update(sku_variant_code="SELL-S")

        with self.assertRaisesMessage(ValidationError, f"{self.REFUSED}: SELL-S."):
            build_sales_variant_map(
                self.company, str(self.owner_channel.id), self._parsed("SELL-S")
            )

    def test_refused_import_leaves_existing_orders_intact(self) -> None:
        existing = self._order((self.copy, 1))
        book = Workbook()
        assert book.active is not None
        book.active.title = "Sales May 2025"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sales.xlsx"
            book.save(path)

            for mirror_state in ("active", "stopped"):
                if mirror_state == "stopped":
                    self._stop()
                with (
                    self.subTest(mirror_state),
                    patch(
                        "core.management.commands.import_sales.parse_sales_sheet",
                        return_value=self._parsed("SHIRT-S"),
                    ),
                ):
                    with self.assertRaisesMessage(CommandError, f"{self.REFUSED}: SHIRT-S."):
                        call_command(
                            "import_sales",
                            file=str(path),
                            channel=str(self.channel.id),
                            company=self.company.name,
                            stdout=StringIO(),
                        )
                    self.assertTrue(SalesOrder.objects.filter(pk=existing.pk).exists())
                    self.assertEqual(existing.items.count(), 1)

    def test_import_on_the_source_entitys_channel_matches_the_source(self) -> None:
        matches = build_sales_variant_map(
            self.company, str(self.owner_channel.id), self._parsed("SHIRT-S")
        )

        self.assertEqual(matches, {"SHIRT-S": str(self.variant.id)})
