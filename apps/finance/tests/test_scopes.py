from unittest.mock import patch

from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.finance.views import FinanceScopesView
from apps.marketplace.tests.factories import BrandFactory, BusinessEntityFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory
from core.models import UserProfile

URL = "/finance/scopes/"


class FinanceScopesTest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="viewer")
        self.client.force_authenticate(user=self.user)

    def test_viewer_gets_alphabetical_choices_for_their_company_only(self) -> None:
        last_brand = BrandFactory(company=self.company, name="Zulu")
        first_brand = BrandFactory(company=self.company, name="Alpha")
        last_entity = BusinessEntityFactory(company=self.company, brand=first_brand, name="PT Zulu")
        first_entity = BusinessEntityFactory(
            company=self.company, brand=last_brand, name="CV Alpha"
        )
        other_company = CompanyFactory()
        foreign_entity = BusinessEntityFactory(company=other_company)
        BusinessEntityFactory(company=self.company, brand=foreign_entity.brand)

        response = self.client.get(URL, {"company_id": str(other_company.id)})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                "brands": [
                    {"id": str(first_brand.id), "name": "Alpha", "is_active": True},
                    {"id": str(last_brand.id), "name": "Zulu", "is_active": True},
                ],
                "entities": [
                    {
                        "id": str(first_entity.id),
                        "name": "CV Alpha",
                        "brand_id": str(last_brand.id),
                        "is_active": True,
                    },
                    {
                        "id": str(last_entity.id),
                        "name": "PT Zulu",
                        "brand_id": str(first_brand.id),
                        "is_active": True,
                    },
                ],
            },
        )

    def test_switched_off_brand_and_entity_stay_listed_as_inactive(self) -> None:
        brand = BrandFactory(company=self.company, is_active=False)
        entity = BusinessEntityFactory(company=self.company, brand=brand, is_active=False)

        response = self.client.get(URL)

        self.assertEqual(
            [(row["id"], row["is_active"]) for row in response.data["brands"]],
            [(str(brand.id), False)],
        )
        self.assertEqual(
            [(row["id"], row["is_active"]) for row in response.data["entities"]],
            [(str(entity.id), False)],
        )

    def test_company_without_setup_gets_empty_choices(self) -> None:
        response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"brands": [], "entities": []})

    def test_anonymous_user_cannot_list_choices(self) -> None:
        self.client.force_authenticate(user=None)

        with patch.object(FinanceScopesView, "authentication_classes", [JWTAuthentication]):
            response = self.client.get(URL)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_admin_cannot_write_scope_choices(self) -> None:
        admin = UserFactory()
        UserProfileFactory(user=admin, company=self.company, role=UserProfile.ROLE_ADMIN)
        self.client.force_authenticate(user=admin)

        response = self.client.post(URL, {"name": "New entity"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
