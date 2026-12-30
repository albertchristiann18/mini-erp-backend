import datetime as dt
from decimal import Decimal
from typing import Any

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIClient, APITestCase

from apps.catalog.tests.factories import ProductFactory, ProductVariantFactory
from apps.finance.models import AccountsReceivable, IntercompanyFifoPosting, RecapTransaction
from apps.finance.services.period_service import period_for
from apps.finance.tests.factories import CashAccountFactory, PeriodCloseFactory
from apps.inventory.models import StockMovement, StockValueEntry
from apps.inventory.tests.factories import ProductCogsFactory, ProductVariantWarehouseFactory
from apps.marketplace.models import BusinessEntity
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from apps.sales.models import SalesOrder, SalesOrderItem, SalesReturn
from apps.sales.selectors import filter_by_platform
from apps.sales.serializers import SalesReturnCreateSerializer
from apps.sales.services.sales_service import SalesOrderService
from apps.sales.tests.factories import (
    SalesOrderFactory,
    SalesOrderItemFactory,
    SalesReturnFactory,
    SalesReturnItemFactory,
)
from core.factories import CompanyFactory, UserProfileFactory, WarehouseFactory
from core.utils import generate_ulid


class SalesOrderAPITest(APITestCase):
    def setUp(self):
        from core.models import UserProfile

        self.client = APIClient()
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, platform="MANUAL"
        )
        self.product = ProductFactory(company=self.company, business_entity=self.entity)
        self.product_variant = ProductVariantFactory(product=self.product, company=self.company)
        self.pvw = ProductVariantWarehouseFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=100,
        )
        # Create COGS layer for confirm tests
        self.cogs = ProductCogsFactory(
            product_variant=self.product_variant,
            warehouse=self.warehouse,
            company=self.company,
            original_qty=100,
            remaining_qty=100,
            cogs_amount=50000,
        )
        self.user = User.objects.create_user(
            username="sales_api_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_create_sales_order(self):
        payload = {
            "warehouse_id": str(self.warehouse.id),
            "company_id": str(self.company.id),
            "order_date": timezone.now().isoformat(),
            "customer_name": "Test Customer",
            "marketplace_order_number": "WA-001",
            "items": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "quantity": 2,
                    "selling_price": 100000,
                    "discount_amount": 0,
                    "commission_fee": 5000,
                    "service_fee": 3000,
                }
            ],
        }
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["sales_channel"], str(self.channel.id))
        self.assertEqual(SalesOrder.objects.count(), 1)
        self.assertEqual(SalesOrderItem.objects.count(), 1)

    def test_manual_orders_split_and_validate_atomically(self):
        entity = BusinessEntityFactory(company=self.company)
        channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=entity, platform="MANUAL", display_name="Second"
        )
        product = ProductFactory(company=self.company, business_entity=entity)
        variant = ProductVariantFactory(product=product, company=self.company)
        payload = {
            "warehouse_id": str(self.warehouse.id),
            "order_date": timezone.now().isoformat(),
            "marketplace_order_number": "WA-SPLIT",
            "items": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "quantity": 1,
                    "selling_price": 100,
                },
                {"product_variant_id": str(variant.id), "quantity": 2, "selling_price": 200},
            ],
        }
        payload["shipping_fee"] = 1
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("shipping_fee", response.data)
        self.assertEqual(SalesOrder.objects.count(), 0)
        payload["shipping_fee"] = 0
        payload["sales_channel_id"] = str(MarketplaceConnectionFactory(platform="MANUAL").id)
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("sales_channel_id", response.data)
        self.assertEqual(SalesOrder.objects.count(), 0)
        del payload["sales_channel_id"]
        other = ProductVariantFactory()
        payload["items"][1]["product_variant_id"] = str(other.id)
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("items", response.data)
        self.assertEqual(SalesOrder.objects.count(), 0)
        payload["items"][1]["product_variant_id"] = str(variant.id)
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data["orders"]), 2)
        self.assertEqual(
            {Decimal(order["subtotal"]) for order in response.data["orders"]},
            {Decimal("100"), Decimal("400")},
        )
        self.assertEqual(
            {order["sales_channel"] for order in response.data["orders"]},
            {str(self.channel.id), str(channel.id)},
        )
        self.assertEqual(
            set(SalesOrder.objects.values_list("sales_channel_id", flat=True)),
            {self.channel.id, channel.id},
        )
        self.assertEqual(
            list(SalesOrder.objects.values_list("marketplace_order_number", flat=True)),
            ["WA-SPLIT", "WA-SPLIT"],
        )
        self.assertEqual(
            set(SalesOrderItem.objects.values_list("business_entity_id", flat=True)),
            {self.entity.id, entity.id},
        )

    def _order_payload(self, **fields: str) -> dict[str, Any]:
        return {
            "warehouse_id": str(self.warehouse.id),
            "order_date": timezone.now().isoformat(),
            "items": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "quantity": 1,
                    "selling_price": 100,
                }
            ],
            **fields,
        }

    def _existing_sale(self, **fields: object) -> SalesOrder:
        order = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            sales_channel=self.channel,
            marketplace_order_number="WA-TAKEN",
            **fields,
        )
        order.refresh_from_db()  # the DB trigger assigns the SO number
        return order

    def _assert_duplicate_of(self, response: Response, order: SalesOrder) -> None:
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            response.json(),
            {
                "code": "duplicate_order_number",
                "order_id": str(order.pk),
                "order_number": order.order_number,
            },
        )

    def test_hand_typed_sale_without_an_order_number_is_refused(self) -> None:
        for fields in ({}, {"marketplace_order_number": "   "}):
            with self.subTest(fields=fields):
                response = self.client.post(
                    "/sales-orders/", self._order_payload(**fields), format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("marketplace_order_number", response.data)
        self.assertFalse(SalesOrder.objects.exists())

    def test_order_number_is_saved_trimmed_beside_the_generated_so_number(self) -> None:
        response = self.client.post(
            "/sales-orders/",
            self._order_payload(marketplace_order_number="  WA-TRIM  "),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = SalesOrder.objects.get()
        self.assertEqual(order.marketplace_order_number, "WA-TRIM")
        self.assertTrue(order.order_number)
        self.assertNotEqual(order.order_number, "WA-TRIM")

    def test_hand_typed_sale_cannot_set_a_marketplace_order_id(self) -> None:
        response = self.client.post(
            "/sales-orders/",
            self._order_payload(marketplace_order_number="WA-ID", marketplace_order_id="ID-1"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("marketplace_order_id", response.data)
        self.assertFalse(SalesOrder.objects.exists())

    def test_order_number_already_used_in_the_channel_is_a_conflict(self) -> None:
        existing = self._existing_sale()
        for number in ("WA-TAKEN", "  WA-TAKEN  "):
            with self.subTest(number=number):
                response = self.client.post(
                    "/sales-orders/",
                    self._order_payload(marketplace_order_number=number),
                    format="json",
                )
                self._assert_duplicate_of(response, existing)
        self.assertEqual(SalesOrder.objects.count(), 1)

    def test_cancelled_sale_keeps_its_order_number_taken(self) -> None:
        existing = self._existing_sale(status=SalesOrder.OrderStatus.CANCELLED)
        response = self.client.post(
            "/sales-orders/",
            self._order_payload(marketplace_order_number="WA-TAKEN"),
            format="json",
        )
        self._assert_duplicate_of(response, existing)

    def test_order_number_used_in_another_channel_is_accepted(self) -> None:
        SalesOrderFactory(company=self.company, marketplace_order_number="WA-TAKEN")
        response = self.client.post(
            "/sales-orders/",
            self._order_payload(marketplace_order_number="WA-TAKEN"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_split_order_clashing_on_one_entity_saves_nothing(self) -> None:
        entity = BusinessEntityFactory(company=self.company)
        channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=entity, platform="MANUAL", display_name="Second"
        )
        product = ProductFactory(company=self.company, business_entity=entity)
        variant = ProductVariantFactory(product=product, company=self.company)
        existing = SalesOrderFactory(
            company=self.company, sales_channel=channel, marketplace_order_number="WA-TAKEN"
        )
        existing.refresh_from_db()
        payload = self._order_payload(marketplace_order_number="WA-TAKEN")
        payload["items"].append(
            {"product_variant_id": str(variant.id), "quantity": 1, "selling_price": 200}
        )
        response = self.client.post("/sales-orders/", payload, format="json")
        self._assert_duplicate_of(response, existing)
        self.assertEqual(SalesOrder.objects.count(), 1)

    def test_record_manual_payment_and_retry(self):
        paid_at = timezone.now() - dt.timedelta(minutes=1)
        order = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            sales_channel=self.channel,
            status="DELIVERED",
            confirmed_date=paid_at - dt.timedelta(days=1),
            net_revenue=100,
        )
        SalesOrderItemFactory(
            sales_order=order, product_variant=self.product_variant, business_entity=self.entity
        )
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        payload = {"cash_account_id": str(account.id), "paid_at": paid_at.isoformat()}
        url = f"/sales-orders/{order.pk}/record-payment/"
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.status, "COMPLETED")
        self.assertEqual(order.completed_date, paid_at)
        self.assertEqual(AccountsReceivable.objects.get(sales_order=order).status, "SETTLED")
        self.assertEqual(RecapTransaction.objects.get(cash_account=account).amount, Decimal("100"))
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(RecapTransaction.objects.filter(cash_account=account).count(), 1)
        self.assertEqual(AccountsReceivable.objects.filter(sales_order=order).count(), 1)

    def test_manual_payment_authorization_validation_and_closed_period(self):
        paid_at = timezone.now() - dt.timedelta(minutes=1)
        order = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            sales_channel=self.channel,
            status="DELIVERED",
            confirmed_date=paid_at - dt.timedelta(days=1),
            net_revenue=100,
        )
        SalesOrderItemFactory(
            sales_order=order, product_variant=self.product_variant, business_entity=self.entity
        )
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        payload = {"cash_account_id": str(account.id), "paid_at": paid_at.isoformat()}
        url = f"/sales-orders/{order.pk}/record-payment/"
        self.user.profile.role = "viewer"
        self.user.profile.save()
        self.assertEqual(
            self.client.post(url, payload, format="json").status_code, status.HTTP_403_FORBIDDEN
        )
        self.user.is_staff = False
        self.user.save()
        self.assertEqual(
            self.client.post(url, payload, format="json").status_code, status.HTTP_403_FORBIDDEN
        )
        self.user.profile.role = "admin"
        self.user.profile.save()
        self.user.is_staff = True
        self.user.save()
        payload["cash_account_id"] = str(CashAccountFactory().id)
        self.assertEqual(
            self.client.post(url, payload, format="json").status_code, status.HTTP_404_NOT_FOUND
        )
        self.assertEqual(
            self.client.patch(
                f"/sales-orders/{order.pk}/", {"status": "COMPLETED"}, format="json"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        payload["cash_account_id"] = str(account.id)
        PeriodCloseFactory(
            company=self.company,
            business_entity=self.entity,
            period=period_for(self.company, paid_at),
            is_opening=False,
        )
        self.assertEqual(
            self.client.post(url, payload, format="json").status_code, status.HTTP_409_CONFLICT
        )
        self.assertFalse(AccountsReceivable.objects.filter(sales_order=order).exists())
        self.assertFalse(RecapTransaction.objects.filter(cash_account=account).exists())

    def test_stale_order_update_does_not_overwrite_payment(self):
        order = SalesOrderFactory(company=self.company, status="DELIVERED")
        stale_order = SalesOrder.objects.get(pk=order.pk)
        paid_at = timezone.now()
        SalesOrder.objects.filter(pk=order.pk).update(status="COMPLETED", completed_date=paid_at)
        with self.assertRaises(ValidationError):
            SalesOrderService().update_sales_order(stale_order, {"status": "RETURNED"})
        order.refresh_from_db()
        self.assertEqual(order.status, "COMPLETED")
        self.assertEqual(order.completed_date, paid_at)

    def test_manual_order_rejects_malformed_ids(self):
        payload = {
            "warehouse_id": "invalid",
            "order_date": timezone.now().isoformat(),
            "marketplace_order_number": "WA-BAD-ID",
            "items": [
                {
                    "product_variant_id": str(self.product_variant.id),
                    "quantity": 1,
                    "selling_price": 100,
                }
            ],
        }
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("warehouse_id", response.data)
        payload["warehouse_id"] = str(self.warehouse.pk)
        payload["items"][0]["product_variant_id"] = "invalid"
        response = self.client.post("/sales-orders/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("items", response.data)

    def test_correct_refund_date_is_scoped_to_company(self) -> None:
        from apps.finance.services.period_service import period_for
        from apps.finance.tests.factories import PeriodCloseFactory
        from apps.marketplace.tests.factories import (
            BusinessEntityFactory,
            MarketplaceConnectionFactory,
        )

        channel = MarketplaceConnectionFactory(company=self.company)
        order = SalesOrderFactory(
            company=self.company, warehouse=self.warehouse, sales_channel=channel
        )
        SalesOrderItemFactory(
            sales_order=order,
            company=self.company,
            product_variant=self.product_variant,
            business_entity=channel.business_entity,
        )
        sales_return = SalesReturnFactory(sales_order=order, refund_date=timezone.now())
        other_return = SalesReturnFactory(refund_date=timezone.now())
        new_date = "2026-01-15T12:00:00Z"

        no_refund_date = SalesReturnFactory(sales_order=order, refund_date=None)
        response = self.client.patch(
            f"/sales-returns/{no_refund_date.pk}/refund-date/",
            {"refund_date": new_date},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, {"error": "Unable to correct refund date."})

        response = self.client.patch(
            f"/sales-returns/{other_return.pk}/refund-date/",
            {"refund_date": new_date},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.patch(
            f"/sales-returns/{sales_return.pk}/refund-date/",
            {"refund_date": new_date},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        sales_return.refresh_from_db()
        self.assertEqual(sales_return.refund_date, dt.datetime.fromisoformat(new_date))

        later_date = "2026-03-15T12:00:00Z"
        close = PeriodCloseFactory(
            company=self.company,
            business_entity=channel.business_entity,
            period=period_for(self.company, sales_return.refund_date),
            is_opening=False,
        )
        channel.business_entity = BusinessEntityFactory(company=self.company)
        channel.save()
        response = self.client.patch(
            f"/sales-returns/{sales_return.pk}/refund-date/",
            {"refund_date": later_date},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        sales_return.refresh_from_db()
        self.assertEqual(sales_return.refund_date, dt.datetime.fromisoformat(new_date))

        channel.business_entity = close.business_entity
        channel.save()
        close.period = period_for(self.company, dt.datetime.fromisoformat(later_date))
        close.save()
        response = self.client.patch(
            f"/sales-returns/{sales_return.pk}/refund-date/",
            {"refund_date": later_date},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        sales_return.refresh_from_db()
        self.assertEqual(sales_return.refund_date, dt.datetime.fromisoformat(new_date))

    def test_list_sales_orders(self):
        SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        response = self.client.get("/sales-orders/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data["results"]), 2)

    def test_get_single_sales_order(self):
        so = SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=self.product_variant,
            company=self.company,
        )
        response = self.client.get(f"/sales-orders/{so.id}/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["items"]), 1)

    def test_confirm_order_deducts_stock(self):
        so = SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=self.product_variant,
            company=self.company,
            quantity=5,
            selling_price=100000,
        )
        response = self.client.post(f"/sales-orders/{so.id}/confirm/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, 95)

    def test_refused_confirm_returns_plain_error_text(self):
        so = SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=self.product_variant,
            company=self.company,
            quantity=101,
        )

        response = self.client.post(f"/sales-orders/{so.id}/confirm/", format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["error"],
            f"Insufficient stock for variant {self.product_variant.name}. "
            "Available: 100, Required: 101.",
        )

    def test_cancel_pending_order(self):
        so = SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=self.product_variant,
            company=self.company,
            quantity=5,
        )
        response = self.client.post(f"/sales-orders/{so.id}/cancel/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, 100)  # No change

    def test_cancel_confirmed_order_restores_stock(self):
        so = SalesOrderFactory(warehouse=self.warehouse, company=self.company)
        SalesOrderItemFactory(
            sales_order=so,
            product_variant=self.product_variant,
            company=self.company,
            quantity=5,
            selling_price=100000,
        )
        # First confirm
        self.client.post(f"/sales-orders/{so.id}/confirm/", format="json")
        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, 95)

        # Then cancel
        so.refresh_from_db()
        response = self.client.post(f"/sales-orders/{so.id}/cancel/", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, 100)

    def test_receiving_return_restores_inventory_only_once(self) -> None:
        order = SalesOrderFactory(company=self.company, warehouse=self.warehouse)
        item = SalesOrderItemFactory(
            sales_order=order, product_variant=self.product_variant, quantity=5
        )
        confirmation = self.client.post(f"/sales-orders/{order.id}/confirm/")
        self.assertEqual(confirmation.status_code, status.HTTP_200_OK)
        order.refresh_from_db()

        created = self.client.post(
            "/sales-returns/",
            {
                "sales_order_id": str(order.id),
                "reason": "Defective",
                "refund_amount": "200000.00",
                "items": [{"sales_order_item_id": str(item.id), "quantity": 2}],
            },
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["sales_order"], order.order_number)
        self.assertEqual(created.data["status"], SalesReturn.ReturnStatus.REQUESTED)
        self.assertEqual(Decimal(created.data["refund_amount"]), Decimal("200000.00"))
        self.assertEqual(Decimal(created.data["items"][0]["quantity"]), Decimal("2"))
        return_url = f"/sales-returns/{created.data['id']}/"

        early_receive = self.client.post(f"{return_url}receive/")
        self.assertEqual(early_receive.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Return must be APPROVED", early_receive.data["error"])
        self.assertEqual(
            self.client.get(return_url).data["status"], SalesReturn.ReturnStatus.REQUESTED
        )
        self.pvw.refresh_from_db()
        self.assertEqual(Decimal(self.pvw.physical_qty), Decimal("95"))

        approved = self.client.patch(
            return_url, {"status": SalesReturn.ReturnStatus.APPROVED}, format="json"
        )
        self.assertEqual(approved.status_code, status.HTTP_200_OK)
        received = self.client.post(f"{return_url}receive/")
        self.assertEqual(received.status_code, status.HTTP_200_OK)
        self.assertEqual(received.data["status"], SalesReturn.ReturnStatus.RECEIVED)
        self.assertIsNotNone(received.data["return_date"])
        self.assertEqual(
            Decimal(received.data["items"][0]["reversed_cogs_total"]), Decimal("100000")
        )
        self.pvw.refresh_from_db()
        self.assertEqual(Decimal(self.pvw.physical_qty), Decimal("97"))

        duplicate = self.client.post(f"{return_url}receive/")
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already been received", duplicate.data["error"])
        self.assertEqual(self.client.get(return_url).data, received.data)
        self.pvw.refresh_from_db()
        self.assertEqual(Decimal(self.pvw.physical_qty), Decimal("97"))

    def test_return_optional_text_fields_accept_empty_string(self) -> None:
        serializer = SalesReturnCreateSerializer(
            data={"sales_order_id": "x", "reason": "", "note": "", "items": []}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_create_return_rejects_missing_order_and_excess_quantity(self) -> None:
        order = SalesOrderFactory(company=self.company, warehouse=self.warehouse)
        item = SalesOrderItemFactory(
            sales_order=order, product_variant=self.product_variant, quantity=5
        )

        for order_id, code, error in (
            (str(generate_ulid()), status.HTTP_404_NOT_FOUND, "Sales order not found."),
            (str(order.id), status.HTTP_400_BAD_REQUEST, "exceeds maximum returnable (5)"),
        ):
            with self.subTest(order_id=order_id):
                response = self.client.post(
                    "/sales-returns/",
                    {
                        "sales_order_id": order_id,
                        "items": [{"sales_order_item_id": str(item.id), "quantity": 6}],
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, code)
                self.assertIn(error, response.data["error"])

        self.assertEqual(self.client.get("/sales-returns/").data["results"], [])
        self.pvw.refresh_from_db()
        self.assertEqual(Decimal(self.pvw.physical_qty), Decimal("100"))


class CompanyScopedViewsTest(APITestCase):
    """Tests for company-scoped data isolation in sales views."""

    def setUp(self):
        self.company_a = CompanyFactory()
        self.company_b = CompanyFactory()
        self.user_a = User.objects.create_user(
            username="sales_user_a", password="password", is_staff=True
        )
        self.user_b = User.objects.create_user(
            username="sales_user_b", password="password", is_staff=True
        )
        from core.models import UserProfile

        UserProfile.objects.create(user=self.user_a, company=self.company_a, role="admin")
        UserProfile.objects.create(user=self.user_b, company=self.company_b, role="admin")

        self.warehouse_a = WarehouseFactory(company=self.company_a)
        self.warehouse_b = WarehouseFactory(company=self.company_b)

        self.so_a = SalesOrderFactory(warehouse=self.warehouse_a, company=self.company_a)
        self.so_b = SalesOrderFactory(warehouse=self.warehouse_b, company=self.company_b)

        self.ret_a = SalesReturnFactory(sales_order=self.so_a, company=self.company_a)
        self.ret_b = SalesReturnFactory(sales_order=self.so_b, company=self.company_b)

    def test_sales_order_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/sales-orders/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [so["id"] for so in response.data["results"]]
        self.assertIn(str(self.so_a.id), ids)
        self.assertNotIn(str(self.so_b.id), ids)

    def test_sales_return_list_scoped_by_company(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get("/sales-returns/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [r["id"] for r in response.data["results"]]
        self.assertIn(str(self.ret_a.id), ids)
        self.assertNotIn(str(self.ret_b.id), ids)

    def test_create_return_rejects_cross_company_sales_order(self):
        self.client.force_authenticate(user=self.user_a)
        payload = {
            "sales_order_id": str(self.so_b.id),
            "reason": "Test cross-company",
            "items": [{"sales_order_item_id": "fake-item-id", "quantity": 1}],
        }
        response = self.client.post("/sales-returns/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class SalesOrderDateFilterTest(APITestCase):
    def setUp(self):
        from core.models import UserProfile

        self.client = APIClient()
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        user = User.objects.create_user(username="staff", password="password", is_staff=True)
        UserProfile.objects.create(user=user, company=self.company, role="admin")
        self.client.force_authenticate(user=user)
        self.early_order = SalesOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            order_date=timezone.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        )
        self.late_order = SalesOrderFactory(
            warehouse=self.warehouse,
            company=self.company,
            order_date=timezone.datetime(2026, 6, 1, tzinfo=dt.timezone.utc),
        )

    def test_date_from_filter(self):
        response = self.client.get("/sales-orders/?date_from=2026-03-01", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [so["id"] for so in response.data["results"]]
        self.assertNotIn(str(self.early_order.id), ids)
        self.assertIn(str(self.late_order.id), ids)

    def test_date_to_filter(self):
        response = self.client.get("/sales-orders/?date_to=2026-03-01", format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [so["id"] for so in response.data["results"]]
        self.assertIn(str(self.early_order.id), ids)
        self.assertNotIn(str(self.late_order.id), ids)


class SalesListPagingTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        profile = UserProfileFactory(company=self.company, user__is_staff=True)
        self.client.force_authenticate(user=profile.user)
        # Oldest first, so the unsorted table order is the wrong one.
        self.orders = [
            SalesOrderFactory(
                warehouse=self.warehouse,
                company=self.company,
                order_date=dt.datetime(2026, month, 1, tzinfo=dt.UTC),
            )
            for month in [1] * 12 + [2] * 12
        ]

    def _ids_over_all_pages(self, url: str) -> list[str]:
        ids: list[str] = []
        page = 1
        while True:
            data = self.client.get(url, {"page": page, "page_size": 5}).data
            ids += [str(row["id"]) for row in data["results"]]
            if not data["next"]:
                return ids
            page += 1

    def test_orders_are_newest_first_and_each_appears_once(self) -> None:
        expected = sorted(self.orders, key=lambda o: (o.order_date, str(o.pk)), reverse=True)

        self.assertEqual(self._ids_over_all_pages("/sales-orders/"), [str(o.pk) for o in expected])

    def test_returns_are_newest_return_first_and_each_appears_once(self) -> None:
        received = dt.datetime(2026, 3, 1, tzinfo=dt.UTC)
        # 22 share one date, so the tie crosses the page boundary.
        tied = [
            SalesReturnFactory(sales_order=order, return_date=received) for order in self.orders[2:]
        ]
        old = SalesReturnFactory(
            sales_order=self.orders[-1], return_date=dt.datetime(2026, 2, 1, tzinfo=dt.UTC)
        )
        # Not received yet, on the oldest sale: ranked by its creation time.
        new = SalesReturnFactory(sales_order=self.orders[0])
        expected = [new, *sorted(tied, key=lambda r: str(r.pk), reverse=True), old]

        # Returns use the default page size of 20 and ignore page_size.
        self.assertEqual(self._ids_over_all_pages("/sales-returns/"), [str(r.pk) for r in expected])

    def test_sale_detail_shows_the_platform(self) -> None:
        order = self.orders[0]

        response = self.client.get(f"/sales-orders/{order.pk}/")

        self.assertEqual(response.data["platform"], order.sales_channel.platform)


class SalesOrderChannelListTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.user = UserProfileFactory(company=self.company).user
        self.client.force_authenticate(user=self.user)
        self.shopee = MarketplaceConnectionFactory(company=self.company, platform="SHOPEE")
        self.tiktok = MarketplaceConnectionFactory(company=self.company, platform="TIKTOK")
        self.manual = MarketplaceConnectionFactory(company=self.company, platform="MANUAL")
        self.shopee_order = self._order(sales_channel=self.shopee, total_cogs=Decimal("1250.50"))
        self.tiktok_order = self._order(sales_channel=self.tiktok)
        self.manual_order = self._order(sales_channel=self.manual)

    def _order(self, **fields: object) -> SalesOrder:
        return SalesOrderFactory(company=self.company, warehouse=self.warehouse, **fields)

    def _list(self, **params: str) -> list[dict]:
        response = self.client.get("/sales-orders/", params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["results"]

    def _ids(self, **params: str) -> set[str]:
        return {row["id"] for row in self._list(**params)}

    def test_list_shows_channel_platform_and_cogs(self):
        rows = {row["id"]: row for row in self._list()}

        row = rows[str(self.shopee_order.id)]
        self.assertEqual(row["sales_channel"], str(self.shopee.id))
        self.assertEqual(row["platform"], "SHOPEE")
        self.assertIsInstance(row["total_cogs"], str)
        self.assertEqual(Decimal(row["total_cogs"]), Decimal("1250.50"))
        self.assertNotIn("source_platform", row)

    def test_platform_filter_follows_channel(self):
        self.assertEqual(self._ids(platform="SHOPEE"), {str(self.shopee_order.id)})
        self.assertEqual(self._ids(platform="TIKTOK"), {str(self.tiktok_order.id)})
        self.assertEqual(self._ids(platform="MANUAL"), {str(self.manual_order.id)})

    def test_platform_channel_and_status_filters_intersect(self):
        channel = str(self.shopee.id)
        linked = {str(self.shopee_order.id)}

        self.assertEqual(self._ids(sales_channel=channel), linked)
        self.assertEqual(self._ids(sales_channel=channel, platform="SHOPEE"), linked)
        self.assertEqual(self._ids(sales_channel=channel, platform="TIKTOK"), set())
        self.assertEqual(self._ids(sales_channel=channel, status="PENDING"), linked)
        self.assertEqual(self._ids(sales_channel=channel, status="CONFIRMED"), set())

    def test_filtering_by_a_channel_the_company_does_not_own_is_not_found(self):
        foreign = MarketplaceConnectionFactory(company=CompanyFactory())
        for channel_id in (str(foreign.id), generate_ulid(), "not-a-channel"):
            with self.subTest(channel_id=channel_id):
                response = self.client.get("/sales-orders/", {"sales_channel": channel_id})

                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_other_company_orders_never_appear(self):
        SalesOrderFactory()

        own = {str(o.id) for o in (self.shopee_order, self.tiktok_order, self.manual_order)}
        self.assertEqual(self._ids(), own)
        self.assertEqual(self._ids(platform="SHOPEE"), {str(self.shopee_order.id)})

    def test_query_count_does_not_grow_with_more_orders(self):
        with CaptureQueriesContext(connection) as before:
            self._list()
        for platform in ("SHOPEE", "TIKTOK", "MANUAL"):
            warehouse = WarehouseFactory(company=self.company)
            channel = MarketplaceConnectionFactory(
                company=self.company, platform=platform, display_name=f"Extra {platform}"
            )
            SalesOrderFactory(company=self.company, warehouse=warehouse, sales_channel=channel)

        with CaptureQueriesContext(connection) as after:
            self.assertEqual(len(self._list()), 6)

        self.assertEqual(len(after), len(before))


class FilterByPlatformTest(APITestCase):
    def test_order_follows_its_channel(self):
        company = CompanyFactory()
        shopee = MarketplaceConnectionFactory(company=company, platform="SHOPEE")
        tiktok = MarketplaceConnectionFactory(company=company, platform="TIKTOK")
        shopee_order = SalesOrderFactory(company=company, sales_channel=shopee)
        tiktok_order = SalesOrderFactory(company=company, sales_channel=tiktok)
        orders = SalesOrder.objects.filter(company=company)

        self.assertEqual(list(filter_by_platform(orders, "SHOPEE")), [shopee_order])
        self.assertEqual(list(filter_by_platform(orders, "TIKTOK")), [tiktok_order])


class SalesOrderSummaryTest(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.warehouse = WarehouseFactory(company=self.company)
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

    def _order(self, day: int = 1, hour: int = 12, minute: int = 0, **fields: object) -> SalesOrder:
        return SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            order_date=dt.datetime(2026, 3, day, hour, minute, tzinfo=dt.timezone.utc),
            **fields,
        )

    def _summary(self, **params: str) -> dict[str, Any]:
        response = self.client.get("/sales-orders/summary/", params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def test_totals_cover_every_order_beyond_one_page(self):
        SalesOrderFactory.create_batch(
            101, company=self.company, warehouse=self.warehouse, net_revenue=Decimal("10.25")
        )

        summary = self._summary()

        self.assertEqual(summary["total_orders"], 101)
        self.assertEqual(summary["net_revenue"], "1035.25")
        self.assertEqual(sum(d["count"] for d in summary["daily_orders"]), 101)

    def test_list_page_size_defaults_to_20_and_is_capped_at_100(self):
        SalesOrderFactory.create_batch(101, company=self.company, warehouse=self.warehouse)

        for params, size in (({}, 20), ({"page_size": "100"}, 100), ({"page_size": "500"}, 100)):
            response = self.client.get("/sales-orders/", params)
            self.assertEqual(len(response.data["results"]), size)

    def test_daily_orders_are_grouped_by_jakarta_day_ascending(self):
        # 17:00 UTC is midnight in Jakarta
        self._order(day=2, hour=17)
        self._order(day=1, hour=17)
        self._order(day=2, hour=16, minute=59)

        self.assertEqual(
            self._summary()["daily_orders"],
            [{"date": "2026-03-02", "count": 2}, {"date": "2026-03-03", "count": 1}],
        )

    def test_date_filters_cover_whole_jakarta_days(self):
        before = self._order(day=1, hour=16, minute=59)
        first = self._order(day=1, hour=17)
        last = self._order(day=2, hour=16, minute=59)
        after = self._order(day=2, hour=17)

        for params, orders in (
            ({"date_from": "2026-03-02"}, (first, last, after)),
            ({"date_to": "2026-03-02"}, (before, first, last)),
        ):
            with self.subTest(params=params):
                rows = self.client.get("/sales-orders/", params).data["results"]
                self.assertEqual({row["id"] for row in rows}, {str(o.id) for o in orders})
                self.assertEqual(self._summary(**params)["total_orders"], len(orders))

    def test_extreme_date_filters_are_accepted(self):
        self._order()

        for params in ({"date_from": "0001-01-01"}, {"date_to": "9999-12-31"}):
            with self.subTest(params=params):
                self.assertEqual(self._summary(**params)["total_orders"], 1)
                self.assertEqual(self.client.get("/sales-orders/", params).data["count"], 1)

    def test_cancelled_order_is_counted_but_earns_no_net_revenue(self):
        self._order(status=SalesOrder.OrderStatus.CANCELLED, net_revenue=Decimal("1500"))
        self._order(net_revenue=Decimal("500"))

        self.assertEqual(
            self._summary(),
            {
                "total_orders": 2,
                "net_revenue": "500.00",
                "cancelled_orders": 1,
                "daily_orders": [{"date": "2026-03-01", "count": 2}],
            },
        )
        self.assertEqual(
            self._summary(status="CANCELLED"),
            {
                "total_orders": 1,
                "net_revenue": "0.00",
                "cancelled_orders": 1,
                "daily_orders": [{"date": "2026-03-01", "count": 1}],
            },
        )

    def test_list_filters_narrow_the_summary(self):
        tiktok = MarketplaceConnectionFactory(company=self.company, platform="TIKTOK")
        self._order(day=1, net_revenue=Decimal("1"))
        self._order(
            day=5,
            net_revenue=Decimal("2"),
            status=SalesOrder.OrderStatus.COMPLETED,
            sales_channel=tiktok,
        )

        for params, revenue in (
            ({"date_from": "2026-03-02"}, "2.00"),
            ({"date_to": "2026-03-02"}, "1.00"),
            ({"status": "COMPLETED"}, "2.00"),
            ({"platform": "TIKTOK"}, "2.00"),
            ({"sales_channel": str(tiktok.id)}, "2.00"),
        ):
            with self.subTest(params=params):
                summary = self._summary(**params)
                self.assertEqual(summary["total_orders"], 1)
                self.assertEqual(summary["net_revenue"], revenue)

    def test_invalid_filter_values_are_rejected(self):
        for params in (
            {"date_from": "not-a-date"},
            {"date_to": "2026-13-01"},
            {"status": "UNKNOWN"},
            {"platform": "UNKNOWN"},
        ):
            for url in ("/sales-orders/", "/sales-orders/summary/"):
                with self.subTest(url=url, params=params):
                    response = self.client.get(url, params)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_blank_filters_are_ignored(self):
        self._order()

        blank = {"status": "", "platform": "", "date_from": "", "date_to": ""}

        self.assertEqual(self._summary(**blank)["total_orders"], 1)
        self.assertEqual(self.client.get("/sales-orders/", blank).data["count"], 1)

    def test_range_without_orders_returns_zeros(self):
        self._order()

        self.assertEqual(
            self._summary(date_from="2027-01-01"),
            {"total_orders": 0, "net_revenue": "0.00", "cancelled_orders": 0, "daily_orders": []},
        )

    def test_other_company_orders_and_channels_stay_hidden(self):
        foreign = SalesOrderFactory(net_revenue=Decimal("999"))

        self.assertEqual(self._summary()["total_orders"], 0)
        response = self.client.get(
            "/sales-orders/summary/", {"sales_channel": str(foreign.sales_channel.id)}
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class SalesActionDateAPITest(APITestCase):
    CONFIRMED_AT = dt.datetime.fromisoformat("2026-03-10T12:00:00+07:00")
    LATER_AT = dt.datetime.fromisoformat("2026-04-15T12:00:00+07:00")

    def setUp(self) -> None:
        profile = UserProfileFactory(role="admin", user__is_staff=True)
        self.company = profile.company
        self.client.force_authenticate(user=profile.user)
        self.warehouse = WarehouseFactory(company=self.company)
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, platform="MANUAL"
        )
        product = ProductFactory(company=self.company, business_entity=self.entity)
        self.variant = ProductVariantFactory(
            product=product, company=self.company, total_available_qty=100
        )
        self.pvw = ProductVariantWarehouseFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            physical_qty=100,
        )
        self.cogs = ProductCogsFactory(
            product_variant=self.variant,
            warehouse=self.warehouse,
            company=self.company,
            original_qty=100,
            remaining_qty=100,
            cogs_amount=50000,
        )

    def _order(self) -> SalesOrder:
        order = SalesOrderFactory(
            company=self.company,
            warehouse=self.warehouse,
            sales_channel=self.channel,
            order_date=self.CONFIRMED_AT,
        )
        SalesOrderItemFactory(
            sales_order=order,
            company=self.company,
            product_variant=self.variant,
            business_entity=self.entity,
            quantity=5,
        )
        return order

    def _post(self, url: str, occurred_at: dt.datetime | str | None = None) -> Response:
        payload = {} if occurred_at is None else {"occurred_at": str(occurred_at)}
        return self.client.post(url, payload, format="json")

    def _confirmed_order(self) -> SalesOrder:
        order = self._order()
        response = self._post(f"/sales-orders/{order.pk}/confirm/", self.CONFIRMED_AT)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        return order

    def _approved_return(self, order: SalesOrder) -> SalesReturn:
        sales_return = SalesReturnFactory(sales_order=order, status="APPROVED")
        SalesReturnItemFactory(
            sales_return=sales_return, sales_order_item=order.items.get(), quantity=2
        )
        return sales_return

    def _close(self, moment: dt.datetime, entity: BusinessEntity | None = None) -> None:
        PeriodCloseFactory(
            company=self.company,
            business_entity=entity or self.entity,
            period=period_for(self.company, moment),
            is_opening=False,
        )

    def _register_events(self, moment: dt.datetime) -> list[str]:
        response = self.client.get(
            "/finance/cogs-sales/",
            {"scope": f"entity:{self.entity.pk}", "period": period_for(self.company, moment)},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return sorted(row["event"] for row in response.data["results"])

    def _movement_date(self, movement_type: str) -> dt.datetime:
        return StockMovement.objects.get(movement_type=movement_type).occurred_at

    def test_backdated_confirm_counts_in_its_own_month(self) -> None:
        self._close(timezone.now())

        self._confirmed_order()

        self.assertEqual(self._register_events(self.CONFIRMED_AT), ["SALE"])
        self.assertEqual(
            self._movement_date(StockMovement.MovementType.OUTBOUND), self.CONFIRMED_AT
        )

    def test_backdated_cancel_counts_in_its_own_month(self) -> None:
        order = self._confirmed_order()
        self._close(timezone.now())

        response = self._post(f"/sales-orders/{order.pk}/cancel/", self.LATER_AT)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._register_events(self.LATER_AT), ["CANCELLATION"])
        self.assertEqual(self._movement_date(StockMovement.MovementType.RETURN), self.LATER_AT)

    def test_backdated_return_counts_in_its_own_month(self) -> None:
        sales_return = self._approved_return(self._confirmed_order())
        self._close(timezone.now())

        response = self._post(f"/sales-returns/{sales_return.pk}/receive/", self.LATER_AT)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._register_events(self.LATER_AT), ["RETURN"])
        self.assertEqual(self._movement_date(StockMovement.MovementType.RETURN), self.LATER_AT)
        sales_return.refresh_from_db()
        self.assertEqual(sales_return.return_date, self.LATER_AT)
        self.assertIsNone(sales_return.refund_date)

    def test_future_date_or_date_without_offset_is_rejected(self) -> None:
        pending = self._order()
        confirmed = self._confirmed_order()
        sales_return = self._approved_return(confirmed)

        for url in (
            f"/sales-orders/{pending.pk}/confirm/",
            f"/sales-orders/{confirmed.pk}/cancel/",
            f"/sales-returns/{sales_return.pk}/receive/",
        ):
            for occurred_at in ("2999-01-01T00:00:00+07:00", "2026-04-15T12:00:00"):
                with self.subTest(url=url, occurred_at=occurred_at):
                    response = self._post(url, occurred_at)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, Decimal("95"))

    def test_closed_seller_month_refuses_every_action(self) -> None:
        pending = self._order()
        confirmed = self._confirmed_order()
        sales_return = self._approved_return(confirmed)
        self._close(self.LATER_AT)
        self._close(timezone.now())

        for url in (
            f"/sales-orders/{pending.pk}/confirm/",
            f"/sales-orders/{confirmed.pk}/cancel/",
            f"/sales-returns/{sales_return.pk}/receive/",
        ):
            for occurred_at in (self.LATER_AT, None):
                with self.subTest(url=url, occurred_at=occurred_at):
                    response = self._post(url, occurred_at)
                    self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
                    self.assertEqual(response.data, {"code": "period_closed"})

        for record, expected in (
            (pending, "PENDING"),
            (confirmed, "CONFIRMED"),
            (sales_return, "APPROVED"),
        ):
            record.refresh_from_db()
            self.assertEqual(record.status, expected)
        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, Decimal("95"))

    def test_cancel_or_return_dated_before_confirmation_is_rejected(self) -> None:
        order = self._confirmed_order()
        sales_return = self._approved_return(order)
        earlier = self.CONFIRMED_AT - dt.timedelta(minutes=1)

        for url in (
            f"/sales-orders/{order.pk}/cancel/",
            f"/sales-returns/{sales_return.pk}/receive/",
        ):
            with self.subTest(url=url):
                response = self._post(url, earlier)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("before the order was confirmed", response.data["error"])

        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, Decimal("95"))

    def test_status_update_in_closed_month_is_refused(self) -> None:
        pending = self._order()
        confirmed = self._confirmed_order()
        self._close(timezone.now())

        for order, new_status, expected in (
            (pending, "CONFIRMED", "PENDING"),
            (pending, "CANCELLED", "PENDING"),
            (confirmed, "CANCELLED", "CONFIRMED"),
        ):
            with self.subTest(order=expected, new_status=new_status):
                response = self.client.patch(
                    f"/sales-orders/{order.pk}/", {"status": new_status}, format="json"
                )
                self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
                order.refresh_from_db()
                self.assertEqual(order.status, expected)

        self.pvw.refresh_from_db()
        self.assertEqual(self.pvw.physical_qty, Decimal("95"))

    def _stock_of_another_entity(self) -> BusinessEntity:
        owner = BusinessEntityFactory(company=self.company)
        self.cogs.buying_entity = owner
        self.cogs.save(update_fields=["buying_entity"])
        return owner

    def _assert_reversal_in_first_open_owner_month(self, amount: Decimal) -> None:
        posting = IntercompanyFifoPosting.objects.get(amount__lt=0)
        self.assertEqual(
            posting.owner_period,
            period_for(self.company, self.LATER_AT + dt.timedelta(days=31)),
        )
        self.assertEqual(posting.seller_period, period_for(self.company, self.LATER_AT))
        self.assertEqual(posting.amount, amount)
        reversal = StockValueEntry.objects.get(cause__in=["cancel", "return"])
        self.assertEqual(reversal.owner_period, posting.owner_period)

    def test_closed_owner_month_does_not_refuse_the_cancellation(self) -> None:
        owner = self._stock_of_another_entity()
        order = self._confirmed_order()
        self._close(self.LATER_AT, owner)

        response = self._post(f"/sales-orders/{order.pk}/cancel/", self.LATER_AT)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self._assert_reversal_in_first_open_owner_month(Decimal("-250000"))

    def test_closed_owner_month_does_not_refuse_the_return(self) -> None:
        owner = self._stock_of_another_entity()
        sales_return = self._approved_return(self._confirmed_order())
        self._close(self.LATER_AT, owner)

        response = self._post(f"/sales-returns/{sales_return.pk}/receive/", self.LATER_AT)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self._assert_reversal_in_first_open_owner_month(Decimal("-100000"))

    def test_closed_owner_month_moves_the_debt_instead_of_refusing_the_sale(self) -> None:
        owner = self._stock_of_another_entity()
        self._close(self.CONFIRMED_AT, owner)

        self._confirmed_order()

        posting = IntercompanyFifoPosting.objects.get()
        self.assertEqual(
            posting.owner_period,
            period_for(self.company, self.CONFIRMED_AT + dt.timedelta(days=31)),
        )
        self.assertEqual(posting.seller_period, period_for(self.company, self.CONFIRMED_AT))
        self.assertEqual(posting.amount, Decimal("250000"))
        self.assertEqual(StockValueEntry.objects.get().owner_period, posting.owner_period)

    def test_confirm_dated_before_the_sale_is_rejected(self) -> None:
        order = self._order()
        url = f"/sales-orders/{order.pk}/confirm/"

        response = self._post(url, self.CONFIRMED_AT - dt.timedelta(minutes=1))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Date cannot be before the sale.", response.data["error"])
        self.assertFalse(StockValueEntry.objects.exists())
        self.assertEqual(self._post(url, self.CONFIRMED_AT).status_code, status.HTTP_200_OK)

    def test_upload_confirm_keeps_its_own_date_rules(self) -> None:
        order = self._order()

        SalesOrderService().confirm_order(order, self.CONFIRMED_AT - dt.timedelta(days=1))

        order.refresh_from_db()
        self.assertEqual(order.status, "CONFIRMED")
