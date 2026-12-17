from rest_framework import status
from rest_framework.test import APITestCase

from apps.marketplace.tests.factories import BusinessEntityFactory, MarketplaceConnectionFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory, WarehouseFactory


class TestChannelDefaultWarehouse(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(company=self.company, business_entity=entity)
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="admin")
        self.client.force_authenticate(user=user)
        self.url = f"/marketplace-connections/{self.channel.id}/"

    def test_admin_can_set_and_clear_default_warehouse(self) -> None:
        warehouse = WarehouseFactory(company=self.company, is_active=True)
        response = self.client.patch(
            self.url, {"default_warehouse_id": str(warehouse.id)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["default_warehouse_id"], str(warehouse.id))
        response = self.client.get(self.url)
        self.assertEqual(response.data["default_warehouse_id"], str(warehouse.id))
        response = self.client.patch(self.url, {"default_warehouse_id": None}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["default_warehouse_id"])

    def test_foreign_warehouse_is_not_found(self) -> None:
        warehouse = WarehouseFactory()
        response = self.client.patch(
            self.url, {"default_warehouse_id": str(warehouse.id)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_inactive_warehouse_is_rejected(self) -> None:
        warehouse = WarehouseFactory(company=self.company, is_active=False)
        response = self.client.patch(
            self.url, {"default_warehouse_id": str(warehouse.id)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_admin_cannot_set_default_warehouse(self) -> None:
        warehouse = WarehouseFactory(company=self.company)
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="finance")
        self.client.force_authenticate(user=user)
        response = self.client.patch(
            self.url, {"default_warehouse_id": str(warehouse.id)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
