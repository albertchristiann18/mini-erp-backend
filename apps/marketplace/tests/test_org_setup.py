from rest_framework import status
from rest_framework.test import APITestCase

from apps.marketplace.models import MarketplaceConnection
from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class TestSalesChannel(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_create_manual_sales_channel_through_api_books_it_to_the_entity(self) -> None:
        response = self.client.post(
            "/marketplace-connections/",
            {
                "platform": "MANUAL",
                "display_name": "Mirako Manual",
                "business_entity_id": str(self.entity.id),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["platform"], "MANUAL")
        self.assertEqual(response.data["business_entity_id"], str(self.entity.id))
        self.assertEqual(response.data["shopee_seller_username"], "")

    def test_create_shopee_sales_channel_through_api_returns_entity_and_seller_username(
        self,
    ) -> None:
        response = self.client.post(
            "/marketplace-connections/",
            {
                "platform": "SHOPEE",
                "display_name": "Mirako Shopee",
                "business_entity_id": str(self.entity.id),
                "shopee_seller_username": "mirako_official",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["business_entity_id"], str(self.entity.id))
        self.assertEqual(response.data["shopee_seller_username"], "mirako_official")

    def test_sales_channel_without_business_entity_is_rejected(self) -> None:
        response = self.client.post(
            "/marketplace-connections/",
            {"platform": "MANUAL", "display_name": "No Entity"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("business_entity_id", response.data)

    def test_sales_channel_rejects_business_entity_of_another_company(self) -> None:
        foreign_entity = BusinessEntityFactory()

        response = self.client.post(
            "/marketplace-connections/",
            {
                "platform": "MANUAL",
                "display_name": "Sneaky",
                "business_entity_id": str(foreign_entity.id),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["business_entity_id"], ["Business entity not found for your company"]
        )
        self.assertFalse(MarketplaceConnection.objects.filter(display_name="Sneaky").exists())

    def test_channel_web_form_offers_only_own_company_entities(self) -> None:
        BusinessEntityFactory(company=self.company, name="PT Own")
        BusinessEntityFactory(name="PT Foreign")

        response = self.client.get("/marketplace-connections/", HTTP_ACCEPT="text/html")

        self.assertContains(response, "PT Own")
        self.assertNotContains(response, "PT Foreign")

    def test_toggle_active_web_page_offers_only_own_company_entities(self) -> None:
        own = BusinessEntityFactory(company=self.company, name="PT Own")
        BusinessEntityFactory(name="PT Foreign")
        channel = MarketplaceConnectionFactory(company=self.company, business_entity=own)

        response = self.client.post(
            f"/marketplace-connections/{channel.id}/toggle_active/", HTTP_ACCEPT="text/html"
        )

        # The entity name only reaches the page through the rendered form dropdown.
        self.assertContains(response, "PT Own")
        self.assertNotContains(response, "PT Foreign")
