import io
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated as IsAuthenticatedPermission
from rest_framework.response import Response
from rest_framework.test import APIClient, APITestCase

_real_auth_has_permission = IsAuthenticatedPermission.has_permission

from apps.catalog.tests.factories import (
    CategoryFactory,
    ProductDimensionImageFactory,
    ProductFactory,
    ProductPhotoFactory,
    ProductVariantFactory,
)
from apps.finance.services.period_service import period_for
from apps.finance.tests.factories import PeriodCloseFactory
from apps.inventory.models import (
    ProductCogs,
    ProductVariantWarehouse,
    StockMovement,
    Warehouse,
)
from apps.inventory.services.inventory_service import InventoryService
from apps.inventory.tests.factories import (
    ProductCogsFactory,
    ProductVariantWarehouseFactory,
    StockMovementFactory,
)
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
)
from apps.purchasing.tests.factories import PurchaseOrderFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory
from core.permissions import IsStaffOrReadOnly as StaffPerm
from core.utils import generate_ulid

_real_staff_perm = StaffPerm.has_permission


class CompanyScopedViewsTest(APITestCase):
    """Tests for company-scoped data isolation in inventory views."""

    def setUp(self):
        self.company_a = CompanyFactory()
        self.company_b = CompanyFactory()
        self.user_a = User.objects.create_user(
            username="user_a", password="password", is_staff=True
        )
        self.user_b = User.objects.create_user(
            username="user_b", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user_a, company=self.company_a, role="admin")
        UserProfile.objects.create(user=self.user_b, company=self.company_b, role="admin")

        self.warehouse_a = WarehouseFactory(company=self.company_a, is_active=True)
        self.warehouse_b = WarehouseFactory(company=self.company_b, is_active=True)

        self.category_a = CategoryFactory(company=self.company_a)
        self.category_b = CategoryFactory(company=self.company_b)

        self.product_a = ProductFactory(
            company=self.company_a, category=self.category_a, is_active=True
        )
        self.product_b = ProductFactory(
            company=self.company_b, category=self.category_b, is_active=True
        )

        self.variant_a = ProductVariantFactory(
            product=self.product_a, company=self.company_a, is_active=True
        )
        self.variant_b = ProductVariantFactory(
            product=self.product_b, company=self.company_b, is_active=True
        )

    def test_warehouse_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/warehouse/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [w["id"] for w in response.data["results"]]
        self.assertIn(str(self.warehouse_a.id), ids)
        self.assertNotIn(str(self.warehouse_b.id), ids)

    def test_staff_creates_warehouse_and_sees_it_in_their_company_list(self) -> None:
        self.client.force_authenticate(user=self.user_a)
        payload = {"name": "Overflow Store", "address": "12 Dock Road", "is_active": True}
        response = self.client.post("/warehouse/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Warehouse.objects.get(id=response.data["id"]).company, self.company_a)

        listing = self.client.get("/warehouse/")
        self.assertIn(response.data["id"], [w["id"] for w in listing.data["results"]])

    def test_switched_off_warehouse_can_be_found_and_switched_on_again(self) -> None:
        self.client.force_authenticate(user=self.user_a)
        off = WarehouseFactory(company=self.company_a, is_active=False)
        foreign = WarehouseFactory(company=self.company_b, is_active=False)

        active_only = self.client.get("/warehouse/").data["results"]
        everything = self.client.get("/warehouse/?include_inactive=true").data["results"]
        self.assertNotIn(str(off.id), [w["id"] for w in active_only])
        self.assertIn(str(off.id), [w["id"] for w in everything])
        self.assertNotIn(str(foreign.id), [w["id"] for w in everything])
        self.assertEqual(
            self.client.get(f"/warehouse/{foreign.id}/").status_code, status.HTTP_404_NOT_FOUND
        )

        response = self.client.patch(f"/warehouse/{off.id}/", {"is_active": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        off.refresh_from_db()
        self.assertTrue(off.is_active)

    def test_warehouse_with_only_opening_stock_cannot_be_deleted(self) -> None:
        self.client.force_authenticate(user=self.user_a)
        layer = ProductCogsFactory(
            company=self.company_a, warehouse=self.warehouse_a, product_variant=self.variant_a
        )

        response = self.client.delete(f"/warehouse/{self.warehouse_a.id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            response.data, {"error": "Cannot delete warehouse — it has stock cost records"}
        )
        self.assertTrue(ProductCogs.objects.filter(pk=layer.pk).exists())

    def test_warehouse_without_stock_layers_can_be_deleted(self) -> None:
        self.client.force_authenticate(user=self.user_a)

        response = self.client.delete(f"/warehouse/{self.warehouse_a.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Warehouse.objects.filter(pk=self.warehouse_a.pk).exists())

    def test_switched_off_warehouse_cannot_be_deleted(self) -> None:
        self.client.force_authenticate(user=self.user_a)
        off = WarehouseFactory(company=self.company_a, is_active=False)

        for query in ("", "?include_inactive=true"):
            response = self.client.delete(f"/warehouse/{off.id}/{query}")
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.assertTrue(Warehouse.objects.filter(pk=off.pk).exists())

    def test_new_warehouse_cannot_be_assigned_to_another_company(self) -> None:
        self.client.force_authenticate(user=self.user_a)
        payload = {"name": "Overflow Store", "is_active": True, "company": str(self.company_b.id)}
        response = self.client.post("/warehouse/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Warehouse.objects.get(id=response.data["id"]).company, self.company_a)

    def test_stock_adjustments_record_movements_for_authenticated_company(self) -> None:
        self.client.force_authenticate(user=self.user_a)
        ProductVariantWarehouseFactory(
            company=self.company_a,
            product_variant=self.variant_a,
            warehouse=self.warehouse_a,
            physical_qty=10,
        )
        adjustment = {
            "variant_id": str(self.variant_a.id),
            "warehouse_id": str(self.warehouse_a.id),
            "type": "add",
            "qty": 5,
        }
        for endpoint, payload, new_qty in (
            ("inventory-bulk-adjust", adjustment, 15),
            ("inventory-bulk-bulk-update", [adjustment], 20),
        ):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(reverse(endpoint), payload, format="json")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["summary"]["successful"], 1)
                self.assertEqual(response.data["results"][0]["new_qty"], new_qty)

        response = self.client.get(reverse("stock-movement-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        company_id = str(self.company_a.id)
        self.assertCountEqual(
            [
                (movement["company"], movement["balance_before"], movement["balance_after"])
                for movement in response.data["results"]
            ],
            [(company_id, 10, 15), (company_id, 15, 20)],
        )

    def test_stock_adjustments_require_a_company_profile(self) -> None:
        self.client.force_authenticate(user=UserFactory(is_staff=True))
        adjustment = {
            "variant_id": str(generate_ulid()),
            "warehouse_id": str(generate_ulid()),
            "type": "add",
            "qty": 5,
        }
        for endpoint, payload in (
            ("inventory-bulk-adjust", adjustment),
            ("inventory-bulk-bulk-update", [adjustment]),
        ):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(reverse(endpoint), payload, format="json")
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class CostedStockAdjustmentAPITest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.user = UserFactory(is_staff=True)
        UserProfileFactory(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)
        self.owner = BusinessEntityFactory(company=self.company)
        self.variant = ProductVariantFactory(
            company=self.company, product__company=self.company, product__business_entity=self.owner
        )
        self.stock = ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse__company=self.company, physical_qty=5
        )

    def layer(self, received: date, cost: str, quantity: int, owner=None, **fields):
        return ProductCogsFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.stock.warehouse,
            buying_entity=owner,
            transaction_date=received,
            cogs_amount=Decimal(cost),
            original_qty=quantity,
            remaining_qty=quantity,
            **fields,
        )

    def adjustment(self, action: str, qty: int, **fields):
        return {
            "variant_id": str(self.variant.id),
            "warehouse_id": str(self.stock.warehouse_id),
            "type": action,
            "qty": qty,
            **fields,
        }

    def post_adjustments(self, *adjustments):
        return self.client.post("/inventory/adjust-costed/", list(adjustments), format="json")

    def test_costed_increase_reconstructs_an_owned_layer_before_existing_stock(self):
        self.layer(date(2026, 2, 1), "20.25", 5, self.owner)
        response = self.post_adjustments(self.adjustment("set", 7, unit_cost="10.75"))

        self.assertEqual(response.status_code, 200, response.data)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.physical_qty, 7)
        layer = ProductCogs.objects.get(is_manually_costed=True)
        self.assertEqual(layer.transaction_date, date(2026, 1, 31))
        self.assertEqual(layer.buying_entity, self.owner)
        self.assertEqual(layer.remaining_qty, 2)
        self.assertEqual(layer.cogs_amount, Decimal("10.75"))
        movement = StockMovement.objects.get()
        self.assertEqual(movement.inventory_value, Decimal("21.50"))
        self.assertEqual(movement.cdate.date(), timezone.now().date())
        self.assertEqual(
            movement.valuation_by_entity,
            [{"entity_id": str(self.owner.id), "quantity": 2, "amount": "21.50"}],
        )
        summary = self.client.get("/inventory-summary/")
        self.assertEqual(
            summary.data["products"][0]["variants"][0]["latest_layer_unit_cost"], "20.25"
        )

    def test_costed_increase_rejects_an_inactive_owner_or_stock_target(self):
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        increase = self.adjustment("add", 1, unit_cost="10.75")
        self.assertEqual(self.post_adjustments(increase).status_code, 400)

        self.owner.is_active = True
        self.owner.save(update_fields=["is_active"])
        self.stock.warehouse.is_active = False
        self.stock.warehouse.save(update_fields=["is_active"])
        self.assertEqual(self.post_adjustments(increase).status_code, 400)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.physical_qty, 5)
        self.assertFalse(StockMovement.objects.exists())

    def test_endorse_consumes_oldest_layers_and_preserves_exact_owner_values(self):
        oldest = self.layer(date(2026, 1, 1), "10.75", 2, self.owner)
        unowned = self.layer(date(2026, 1, 2), "5.15", 1)
        newest = self.layer(
            date(2026, 1, 3),
            "20.20",
            2,
            BusinessEntityFactory(company=self.company),
            original_cost=Decimal("40.41"),
            remaining_cost=Decimal("40.41"),
        )
        response = self.post_adjustments(
            self.adjustment("min", 4, reason="endorse", note="Promotional samples")
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.physical_qty, 1)
        for layer, remaining in ((oldest, 0), (unowned, 0), (newest, 1)):
            layer.refresh_from_db()
            self.assertEqual(layer.remaining_qty, remaining)
        self.assertEqual(newest.remaining_cost, Decimal("20.21"))
        movement = StockMovement.objects.get()
        self.assertEqual(movement.quantity, -4)
        self.assertEqual(movement.reason, "endorse")
        self.assertEqual(movement.note, "Promotional samples")
        self.assertEqual(movement.inventory_value, Decimal("-46.85"))
        self.assertCountEqual(
            movement.valuation_by_entity,
            [
                {"entity_id": str(self.owner.id), "quantity": -2, "amount": "-21.50"},
                {"entity_id": None, "quantity": -1, "amount": "-5.15"},
                {"entity_id": str(newest.buying_entity_id), "quantity": -1, "amount": "-20.20"},
            ],
        )

    def test_costed_batch_rolls_back_when_a_reduction_lacks_valued_stock(self):
        foreign_layer = self.layer(date(2026, 1, 1), "10.75", 5, BusinessEntityFactory())
        response = self.post_adjustments(
            self.adjustment("add", 1, unit_cost="1.00"),
            self.adjustment("min", 2, reason="adjustment"),
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.stock.refresh_from_db()
        foreign_layer.refresh_from_db()
        self.assertEqual(self.stock.physical_qty, 5)
        self.assertEqual(foreign_layer.remaining_qty, 5)
        self.assertEqual(ProductCogs.objects.count(), 1)
        self.assertFalse(StockMovement.objects.exists())

    def test_costed_adjustment_rejects_missing_and_invalid_directional_fields(self):
        for fields in (
            self.adjustment("add", 1),
            self.adjustment("add", 1, unit_cost="1.001"),
            self.adjustment("add", 2, unit_cost="5000000000000000.00"),
            self.adjustment("set", 4),
            self.adjustment("min", 1, reason="endorse", unit_cost="2.00"),
            self.adjustment("min", -1, reason="adjustment"),
            self.adjustment("add", 1, unit_cost="1.00", warehouse_id=str(generate_ulid())),
        ):
            with self.subTest(fields=fields):
                response = self.post_adjustments(fields)
                self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(StockMovement.objects.exists())

    def test_costed_reduction_rejects_an_affected_owner_with_a_closed_period(self):
        layer_owner = BusinessEntityFactory(company=self.company)
        layer = self.layer(date(2026, 1, 1), "10.75", 5, layer_owner)
        PeriodCloseFactory(
            company=self.company,
            business_entity=layer_owner,
            period=period_for(self.company, timezone.now()),
            is_opening=False,
        )

        response = self.post_adjustments(self.adjustment("min", 1, reason="adjustment"))

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "period_closed")
        layer.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(layer.remaining_qty, 5)
        self.assertEqual(self.stock.physical_qty, 5)
        self.assertFalse(StockMovement.objects.exists())

    def test_costed_first_entry_creates_the_missing_stock_record(self):
        variant = ProductVariantFactory(
            company=self.company, product__company=self.company, product__business_entity=self.owner
        )

        response = self.post_adjustments(
            self.adjustment("set", 4, variant_id=str(variant.id), unit_cost="50000")
        )

        self.assertEqual(response.status_code, 200, response.data)
        stock = ProductVariantWarehouse.objects.get(
            product_variant=variant, warehouse=self.stock.warehouse
        )
        self.assertEqual(stock.physical_qty, 4)


class AvgSalesViewTest(APITestCase):
    """Tests for GET /avg-sales/ endpoint"""

    def setUp(self):
        self.client = APIClient()
        user = User.objects.create_user(username="staff", password="password", is_staff=True)
        self.client.force_authenticate(user=user)
        self.company = CompanyFactory()
        UserProfileFactory(user=user, company=self.company, role="admin")
        self.warehouse = WarehouseFactory(company=self.company)

    def test_missing_variant_ids_returns_400(self):
        response = self.client.get("/avg-sales/?days=30")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.data)

    def test_invalid_days_returns_400(self):
        response = self.client.get("/avg-sales/?days=14&variant_ids=abc")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.data)

    def test_valid_request_no_sales(self):
        variant = ProductVariantFactory(company=self.company)
        response = self.client.get(f"/avg-sales/?days=30&variant_ids={variant.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["avg_sales_per_day"], 0.0)
        self.assertEqual(response.data["results"][0]["total_qty_sold"], 0)

    def test_valid_request_with_sales(self):
        from apps.sales.models import SalesOrder
        from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory

        variant = ProductVariantFactory(company=self.company)
        so = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            status=SalesOrder.OrderStatus.COMPLETED,
            order_date=timezone.now(),
        )
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=variant,
            quantity=30,
        )
        response = self.client.get(f"/avg-sales/?days=30&variant_ids={variant.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["avg_sales_per_day"], 1.0)
        self.assertEqual(response.data["results"][0]["total_qty_sold"], 30)

    def test_cancelled_orders_excluded(self):
        from apps.sales.models import SalesOrder
        from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory

        variant = ProductVariantFactory(company=self.company)
        so = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            status=SalesOrder.OrderStatus.CANCELLED,
            order_date=timezone.now(),
        )
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=variant,
            quantity=30,
        )
        response = self.client.get(f"/avg-sales/?days=30&variant_ids={variant.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["avg_sales_per_day"], 0.0)

    def test_7_day_window(self):
        from apps.sales.models import SalesOrder
        from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory

        variant = ProductVariantFactory(company=self.company)
        so = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            status=SalesOrder.OrderStatus.COMPLETED,
            order_date=timezone.now(),
        )
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=variant,
            quantity=7,
        )
        response = self.client.get(f"/avg-sales/?days=7&variant_ids={variant.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["avg_sales_per_day"], 1.0)

    def test_window_starts_at_jakarta_midnight(self):
        from apps.sales.models import SalesOrder
        from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory

        variant = ProductVariantFactory(company=self.company)
        # the window's first Jakarta midnight is 2 March 17:00 UTC
        for order_date, quantity in (
            (datetime(2026, 3, 2, 16, 59, tzinfo=UTC), 100),
            (datetime(2026, 3, 2, 17, 0, tzinfo=UTC), 7),
        ):
            so = SalesOrderFactory(
                company=self.company,
                warehouse=self.warehouse,
                status=SalesOrder.OrderStatus.COMPLETED,
                order_date=order_date,
            )
            SalesOrderItemFactory(sales_order=so, product_variant=variant, quantity=quantity)

        # 01:00 on 10 March in Jakarta, still 9 March in UTC
        with patch("django.utils.timezone.now", return_value=datetime(2026, 3, 9, 18, tzinfo=UTC)):
            response = self.client.get(f"/avg-sales/?days=7&variant_ids={variant.id}")

        self.assertEqual(response.data["date_from"], "2026-03-03")
        self.assertEqual(response.data["results"][0]["total_qty_sold"], 7)

    def test_other_company_variants_are_not_returned(self):
        from apps.sales.models import SalesOrder
        from apps.sales.tests.factories import SalesOrderFactory, SalesOrderItemFactory

        other_company = CompanyFactory()
        variant = ProductVariantFactory(company=self.company)
        other_variant = ProductVariantFactory(company=other_company)
        for company, warehouse, sold, quantity in (
            (self.company, self.warehouse, variant, 30),
            (other_company, WarehouseFactory(company=other_company), other_variant, 60),
        ):
            so = SalesOrderFactory(
                company=company,
                warehouse=warehouse,
                status=SalesOrder.OrderStatus.COMPLETED,
                order_date=timezone.now(),
            )
            SalesOrderItemFactory(sales_order=so, product_variant=sold, quantity=quantity)

        response = self.client.get(
            f"/avg-sales/?days=30&variant_ids={variant.id},{other_variant.id}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["variant_id"] for r in response.data["results"]], [str(variant.id)])
        self.assertEqual(response.data["results"][0]["avg_sales_per_day"], 1.0)
        self.assertEqual(response.data["results"][0]["total_qty_sold"], 30)


class InventorySummaryAPITest(APITestCase):
    """Tests for GET /api/inventory/inventory-summary/ endpoint"""

    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.other_company = CompanyFactory()
        self.user = User.objects.create_user(
            username="inventory_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

        self.warehouse = WarehouseFactory(company=self.company, is_active=True)
        self.other_warehouse = WarehouseFactory(company=self.other_company, is_active=True)

    def test_returns_products_scoped_to_company(self):
        """Company A sees only its own products."""
        category_a = CategoryFactory(company=self.company)
        product_a = ProductFactory(company=self.company, category=category_a, is_active=True)
        variant_a1 = ProductVariantFactory(
            product=product_a,
            company=self.company,
            is_active=True,
            current_cogs=50000,
            base_price=100000,
            variant_values={"1": "Navy"},
        )
        variant_a2 = ProductVariantFactory(
            product=product_a,
            company=self.company,
            is_active=True,
            current_cogs=60000,
            base_price=120000,
            variant_values={"1": "Red"},
        )
        ProductVariantWarehouseFactory(
            product_variant=variant_a1,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=10,
        )
        ProductVariantWarehouseFactory(
            product_variant=variant_a2,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=5,
        )

        category_b = CategoryFactory(company=self.other_company)
        product_b = ProductFactory(company=self.other_company, category=category_b, is_active=True)
        variant_b = ProductVariantFactory(
            product=product_b,
            company=self.other_company,
            is_active=True,
            variant_values={"1": "Blue"},
        )
        ProductVariantWarehouseFactory(
            product_variant=variant_b,
            warehouse=self.other_warehouse,
            company=self.other_company,
            physical_qty=3,
        )

        response = self.client.get("/inventory-summary/")
        self.assertEqual(response.status_code, 200)

        product_ids = [p["product_id"] for p in response.data["products"]]
        self.assertIn(str(product_a.id), product_ids)
        self.assertNotIn(str(product_b.id), product_ids)

        self.assertIn("warehouses", response.data)
        self.assertIn("products", response.data)
        self.assertIn("summary", response.data)

    def test_variant_includes_warehouse_stocks(self):
        """Variant response includes warehouse_stocks dict and total_qty."""
        category = CategoryFactory(company=self.company)
        product = ProductFactory(company=self.company, category=category, is_active=True)
        variant = ProductVariantFactory(
            product=product,
            company=self.company,
            is_active=True,
            current_cogs=50000,
            base_price=100000,
        )
        warehouse2 = WarehouseFactory(company=self.company, is_active=True)

        ProductVariantWarehouseFactory(
            product_variant=variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=7,
        )
        ProductVariantWarehouseFactory(
            product_variant=variant,
            warehouse=warehouse2,
            company=self.company,
            physical_qty=3,
        )

        response = self.client.get("/inventory-summary/")
        self.assertEqual(response.status_code, 200)

        variant_data = response.data["products"][0]["variants"][0]
        self.assertEqual(variant_data["total_qty"], 10)
        self.assertIn(str(self.warehouse.id), variant_data["warehouse_stocks"])
        self.assertIn(str(warehouse2.id), variant_data["warehouse_stocks"])
        self.assertEqual(variant_data["warehouse_stocks"][str(self.warehouse.id)], 7)
        self.assertEqual(variant_data["warehouse_stocks"][str(warehouse2.id)], 3)

    def test_summary_totals(self):
        """Summary totals are computed correctly from current_cogs * total_qty."""
        category = CategoryFactory(company=self.company)
        product = ProductFactory(company=self.company, category=category, is_active=True)
        variant = ProductVariantFactory(
            product=product,
            company=self.company,
            is_active=True,
            current_cogs=100000,
            base_price=200000,
        )
        ProductVariantWarehouseFactory(
            product_variant=variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=5,
        )

        response = self.client.get("/inventory-summary/")
        self.assertEqual(response.status_code, 200)

        summary = response.data["summary"]
        self.assertEqual(summary["total_cogs_stock"], 500000)
        self.assertEqual(summary["total_selling_price"], 1000000)

    def test_received_stock_shows_cost_from_its_layers_not_current_cogs(self) -> None:
        variant = ProductVariantFactory(
            product=ProductFactory(company=self.company),
            company=self.company,
            current_cogs=0,
        )
        ProductVariantWarehouseFactory(
            product_variant=variant, warehouse=self.warehouse, physical_qty=10
        )
        # A partly consumed layer is valued at its remaining_cost, not quantity x unit cost.
        ProductCogsFactory(
            company=self.company,
            product_variant=variant,
            warehouse=self.warehouse,
            cogs_amount=Decimal("50000"),
            remaining_qty=4,
            remaining_cost=Decimal("200000.02"),
        )
        ProductCogsFactory(
            company=self.company,
            product_variant=variant,
            warehouse=self.warehouse,
            cogs_amount=Decimal("50000"),
            remaining_qty=6,
        )

        response = self.client.get("/inventory-summary/")

        row = response.data["products"][0]["variants"][0]
        self.assertEqual(row["stock_cost_total"], "500000.02")
        self.assertEqual(row["unit_stock_cost"], "50000.00")
        self.assertEqual(response.data["summary"]["total_cogs_stock"], 500000)

    def test_stock_added_through_adjustment_is_costed_from_its_layers(self) -> None:
        BusinessEntityFactory(company=self.company)
        variant = ProductVariantFactory(
            product=ProductFactory(company=self.company),
            company=self.company,
            current_cogs=0,
        )
        for qty, unit_cost in ((3, Decimal("40000")), (7, Decimal("50000"))):
            InventoryService().adjust_stock_batch(
                [
                    {
                        "warehouse_id": str(self.warehouse.pk),
                        "variant_id": str(variant.pk),
                        "type": "add",
                        "qty": qty,
                        "unit_cost": unit_cost,
                    }
                ],
                company_id=str(self.company.pk),
                costed=True,
            )

        response = self.client.get("/inventory-summary/")

        row = response.data["products"][0]["variants"][0]
        self.assertEqual(row["stock_cost_total"], "470000.00")
        self.assertEqual(row["unit_stock_cost"], "47000.00")
        self.assertEqual(response.data["summary"]["total_cogs_stock"], 470000)

    def test_stock_without_layers_is_costed_at_current_cogs(self) -> None:
        variant = ProductVariantFactory(
            product=ProductFactory(company=self.company),
            company=self.company,
            current_cogs=Decimal("1500.50"),
        )
        ProductVariantWarehouseFactory(
            product_variant=variant, warehouse=self.warehouse, physical_qty=4
        )

        row = self.client.get("/inventory-summary/").data["products"][0]["variants"][0]

        self.assertEqual(row["stock_cost_total"], "6002.00")
        self.assertEqual(row["unit_stock_cost"], "1500.50")

    def test_unauthenticated_returns_403(self):
        """Unauthenticated request returns 403."""
        with patch.object(IsAuthenticatedPermission, "has_permission", _real_auth_has_permission):
            client = APIClient()
            response = client.get("/inventory-summary/")
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_photo_url_is_none_when_no_photo(self):
        """Product without photo returns null photo_url."""
        category = CategoryFactory(company=self.company)
        product = ProductFactory(
            company=self.company,
            category=category,
            is_active=True,
            product_photo=None,
        )
        ProductVariantFactory(
            product=product,
            company=self.company,
            is_active=True,
            current_cogs=10000,
            base_price=20000,
        )

        response = self.client.get("/inventory-summary/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["products"][0]["photo_url"])

    def test_photo_url_uses_primary_photo_from_gallery(self):
        """Photo URL comes from the primary ProductPhoto gallery, not legacy product_photo."""
        category = CategoryFactory(company=self.company)
        product = ProductFactory(
            company=self.company,
            category=category,
            is_active=True,
            product_photo=None,
        )
        ProductVariantFactory(
            product=product,
            company=self.company,
            is_active=True,
            current_cogs=10000,
            base_price=20000,
        )
        ProductPhotoFactory(product=product, company=self.company, is_primary=True, order=0)

        response = self.client.get("/inventory-summary/")
        self.assertEqual(response.status_code, 200)
        photo_url = response.data["products"][0]["photo_url"]
        self.assertIsNotNone(photo_url)
        self.assertIn("test_photo", photo_url)

    def test_local_summary_photo_url_selects_the_primary_gallery_image(self) -> None:
        product = ProductFactory(company=self.company)
        photo = ProductPhotoFactory(
            product=product, is_primary=True, image="products/photos/primary.jpg"
        )

        with self.settings(MEDIA_STORAGE="local"):
            response = self.client.get("/inventory-summary/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["products"][0]["photo_url"],
            f"http://testserver/product/{product.id}/photo-proxy/?source=gallery&id={photo.id}",
        )

    def test_no_n1_queries(self):
        """Number of queries is bounded (no N+1)."""
        category = CategoryFactory(company=self.company)
        warehouse2 = WarehouseFactory(company=self.company, is_active=True)
        products = ProductFactory.create_batch(
            3, company=self.company, category=category, is_active=True
        )
        value_keys = ["1", "2"]
        for p_idx, product in enumerate(products):
            for v_idx in range(2):
                variant = ProductVariantFactory(
                    product=product,
                    company=self.company,
                    is_active=True,
                    current_cogs=10000,
                    base_price=20000,
                    variant_values={value_keys[v_idx]: f"VAL{p_idx}{v_idx}"},
                )
                ProductVariantWarehouseFactory(
                    product_variant=variant,
                    warehouse=self.warehouse,
                    company=self.company,
                    physical_qty=5,
                )
                ProductVariantWarehouseFactory(
                    product_variant=variant,
                    warehouse=warehouse2,
                    company=self.company,
                    physical_qty=5,
                )

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get("/inventory-summary/")
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(ctx), 8)


class StockMovementAPITest(APITestCase):
    def setUp(self):
        from core.models import UserProfile

        self.user = User.objects.create_user(
            username="stockuser", password="password", is_staff=True
        )
        self.client.force_authenticate(user=self.user)
        self.company = CompanyFactory()
        UserProfile.objects.create(user=self.user, company=self.company)
        self.warehouse_a = WarehouseFactory(company=self.company)
        self.warehouse_b = WarehouseFactory(company=self.company)
        self.variant = ProductVariantFactory(company=self.company)

    def test_closing_report_validates_month_and_returns_tenant_rows(self) -> None:
        url = reverse("stock-movement-closing")
        for query in ({}, {"month": "2026-13"}, {"month": "2026-05", "warehouse": "invalid"}):
            with self.subTest(query=query):
                self.assertEqual(
                    self.client.get(url, query).status_code, status.HTTP_400_BAD_REQUEST
                )

        variant = ProductVariantFactory(product__company=self.company)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 5, 1, tzinfo=UTC)):
            ProductVariantWarehouseFactory(
                company=self.company,
                warehouse=self.warehouse_a,
                product_variant=variant,
                physical_qty=10,
            )
            StockMovementFactory(
                company=self.company,
                warehouse=self.warehouse_a,
                product_variant=variant,
                occurred_at=datetime(2026, 5, 1, tzinfo=UTC),
            )
        response = self.client.get(url, {"month": "2026-05", "warehouse": str(self.warehouse_a.pk)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            [
                {
                    "variant_id": str(variant.pk),
                    "sku_variant_code": variant.sku_variant_code,
                    "variant_name": variant.name,
                    "beginning_qty": 0,
                    "in_qty": 10,
                    "out_qty": 0,
                    "adj_qty": 0,
                    "after_qty": 10,
                }
            ],
        )

    def test_list_stock_movements(self):
        StockMovementFactory.create_batch(
            3,
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
        )
        response = self.client.get("/stock-movements/")
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(response.data["results"]), 3)

    def test_movement_type_returned_as_full_name(self):
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
            movement_type=StockMovement.MovementType.INBOUND,
        )
        response = self.client.get("/stock-movements/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["movement_type"], "INBOUND")

    def test_filter_by_warehouse(self):
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
        )
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_b,
        )
        response = self.client.get(f"/stock-movements/?warehouse={self.warehouse_a.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 1)

    def test_filter_by_cdate_after(self):
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
        )
        from datetime import timedelta

        tomorrow = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        response = self.client.get(f"/stock-movements/?cdate_after={tomorrow}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 0)

    def test_unauthenticated_denied(self):
        with patch.object(IsAuthenticatedPermission, "has_permission", _real_auth_has_permission):
            client = APIClient()
            response = client.get(reverse("stock-movement-list"))
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_filter_by_product_variant(self):
        other_variant = ProductVariantFactory(company=self.company)
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
        )
        StockMovementFactory(
            company=self.company,
            product_variant=other_variant,
            warehouse=self.warehouse_a,
        )
        response = self.client.get(
            reverse("stock-movement-list"),
            {"product_variant": self.variant.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["product_variant"], str(self.variant.id))

    def test_filter_by_movement_type(self):
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
            movement_type=StockMovement.MovementType.PURCHASE,
        )
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
            movement_type=StockMovement.MovementType.INBOUND,
        )

        # Filter by full name lookup
        response = self.client.get(
            reverse("stock-movement-list"),
            {"movement_type": "PURCHASE"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

        # Filter by short code directly
        response = self.client.get(
            reverse("stock-movement-list"),
            {"movement_type": "PUR"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)

    def test_filter_by_cdate_before(self):
        StockMovementFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.warehouse_a,
        )
        from datetime import timedelta

        tomorrow = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        response = self.client.get(
            reverse("stock-movement-list"),
            {"cdate_before": tomorrow},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data["results"]), 1)


class MarketplaceReconcileTest(APITestCase):
    """Tests for marketplace stock reconciliation from xlsx file upload."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.entity = BusinessEntityFactory(company=self.company)
        self.product = ProductFactory(
            category=self.category, company=self.company, business_entity=self.entity
        )
        self.variant = ProductVariantFactory(
            product=self.product,
            company=self.company,
            sku_variant_code="SKU-TEST-001",
            is_active=True,
        )
        self.service = InventoryService()
        self.user = User.objects.create_user(
            username="reconcile_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    @staticmethod
    def _make_xlsx(headers: list, data_rows: list[list]) -> io.BytesIO:
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(headers)
        for row in data_rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf

    # --- Parser tests ---

    def test_parse_marketplace_xlsx_shopee_format(self):
        """Row 1 = metadata, row 2 = headers, row 3+ = data."""
        rows = [
            ["Shopee Export Report", None, None],
            ["SKU Reference No.", "Current Stock", "Product Name"],
            ["SKU-001", "50", "Product A"],
            ["SKU-002", "30", "Product B"],
        ]
        buf = self._make_xlsx(rows[0], rows[1:])
        # first row is metadata with no matching headers, so header is row 2
        result = InventoryService.parse_marketplace_xlsx(buf)
        self.assertEqual(len(result), 2)
        self.assertEqual(
            result[0],
            {
                "sku": "SKU-001",
                "qty": 50,
                "file_product_name": "Product A",
                "file_variant_name": "",
            },
        )
        self.assertEqual(
            result[1],
            {
                "sku": "SKU-002",
                "qty": 30,
                "file_product_name": "Product B",
                "file_variant_name": "",
            },
        )

    def test_parse_marketplace_xlsx_simple_format(self):
        """Headers in row 1 = ["SKU", "Stock"]."""
        buf = self._make_xlsx(
            ["SKU", "Stock"],
            [["VAR-A", "10"], ["VAR-B", "20"]],
        )
        result = InventoryService.parse_marketplace_xlsx(buf)
        self.assertEqual(len(result), 2)
        self.assertEqual(
            result[0], {"sku": "VAR-A", "qty": 10, "file_product_name": "", "file_variant_name": ""}
        )
        self.assertEqual(
            result[1], {"sku": "VAR-B", "qty": 20, "file_product_name": "", "file_variant_name": ""}
        )

    def test_parse_marketplace_xlsx_no_valid_columns(self):
        """Unrecognized headers return []."""
        buf = self._make_xlsx(
            ["Product", "Price"],
            [["A", "100"], ["B", "200"]],
        )
        result = InventoryService.parse_marketplace_xlsx(buf)
        self.assertEqual(result, [])

    def test_parse_marketplace_xlsx_skips_empty_sku(self):
        """Rows with empty SKU are skipped."""
        buf = self._make_xlsx(
            ["SKU", "Stock"],
            [["VAR-A", "10"], ["", "20"], [None, "30"]],
        )
        result = InventoryService.parse_marketplace_xlsx(buf)
        self.assertEqual(len(result), 1)
        self.assertEqual(
            result[0], {"sku": "VAR-A", "qty": 10, "file_product_name": "", "file_variant_name": ""}
        )

    def test_parse_marketplace_xlsx_handles_float_qty(self):
        """Stock values that are floats are converted to int."""
        buf = self._make_xlsx(
            ["SKU", "Stock"],
            [["VAR-A", 10.0], ["VAR-B", 20.7]],
        )
        result = InventoryService.parse_marketplace_xlsx(buf)
        self.assertEqual(result[0]["qty"], 10)
        self.assertEqual(result[1]["qty"], 20)

    def test_parse_marketplace_xlsx_invalid_activepane(self):
        """Shopee xlsx with invalid activePane attribute is handled gracefully."""
        import zipfile

        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["SKU", "Stock"])
        ws.append(["SKU-001", "50"])
        ws.append(["SKU-002", "30"])

        buf = io.BytesIO()
        wb.save(buf)
        raw = buf.getvalue()

        corrupted = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(corrupted, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename.startswith("xl/worksheets/") and info.filename.endswith(".xml"):
                    data = data.replace(
                        b"</worksheet>",
                        b' activePane="invalid" rest of the junk</worksheet>',
                        1,
                    )
                zout.writestr(info, data)
        corrupted.seek(0)

        result = InventoryService.parse_marketplace_xlsx(corrupted)
        self.assertEqual(len(result), 2)
        self.assertEqual(
            result[0],
            {"sku": "SKU-001", "qty": 50, "file_product_name": "", "file_variant_name": ""},
        )
        self.assertEqual(
            result[1],
            {"sku": "SKU-002", "qty": 30, "file_product_name": "", "file_variant_name": ""},
        )

    def test_parse_marketplace_xlsx_skips_non_numeric_qty(self):
        """Rows with a non-numeric stock cell are skipped gracefully."""
        buf = self._make_xlsx(
            ["SKU", "Stock"],
            [["VAR-A", "abc"], ["VAR-B", "10"]],
        )
        result = InventoryService.parse_marketplace_xlsx(buf)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["qty"], 10)

    # --- Service tests ---

    def test_reconcile_same_stock_skipped(self):
        """Variant where stock matches current is skipped, no StockMovement."""
        ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=50,
        )
        rows = [{"sku": "SKU-TEST-001", "qty": 50}]
        result = self.service.reconcile_marketplace_stock(
            rows=rows,
            warehouse_id=str(self.warehouse.id),
            company_id=str(self.company.id),
            marketplace_name="Shopee",
        )
        self.assertEqual(result["summary"]["skipped"], 1)
        self.assertEqual(result["summary"]["reconciled"], 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(result["skipped"][0]["product_name"], "Test Product")
        self.assertEqual(result["skipped"][0]["variant_name"], "Test Product Variant")

    def test_reconcile_different_stock_creates_movement(self):
        """Variant where stock differs creates a MARKETPLACE_SYNC movement."""
        ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=50,
        )
        rows = [{"sku": "SKU-TEST-001", "qty": 80}]
        result = self.service.reconcile_marketplace_stock(
            rows=rows,
            warehouse_id=str(self.warehouse.id),
            company_id=str(self.company.id),
            marketplace_name="Shopee",
        )
        self.assertEqual(result["summary"]["reconciled"], 1)
        self.assertEqual(result["summary"]["skipped"], 0)
        movement = StockMovement.objects.last()
        self.assertIsNotNone(movement)
        self.assertEqual(movement.movement_type, StockMovement.MovementType.MARKETPLACE_SYNC)
        self.assertEqual(movement.balance_before, 50)
        self.assertEqual(movement.balance_after, 80)
        self.assertEqual(movement.quantity, 30)
        self.assertEqual(result["reconciled"][0]["product_name"], "Test Product")
        self.assertEqual(result["reconciled"][0]["variant_name"], "Test Product Variant")

    def test_reconcile_not_found_sku(self):
        """SKU not matching any variant appears in not_found."""
        rows = [{"sku": "SKU-NONEXIST", "qty": 10}]
        result = self.service.reconcile_marketplace_stock(
            rows=rows,
            warehouse_id=str(self.warehouse.id),
            company_id=str(self.company.id),
            marketplace_name="Shopee",
        )
        self.assertEqual(result["summary"]["not_found"], 1)
        self.assertEqual(
            result["not_found"],
            [{"sku": "SKU-NONEXIST", "file_product_name": "", "file_variant_name": ""}],
        )

    def test_reconcile_dry_run(self):
        """dry_run=True returns reconciled list but creates no StockMovement."""
        ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=50,
        )
        rows = [{"sku": "SKU-TEST-001", "qty": 100}]
        result = self.service.reconcile_marketplace_stock(
            rows=rows,
            warehouse_id=str(self.warehouse.id),
            company_id=str(self.company.id),
            marketplace_name="Shopee",
            dry_run=True,
        )
        self.assertEqual(result["summary"]["reconciled"], 1)
        self.assertTrue(result["dry_run"])
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_reconcile_creates_new_pvw(self):
        """Variant with no PVW gets one created during reconciliation."""
        rows = [{"sku": "SKU-TEST-001", "qty": 25}]
        result = self.service.reconcile_marketplace_stock(
            rows=rows,
            warehouse_id=str(self.warehouse.id),
            company_id=str(self.company.id),
            marketplace_name="Tokopedia",
        )
        self.assertEqual(result["summary"]["reconciled"], 1)
        pvw = ProductVariantWarehouse.objects.get(
            product_variant=self.variant,
            warehouse=self.warehouse,
        )
        self.assertEqual(pvw.physical_qty, 25)

    def test_reconcile_empty_rows(self):
        """Empty rows returns empty summary."""
        result = self.service.reconcile_marketplace_stock(
            rows=[],
            warehouse_id=str(self.warehouse.id),
            company_id=str(self.company.id),
            marketplace_name="Shopee",
        )
        self.assertEqual(result["summary"]["total"], 0)

    # --- Endpoint tests ---

    def test_reconcile_endpoint_no_file(self):
        """POST without file returns 400."""
        response = self.client.post(
            "/inventory/marketplace_reconcile/",
            {"warehouse_id": str(self.warehouse.id)},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.data)

    def test_reconcile_endpoint_no_warehouse(self):
        """POST without warehouse_id returns 400."""
        buf = self._make_xlsx(["SKU", "Stock"], [["A", "10"]])
        response = self.client.post(
            "/inventory/marketplace_reconcile/",
            {"file": buf},
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.data)

    def test_reconcile_endpoint_success(self):
        """POST with valid file and warehouse reconciles stock."""
        ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=50,
        )
        buf = self._make_xlsx(
            ["SKU", "Stock"],
            [["SKU-TEST-001", "75"]],
        )
        response = self.client.post(
            "/inventory/marketplace_reconcile/",
            {
                "file": buf,
                "warehouse_id": str(self.warehouse.id),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["summary"]["reconciled"], 1)
        self.assertEqual(response.data["reconciled"][0]["before"], 50)
        self.assertEqual(response.data["reconciled"][0]["after"], 75)

    def test_reconcile_endpoint_dry_run(self):
        """POST with dry_run=true does not create StockMovement."""
        ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=50,
        )
        buf = self._make_xlsx(
            ["SKU", "Stock"],
            [["SKU-TEST-001", "100"]],
        )
        response = self.client.post(
            "/inventory/marketplace_reconcile/",
            {
                "file": buf,
                "warehouse_id": str(self.warehouse.id),
                "dry_run": "true",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["dry_run"])
        self.assertEqual(StockMovement.objects.count(), 0)

    # --- Sales channel and ownership tests ---

    def _post_reconcile(self, qty: str = "75", **fields: object) -> Response:
        payload = {
            "file": self._make_xlsx(["SKU", "Stock"], [["SKU-TEST-001", qty]]),
            "warehouse_id": str(self.warehouse.id),
            **fields,
        }
        return self.client.post("/inventory/marketplace_reconcile/", payload, format="multipart")

    def _stocked_variant(self) -> ProductVariantWarehouse:
        return ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=50,
        )

    def _assert_nothing_written(self, stock: ProductVariantWarehouse) -> None:
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 50)
        self.assertEqual(ProductVariantWarehouse.objects.count(), 1)
        self.assertEqual(StockMovement.objects.count(), 0)

    def _assert_movement_noted(self, label: str) -> None:
        note = f"Marketplace reconciliation: {label}"
        self.assertTrue(StockMovement.objects.filter(note=note).exists())

    def test_channel_preview_matches_apply_and_writes_nothing(self):
        stock = self._stocked_variant()
        channel = str(
            MarketplaceConnectionFactory(company=self.company, business_entity=self.entity).id
        )

        preview = self._post_reconcile(channel=channel, dry_run="true")

        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.data["summary"]["reconciled"], 1)
        self._assert_nothing_written(stock)

        applied = self._post_reconcile(channel=channel)

        self.assertEqual(applied.status_code, 200)
        self.assertEqual(applied.data, {**preview.data, "dry_run": False})

    def test_reconcile_note_names_the_selected_channel(self):
        stock = self._stocked_variant()
        cases = [("Brand A Official", "Brand A Official", "75"), ("", "TikTok Shop", "90")]
        for display_name, label, qty in cases:
            with self.subTest(display_name=display_name):
                channel = MarketplaceConnectionFactory(
                    company=self.company,
                    platform="TIKTOK",
                    display_name=display_name,
                    business_entity=self.entity,
                )
                response = self._post_reconcile(qty, channel=str(channel.id))

                self.assertEqual(response.status_code, 200)
                stock.refresh_from_db()
                self.assertEqual(stock.physical_qty, int(qty))
                self._assert_movement_noted(label)

    def test_channel_the_company_does_not_own_is_not_found(self):
        stock = self._stocked_variant()
        foreign = MarketplaceConnectionFactory(company=CompanyFactory())
        for channel_id in (str(foreign.id), generate_ulid(), "not-a-channel"):
            for dry_run in ("true", "false"):
                with self.subTest(channel_id=channel_id, dry_run=dry_run):
                    response = self._post_reconcile(channel=channel_id, dry_run=dry_run)

                    self.assertEqual(response.status_code, 404)
                    self._assert_nothing_written(stock)

    def test_warehouse_the_company_does_not_own_is_not_found(self):
        foreign = WarehouseFactory(company=CompanyFactory())
        channel = MarketplaceConnectionFactory(company=self.company)
        for warehouse_id in (str(foreign.id), generate_ulid(), "not-a-warehouse"):
            for fields in ({}, {"channel": str(channel.id)}):
                with self.subTest(warehouse_id=warehouse_id, fields=fields):
                    response = self._post_reconcile(warehouse_id=warehouse_id, **fields)

                    self.assertEqual(response.status_code, 404)
                    self.assertFalse(ProductVariantWarehouse.objects.exists())
                    self.assertFalse(StockMovement.objects.exists())

    def test_oversized_workbook_is_rejected(self):
        stock = self._stocked_variant()
        for limit in ("MAX_UPLOAD_BYTES", "MAX_EXPANDED_BYTES"):
            with self.subTest(limit=limit):
                with patch(f"apps.finance.services.openings_upload_service.{limit}", 1):
                    response = self._post_reconcile()

                self.assertEqual(response.status_code, 400)
                self.assertIn("exceeds", response.data["error"])
                self._assert_nothing_written(stock)

    def test_stock_quantity_outside_the_supported_range_is_rejected(self):
        stock = self._stocked_variant()
        for qty in ("-1", "2147483648", "Infinity", "-Infinity", "1e999999999"):
            with self.subTest(qty=qty):
                response = self._post_reconcile(qty)

                self.assertEqual(response.status_code, 400)
                self.assertIn("SKU-TEST-001", response.data["error"])
                self._assert_nothing_written(stock)

    def test_zero_stock_quantity_is_accepted(self):
        stock = self._stocked_variant()

        response = self._post_reconcile("0")

        self.assertEqual(response.status_code, 200)
        stock.refresh_from_db()
        self.assertEqual(stock.physical_qty, 0)


class QCPPhase7Test(APITestCase):
    """Tests for QCP Phase 7 — variant last price tracking and variant_values."""

    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(category=self.category, company=self.company)
        self.product_variant = ProductVariantFactory(product=self.product)
        self.user = User.objects.create_user(
            username="qcp7_inv_user", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_po_detail_serializer_includes_variant_values(self):
        from apps.purchasing.tests.factories import PurchaseOrderDetailFactory

        self.product_variant.variant_values = {"color": "Red", "size": "M"}
        self.product_variant.save()
        po = PurchaseOrderFactory(warehouse=self.warehouse, company=self.company)
        PurchaseOrderDetailFactory(
            purchase_order=po,
            product_variant=self.product_variant,
        )
        response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["order_details"][0]["variant_values"],
            {"color": "Red", "size": "M"},
        )

    def test_supplier_link_populated_on_detail_creation(self):
        from apps.purchasing.tests.factories import (
            ProductSupplierFactory,
            SupplierFactory,
        )

        supplier = SupplierFactory(company=self.company)
        ProductSupplierFactory(
            product=self.product,
            supplier=supplier,
            company=self.company,
            supplier_link="https://supplier.com/item",
        )
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            supplier=supplier,
            status="DRAFT",
        )
        response = self.client.patch(
            f"/purchase-order/{po.id}/",
            {
                "order_details": [
                    {
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": 10,
                        "unit_price_foreign": 15.00,
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        detail_response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            detail_response.data["order_details"][0]["product_supplier_link"],
            "https://supplier.com/item",
        )

    def test_supplier_link_prefers_po_supplier(self):
        from apps.purchasing.tests.factories import (
            ProductSupplierFactory,
            SupplierFactory,
        )

        supplier_a = SupplierFactory(company=self.company)
        supplier_b = SupplierFactory(company=self.company)
        ProductSupplierFactory(
            product=self.product,
            supplier=supplier_a,
            company=self.company,
            supplier_link="https://po-supplier.com",
        )
        ProductSupplierFactory(
            product=self.product,
            supplier=supplier_b,
            company=self.company,
            supplier_link="https://other.com",
        )
        po = PurchaseOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            supplier=supplier_a,
            status="DRAFT",
        )
        response = self.client.patch(
            f"/purchase-order/{po.id}/",
            {
                "order_details": [
                    {
                        "product_variant_id": str(self.product_variant.id),
                        "ordered_qty": 10,
                        "unit_price_foreign": 15.00,
                    }
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        from apps.purchasing.models import PurchaseOrderDetail

        detail = PurchaseOrderDetail.objects.filter(purchase_order=po).first()
        self.assertIsNotNone(detail)
        self.assertEqual(detail.supplier_link, "https://po-supplier.com")
        detail_response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(
            detail_response.data["order_details"][0]["product_supplier_link"],
            "https://po-supplier.com",
        )


class PODetailDimensionPhotoTest(APITestCase):
    def setUp(self):
        from core.models import UserProfile

        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.category = CategoryFactory(company=self.company)
        self.product = ProductFactory(
            category=self.category, company=self.company, dim1_key="Warna"
        )
        self.variant = ProductVariantFactory(
            product=self.product,
            company=self.company,
            variant_values={"Warna": "White"},
        )
        self.user = User.objects.create_user(
            username="po_dim_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_po_detail_returns_dimension_image_url_when_variant_has_matching_dim_value(self):
        from apps.purchasing.tests.factories import PurchaseOrderDetailFactory

        po = PurchaseOrderFactory(warehouse=self.warehouse, company=self.company)
        PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.variant, company=self.company
        )
        ProductDimensionImageFactory(product=self.product, dim_key="Warna", dim_value="White")

        response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(response.status_code, 200)
        detail_data = response.data["order_details"][0]
        self.assertIn("product_photo_url", detail_data)
        self.assertIsNotNone(detail_data["product_photo_url"])
        self.assertIn("dimension_images", detail_data["product_photo_url"])

    def test_po_detail_falls_back_to_variant_photo_when_no_dimension_image(self):
        from django.core.files.base import ContentFile

        from apps.purchasing.tests.factories import PurchaseOrderDetailFactory

        self.variant.photo.save("variant.jpg", ContentFile(b"variant_img"), save=True)

        po = PurchaseOrderFactory(warehouse=self.warehouse, company=self.company)
        PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.variant, company=self.company
        )

        response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(response.status_code, 200)
        detail_data = response.data["order_details"][0]
        self.assertIsNotNone(detail_data["product_photo_url"])
        self.assertIn("variants/photos/", detail_data["product_photo_url"])

    def test_po_detail_returns_product_dim1_key_field(self):
        from apps.purchasing.tests.factories import PurchaseOrderDetailFactory

        po = PurchaseOrderFactory(warehouse=self.warehouse, company=self.company)
        PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=self.variant, company=self.company
        )

        response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(response.status_code, 200)
        detail_data = response.data["order_details"][0]
        self.assertIn("product_dim1_key", detail_data)
        self.assertEqual(detail_data["product_dim1_key"], "Warna")

    def test_po_detail_product_dim1_key_is_none_for_product_without_dim1_key(self):
        from apps.purchasing.tests.factories import PurchaseOrderDetailFactory

        product_no_dim = ProductFactory(category=self.category, company=self.company, dim1_key="")
        variant_no_dim = ProductVariantFactory(
            product=product_no_dim, company=self.company, variant_values={}
        )
        po = PurchaseOrderFactory(warehouse=self.warehouse, company=self.company)
        PurchaseOrderDetailFactory(
            purchase_order=po, product_variant=variant_no_dim, company=self.company
        )

        response = self.client.get(f"/purchase-order/{po.id}/", format="json")
        self.assertEqual(response.status_code, 200)
        detail_data = response.data["order_details"][0]
        self.assertIsNone(detail_data["product_dim1_key"])


class StockAdjustmentDateAPITest(APITestCase):
    moment = "2026-03-10T12:00:00+07:00"

    def setUp(self) -> None:
        self.company = CompanyFactory()
        user = UserFactory(is_staff=True)
        UserProfileFactory(user=user, company=self.company, role="admin")
        self.client.force_authenticate(user=user)
        self.owner = BusinessEntityFactory(company=self.company)
        self.variant = ProductVariantFactory(
            company=self.company, product__company=self.company, product__business_entity=self.owner
        )
        self.stock = ProductVariantWarehouseFactory(
            product_variant=self.variant, warehouse__company=self.company, physical_qty=5
        )

    def adjustment(self, **fields: object) -> dict[str, object]:
        return {
            "variant_id": str(self.variant.id),
            "warehouse_id": str(self.stock.warehouse_id),
            "type": "add",
            "qty": 1,
            **fields,
        }

    def post(self, endpoint: str, **fields: object) -> Response:
        if endpoint == "adjust-costed":
            fields.setdefault("unit_cost", "10.00")
        body = self.adjustment(**fields)
        return self.client.post(
            f"/inventory/{endpoint}/", body if endpoint == "adjust" else [body], format="json"
        )

    def close(self, moment: datetime, entity: BusinessEntity | None = None) -> None:
        PeriodCloseFactory(
            company=self.company,
            business_entity=entity or self.owner,
            period=period_for(self.company, moment),
            is_opening=False,
        )

    def assert_nothing_written(self) -> None:
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.physical_qty, 5)
        self.assertFalse(StockMovement.objects.exists())
        self.assertFalse(ProductCogs.objects.exists())

    def test_malformed_or_negative_quantity_is_rejected_and_nothing_written(self) -> None:
        for endpoint in ("adjust", "bulk_update"):
            for qty in ("many", -1):
                with self.subTest(endpoint=endpoint, qty=qty):
                    response = self.post(endpoint, qty=qty)
                    self.assertEqual(response.status_code, 400, response.data)
        self.assert_nothing_written()

    def test_each_item_in_a_batch_keeps_its_own_date(self) -> None:
        other = ProductVariantWarehouseFactory(
            product_variant=ProductVariantFactory(
                company=self.company,
                product__company=self.company,
                product__business_entity=self.owner,
            ),
            warehouse=self.stock.warehouse,
        )
        later = "2026-04-05T09:00:00+07:00"

        response = self.client.post(
            "/inventory/bulk_update/",
            [
                self.adjustment(occurred_at=self.moment),
                self.adjustment(variant_id=str(other.product_variant.id), occurred_at=later),
            ],
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            {
                str(variant_id): occurred_at
                for variant_id, occurred_at in StockMovement.objects.values_list(
                    "product_variant_id", "occurred_at"
                )
            },
            {
                str(self.variant.id): datetime.fromisoformat(self.moment),
                str(other.product_variant.id): datetime.fromisoformat(later),
            },
        )

    def test_owned_and_unowned_layers_answer_to_any_entitys_closed_month(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        layers = [
            ProductCogsFactory(
                company=self.company,
                product_variant=self.variant,
                warehouse=self.stock.warehouse,
                buying_entity=owner,
                transaction_date=received,
                original_qty=quantity,
                remaining_qty=quantity,
            )
            for owner, received, quantity in (
                (self.owner, date(2026, 1, 1), 1),
                (None, date(2026, 2, 1), 10),
            )
        ]
        self.close(datetime.fromisoformat(self.moment), other)

        response = self.client.post(
            "/inventory/adjust-costed/",
            [self.adjustment(type="min", qty=3, reason="adjustment", occurred_at=self.moment)],
            format="json",
        )

        self.assertEqual(response.status_code, 409, response.data)
        for layer in layers:
            layer.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual([layer.remaining_qty for layer in layers], [1, 10])
        self.assertEqual(self.stock.physical_qty, 5)
        self.assertFalse(StockMovement.objects.exists())

    def test_past_dated_adjustments_count_in_that_month(self) -> None:
        for endpoint in ("adjust", "bulk_update", "adjust-costed"):
            with self.subTest(endpoint=endpoint):
                response = self.post(endpoint, occurred_at=self.moment)
                self.assertEqual(response.status_code, 200, response.data)

        self.assertEqual(
            set(StockMovement.objects.values_list("occurred_at", flat=True)),
            {datetime.fromisoformat(self.moment)},
        )
        report = self.client.get(reverse("stock-movement-closing"), {"month": "2026-03"})
        self.assertEqual([row["adj_qty"] for row in report.data], [3])

    def test_future_and_naive_dates_are_rejected(self) -> None:
        for endpoint in ("adjust", "bulk_update", "adjust-costed"):
            for occurred_at in ("2999-01-01T00:00:00+07:00", "2026-03-10T12:00:00"):
                with self.subTest(endpoint=endpoint, occurred_at=occurred_at):
                    response = self.post(endpoint, occurred_at=occurred_at)
                    self.assertEqual(response.status_code, 400, response.data)
        self.assert_nothing_written()

    def test_closed_month_refuses_dated_and_undated_adjustments(self) -> None:
        self.close(datetime.fromisoformat(self.moment))
        self.close(timezone.now())
        for endpoint in ("adjust", "bulk_update", "adjust-costed"):
            for fields in ({"occurred_at": self.moment}, {}):
                with self.subTest(endpoint=endpoint, fields=fields):
                    response = self.post(endpoint, **fields)
                    self.assertEqual(response.status_code, 409, response.data)
                    self.assertEqual(response.data["code"], "period_closed")
        self.assert_nothing_written()

    def test_product_without_an_owner_uses_the_only_active_entity(self) -> None:
        self.variant.product.business_entity = None
        self.variant.product.save(update_fields=["business_entity"])
        self.close(datetime.fromisoformat(self.moment))

        response = self.post("adjust", occurred_at=self.moment)

        self.assertEqual(response.status_code, 409, response.data)
        self.assert_nothing_written()

    def test_one_item_in_a_closed_month_refuses_the_whole_batch(self) -> None:
        self.close(datetime.fromisoformat(self.moment))
        for endpoint, extra in (("bulk_update", {}), ("adjust-costed", {"unit_cost": "10.00"})):
            with self.subTest(endpoint=endpoint):
                response = self.client.post(
                    f"/inventory/{endpoint}/",
                    [
                        self.adjustment(occurred_at="2026-04-10T12:00:00+07:00", **extra),
                        self.adjustment(occurred_at=self.moment, **extra),
                    ],
                    format="json",
                )
                self.assertEqual(response.status_code, 409, response.data)
        self.assert_nothing_written()

    def test_backdated_adjustment_and_endorsement_share_a_month_in_costs_and_earnings(
        self,
    ) -> None:
        PeriodCloseFactory(company=self.company, business_entity=self.owner, period="2025-12")
        increase = self.post("adjust-costed", qty=3, occurred_at=self.moment)
        endorsement = self.client.post(
            "/inventory/adjust-costed/",
            [self.adjustment(type="min", qty=2, reason="endorse", occurred_at=self.moment)],
            format="json",
        )
        self.assertEqual(increase.status_code, 200, increase.data)
        self.assertEqual(endorsement.status_code, 200, endorsement.data)

        params = {"scope": f"entity:{self.owner.id}", "period": "2026-03"}
        statement = self.client.get("/finance/reports/income-statement/", params)
        position = self.client.get("/finance/reports/financial-position/", params)

        cogs = next(line["amount"] for line in statement.data["lines"] if line["key"] == "cogs")
        earnings = next(
            line["amount"]
            for line in position.data["liabilities_equity"]
            if line["key"] == "retained_earnings"
        )
        self.assertEqual(cogs, "20")
        # 30 gained by the adjustment, less the 20 endorsed.
        self.assertEqual(earnings, "10")

    def test_occurred_at_leaves_the_received_date_alone(self) -> None:
        ProductCogsFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.stock.warehouse,
            buying_entity=self.owner,
            transaction_date=date(2026, 2, 1),
        )

        response = self.post("adjust-costed", received_date="2026-01-15", occurred_at=self.moment)

        self.assertEqual(response.status_code, 200, response.data)
        layer = ProductCogs.objects.get(is_manually_costed=True)
        self.assertEqual(layer.transaction_date, date(2026, 1, 15))

    def test_default_layer_date_is_the_adjustment_date_in_company_time(self) -> None:
        response = self.post("adjust-costed", occurred_at="2026-03-10T01:00:00+07:00")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(ProductCogs.objects.get().transaction_date, date(2026, 3, 10))

    def unown_product(self) -> BusinessEntity:
        """Leave the product ownerless among two active entities; return the second one."""
        self.variant.product.business_entity = None
        self.variant.product.save(update_fields=["business_entity"])
        return BusinessEntityFactory(company=self.company)

    def test_unowned_stock_answers_to_any_entitys_closed_month(self) -> None:
        other = self.unown_product()
        self.close(datetime.fromisoformat(self.moment), other)
        for endpoint in ("adjust", "bulk_update"):
            with self.subTest(endpoint=endpoint):
                response = self.post(endpoint, occurred_at=self.moment)
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["code"], "period_closed")
        self.assert_nothing_written()

    def test_reducing_unowned_layers_answers_to_any_entitys_closed_month(self) -> None:
        other = BusinessEntityFactory(company=self.company)
        layer = ProductCogsFactory(
            company=self.company,
            product_variant=self.variant,
            warehouse=self.stock.warehouse,
            buying_entity=None,
        )
        self.close(datetime.fromisoformat(self.moment), other)

        response = self.client.post(
            "/inventory/adjust-costed/",
            [self.adjustment(type="min", reason="adjustment", occurred_at=self.moment)],
            format="json",
        )

        self.assertEqual(response.status_code, 409, response.data)
        layer.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual((layer.remaining_qty, self.stock.physical_qty), (50, 5))
        self.assertFalse(StockMovement.objects.exists())

    def test_an_owned_item_does_not_hide_an_unowned_one_in_the_same_batch(self) -> None:
        owned = ProductVariantWarehouseFactory(
            product_variant=ProductVariantFactory(
                company=self.company,
                product__company=self.company,
                product__business_entity=self.owner,
            ),
            warehouse=self.stock.warehouse,
            physical_qty=5,
        )
        other = self.unown_product()
        self.close(datetime.fromisoformat(self.moment), other)
        items = [
            self.adjustment(occurred_at=self.moment),
            self.adjustment(variant_id=str(owned.product_variant.id), occurred_at=self.moment),
        ]
        for batch in (items, items[::-1]):
            with self.subTest(first=batch[0]["variant_id"]):
                response = self.client.post("/inventory/bulk_update/", batch, format="json")
                self.assertEqual(response.status_code, 409, response.data)
        owned.refresh_from_db()
        self.assertEqual(owned.physical_qty, 5)
        self.assert_nothing_written()
