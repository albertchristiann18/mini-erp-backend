import base64
import hashlib
import hmac
import json
from unittest.mock import patch

from django.http import HttpResponse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.marketplace.shopee.models import ShopeeWebhookLog
from apps.marketplace.shopee.tests.factories import (
    ShopeeShopFactory,
    ShopeeSyncLogFactory,
    ShopeeWebhookLogFactory,
)
from apps.marketplace.tests.test_shop_warehouse_scope import ShopWarehouseScopeMixin
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

WEBHOOK_URL = "http://testserver/shopee/webhook/"


def webhook_digest(key: str, body: bytes, url: str = WEBHOOK_URL) -> bytes:
    return hmac.new(key.encode(), url.encode() + b"|" + body, hashlib.sha256).digest()


class ShopeeWebhookAPITest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.shop = ShopeeShopFactory(company=self.company)

    def _post(self, body: bytes, signature: str | None = None) -> HttpResponse:
        headers = {} if signature is None else {"HTTP_AUTHORIZATION": signature}
        return self.client.generic(
            "POST", "/shopee/webhook/", body, content_type="application/json", **headers
        )

    def _body(self, **payload: object) -> bytes:
        return json.dumps({"code": 3, **payload}).encode()

    def _assert_refused(self, body: bytes, signature: str | None) -> None:
        with patch("apps.marketplace.shopee.views.WebhookProcessor") as processor:
            response = self._post(body, signature)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "invalid signature"})
        self.assertEqual(ShopeeWebhookLog.objects.count(), 0)
        processor.assert_not_called()

    def test_webhook_accepts_base64_signature_and_shopid_key(self):
        body = self._body(shopid=self.shop.shop_id)
        signature = base64.b64encode(webhook_digest(self.shop.partner_key, body)).decode()
        with patch("apps.marketplace.shopee.views.WebhookProcessor"):
            response = self._post(body, signature)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ShopeeWebhookLog.objects.count(), 1)

    def test_webhook_refuses_bad_signature(self):
        body = self._body(shop_id=self.shop.shop_id)
        other_url = webhook_digest(self.shop.partner_key, body, "http://testserver/other/").hex()
        for signature in (None, "", "wrong", "s\u00efgn\u00e9", other_url):
            with self.subTest(signature=signature):
                self._assert_refused(body, signature)

    def test_webhook_refuses_unusable_shop(self):
        inactive = ShopeeShopFactory(company=self.company, is_active=False)
        payloads = [{"shop_id": 999}, {"shop_id": inactive.shop_id}, {}]
        payloads += [
            {"shop_id": value}
            for value in ([1], {"a": 1}, "abc", True, 1.5, float("inf"), 2**63, "9" * 30)
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                body = self._body(**payload)
                self._assert_refused(body, webhook_digest(self.shop.partner_key, body).hex())

    def test_webhook_refuses_empty_partner_key(self):
        shop = ShopeeShopFactory(company=self.company, partner_key="")
        body = self._body(shop_id=shop.shop_id)
        self._assert_refused(body, webhook_digest("", body).hex())

    def test_webhook_rejects_non_object_body(self):
        for body in (b"[1]", b'{"a": "\xff"}', '{"a": 1}'.encode("utf-16")):
            with self.subTest(body=body):
                with patch("apps.marketplace.shopee.views.WebhookProcessor") as processor:
                    response = self._post(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "invalid json"})
                processor.assert_not_called()
                self.assertEqual(ShopeeWebhookLog.objects.count(), 0)

    def test_webhook_receives_order_event(self):
        payload = {
            "code": 3,
            "shop_id": self.shop.shop_id,
            "ordersn": "SH_ORDER_001",
            "status": "READY_TO_SHIP",
        }
        body = json.dumps(payload).encode()
        response = self._post(body, webhook_digest(self.shop.partner_key, body).hex())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ShopeeWebhookLog.objects.count(), 1)
        log = ShopeeWebhookLog.objects.first()
        self.assertEqual(log.shop_id, self.shop.shop_id)
        self.assertEqual(log.event_code, 3)

    def test_webhook_invalid_json(self):
        response = self.client.post(
            "/shopee/webhook/",
            data="not json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class ShopeeShopAPITest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.shop = ShopeeShopFactory(company=self.company)
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

    def test_shopee_shop_api_list(self):
        response = self.client.get("/shopee/shops/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_webhook_log_api_list(self):
        ShopeeWebhookLogFactory(shop_id=self.shop.shop_id)
        response = self.client.get("/shopee/webhook-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch(
        "apps.marketplace.shopee.order_sync.ShopeeOrderSyncer.sync_recent_orders",
        return_value=7,
    )
    def test_sync_orders_view_action_calls_sync_recent_orders(self, mock_sync):
        response = self.client.post(f"/shopee/shops/{self.shop.id}/sync-orders/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"synced": 7})
        mock_sync.assert_called_once()

    @patch(
        "apps.marketplace.shopee.order_sync.ShopeeOrderSyncer.sync_recent_orders",
        side_effect=Exception("boom"),
    )
    def test_sync_orders_view_action_returns_500_on_exception(self, mock_sync):
        response = self.client.post(f"/shopee/shops/{self.shop.id}/sync-orders/")
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(response.data, {"error": "boom"})


class ShopeeRefreshTokenTest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.shop = ShopeeShopFactory(company=self.company)
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

    @patch("requests.post")
    def test_refresh_token_action(self, mock_post):
        from unittest.mock import MagicMock

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "access_token": "new_access_token",
            "refresh_token": "new_refresh_token",
            "expire_in": 14400,
        }
        mock_response.raise_for_status = MagicMock()
        mock_post.return_value = mock_response

        response = self.client.post(f"/shopee/shops/{self.shop.id}/refresh-token/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.shop.refresh_from_db()
        self.assertEqual(self.shop.access_token, "new_access_token")
        self.assertEqual(self.shop.refresh_token, "new_refresh_token")


class ShopeeShopWarehouseScopeTest(ShopWarehouseScopeMixin, APITestCase):
    shops_url = "/shopee/shops/"
    warehouse_field = "default_warehouse"
    shop_factory = ShopeeShopFactory


class ShopeeCompanyScopeTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.shop = ShopeeShopFactory(company=self.company)

    def test_shopee_shop_reply_has_no_access_token(self) -> None:
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

        listed = self.client.get("/shopee/shops/").data["results"]
        detail = self.client.get(f"/shopee/shops/{self.shop.id}/").data

        self.assertEqual(len(listed), 1)
        self.assertNotIn("access_token", listed[0])
        self.assertNotIn("access_token", detail)

    def test_user_without_profile_sees_no_shopee_shops_or_logs(self) -> None:
        ShopeeWebhookLogFactory(shop_id=self.shop.shop_id)
        ShopeeSyncLogFactory(shop=self.shop)
        self.client.force_authenticate(user=UserFactory(is_superuser=True, is_staff=True))

        for url in ("/shopee/shops/", "/shopee/webhook-logs/", "/shopee/sync-logs/"):
            self.assertEqual(self.client.get(url).data["results"], [], url)

    def test_sync_logs_of_another_company_are_not_listed(self) -> None:
        foreign = ShopeeSyncLogFactory()
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

        self.assertEqual(self.client.get("/shopee/sync-logs/").data["results"], [])
        self.assertEqual(
            self.client.get(f"/shopee/sync-logs/{foreign.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
