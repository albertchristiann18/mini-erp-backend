import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

from django.http import HttpResponse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.marketplace.tests.test_shop_warehouse_scope import ShopWarehouseScopeMixin
from apps.marketplace.tiktok.models import TikTokWebhookLog
from apps.marketplace.tiktok.tests.factories import TikTokShopFactory, TikTokWebhookLogFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


def _sign(app_key: str, app_secret: str, body: bytes) -> str:
    return hmac.new(app_secret.encode(), app_key.encode() + body, hashlib.sha256).hexdigest()


class TikTokWebhookAPITest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.shop = TikTokShopFactory(company=self.company)

    def _post(self, body: bytes, signature: str | None = None) -> HttpResponse:
        headers = {} if signature is None else {"HTTP_AUTHORIZATION": signature}
        return self.client.generic(
            "POST", "/tiktok/webhook/", body, content_type="application/json", **headers
        )

    def _body(self, **payload: object) -> bytes:
        return json.dumps({"type": "authorization.removed", **payload}).encode()

    def _assert_refused(self, body: bytes, signature: str | None) -> None:
        with patch("apps.marketplace.tiktok.views.WebhookProcessor") as processor:
            response = self._post(body, signature)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "invalid signature"})
        self.assertEqual(TikTokWebhookLog.objects.count(), 0)
        processor.assert_not_called()

    def test_webhook_refuses_bad_signature(self):
        body = self._body(shop_id=self.shop.shop_id)
        for signature in (None, "", "wrong", "s\u00efgn\u00e9"):
            with self.subTest(signature=signature):
                self._assert_refused(body, signature)

    def test_refused_authorization_removed_leaves_shop_active(self):
        response = self._post(self._body(shop_id=self.shop.shop_id), "wrong")
        self.assertEqual(response.status_code, 401)
        self.shop.refresh_from_db()
        self.assertTrue(self.shop.is_active)

    def test_webhook_refuses_unusable_shop(self):
        inactive = TikTokShopFactory(company=self.company, is_active=False)
        payloads = [{"shop_id": "unknown"}, {"shop_id": inactive.shop_id}, {}]
        payloads += [{"shop_id": value} for value in ([1], {"a": 1}, "abc", True, "\x00", "\ud800")]
        for payload in payloads:
            with self.subTest(payload=payload):
                body = self._body(**payload)
                self._assert_refused(body, _sign(self.shop.app_key, self.shop.app_secret, body))

    def test_webhook_refuses_empty_credentials(self):
        for field in ("app_key", "app_secret"):
            with self.subTest(field=field):
                shop = TikTokShopFactory(company=self.company, **{field: ""})
                body = self._body(shop_id=shop.shop_id)
                self._assert_refused(body, _sign(shop.app_key, shop.app_secret, body))

    def test_webhook_rejects_non_object_body(self):
        for body in (b"[1]", b'{"a": "\xff"}', '{"a": 1}'.encode("utf-16")):
            with self.subTest(body=body):
                with patch("apps.marketplace.tiktok.views.WebhookProcessor") as processor:
                    response = self._post(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "invalid json"})
                processor.assert_not_called()
                self.assertEqual(TikTokWebhookLog.objects.count(), 0)

    def test_webhook_receives_order_event(self):
        payload = {
            "type": "order.status_update",
            "shop_id": self.shop.shop_id,
            "order_id": "TT_ORDER_001",
            "status": "AWAITING_SHIPMENT",
        }
        body = json.dumps(payload).encode()
        response = self._post(body, _sign(self.shop.app_key, self.shop.app_secret, body))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TikTokWebhookLog.objects.count(), 1)
        log = TikTokWebhookLog.objects.first()
        self.assertEqual(log.shop, self.shop)
        self.assertEqual(log.event_type, "order.status_update")

    def test_webhook_invalid_json(self):
        response = self.client.post(
            "/tiktok/webhook/",
            data="not json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class TikTokShopAPITest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.shop = TikTokShopFactory(company=self.company)
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

    def test_tiktok_shop_api_list(self):
        response = self.client.get("/tiktok/shops/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_webhook_log_api_list(self):
        TikTokWebhookLogFactory(shop=self.shop)
        response = self.client.get("/tiktok/webhook-logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TikTokRefreshTokenTest(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = CompanyFactory()
        self.shop = TikTokShopFactory(company=self.company)
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

    @patch("requests.post")
    def test_refresh_token_action(self, mock_post):
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "code": "0",
            "data": {
                "access_token": "new_access_token",
                "refresh_token": "new_refresh_token",
                "expires_in": 14400,
            },
        }
        mock_response.raise_for_status = MagicMock()
        mock_post.return_value = mock_response

        response = self.client.post(f"/tiktok/shops/{self.shop.id}/refresh-token/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.shop.refresh_from_db()
        self.assertEqual(self.shop.access_token, "new_access_token")
        self.assertEqual(self.shop.refresh_token, "new_refresh_token")


class TikTokShopWarehouseScopeTest(ShopWarehouseScopeMixin, APITestCase):
    shops_url = "/tiktok/shops/"
    warehouse_field = "warehouse"
    shop_factory = TikTokShopFactory


class TikTokCompanyScopeTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.shop = TikTokShopFactory(company=self.company)

    def test_tiktok_shop_reply_has_no_access_token(self) -> None:
        self.client.force_authenticate(user=UserProfileFactory(company=self.company).user)

        listed = self.client.get("/tiktok/shops/").data["results"]
        detail = self.client.get(f"/tiktok/shops/{self.shop.id}/").data

        self.assertEqual(len(listed), 1)
        self.assertNotIn("access_token", listed[0])
        self.assertNotIn("access_token", detail)

    def test_user_without_profile_sees_no_tiktok_shops_or_logs(self) -> None:
        TikTokWebhookLogFactory(shop=self.shop)
        self.client.force_authenticate(user=UserFactory(is_superuser=True, is_staff=True))

        for url in ("/tiktok/shops/", "/tiktok/webhook-logs/"):
            self.assertEqual(self.client.get(url).data["results"], [], url)
