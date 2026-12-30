from django.contrib.auth.models import User
from rest_framework import status
from rest_framework.test import APITestCase

from apps.marketplace.tests.factories import (
    BrandFactory,
    MarketplaceConnectionFactory,
    MarketplaceFactory,
)
from core.factories import CompanyFactory, UserProfileFactory
from core.models import UserProfile


class TestBrandAPI(APITestCase):
    def setUp(self):
        self.company = CompanyFactory()
        self.user = User.objects.create_user(
            username="be_test_user", password="password", is_staff=True
        )
        UserProfile.objects.create(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_list_business_entities(self):
        """GET /business-entities/ returns only the company's brands."""
        BrandFactory(company=self.company)
        BrandFactory(company=self.company)
        BrandFactory(company=CompanyFactory())

        response = self.client.get("/business-entities/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 2)

    def test_create_brand_reports_no_marketplace_fields(self):
        response = self.client.post("/business-entities/", {"name": "CV A"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["name"], "CV A")
        self.assertNotIn("marketplace_id", response.data)
        self.assertNotIn("marketplace_name", response.data)

    def test_create_duplicate_name_same_company_fails(self):
        self.client.post("/business-entities/", {"name": "CV A"}, format="json")

        response = self.client.post("/business-entities/", {"name": "CV A"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_business_entity(self):
        brand = BrandFactory(company=self.company)

        response = self.client.patch(
            f"/business-entities/{brand.id}/", {"name": "Updated Name"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Updated Name")

    def test_legacy_organization_endpoints_are_gone(self):
        for url in ("/company-marketplaces/", "/product-business-entities/"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)


class TestChannelPlatformAPI(APITestCase):
    def setUp(self) -> None:
        company = CompanyFactory()
        self.channel = MarketplaceConnectionFactory(company=company, platform="SHOPEE")
        profile = UserProfileFactory(company=company, role="admin")
        self.client.force_authenticate(user=profile.user)
        self.url = f"/marketplace-connections/{self.channel.id}/"

    def test_platform_cannot_change(self) -> None:
        response = self.client.patch(self.url, {"platform": "MANUAL"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("platform", response.data)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.platform, "SHOPEE")

    def test_resending_same_platform_is_accepted(self) -> None:
        response = self.client.patch(
            self.url, {"platform": "SHOPEE", "display_name": "Renamed"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.display_name, "Renamed")


class TestMarketplaceReadOnlyAPI(APITestCase):
    def setUp(self) -> None:
        self.marketplace = MarketplaceFactory()
        profile = UserProfileFactory(role="admin", user__is_staff=True)
        self.client.force_authenticate(user=profile.user)

    def test_list_still_works(self) -> None:
        response = self.client.get("/marketplace/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(str(self.marketplace.pk), [str(r["id"]) for r in response.data["results"]])

    def test_writes_are_refused(self) -> None:
        url = f"/marketplace/{self.marketplace.pk}/"
        responses = [
            self.client.post("/marketplace/", {"name": "New"}),
            self.client.put(url, {"name": "New"}),
            self.client.patch(url, {"name": "New"}),
            self.client.delete(url),
        ]

        self.assertEqual([r.status_code for r in responses], [405] * 4)
        self.marketplace.refresh_from_db()
        self.assertEqual(self.marketplace.name, "Default Marketplace")
