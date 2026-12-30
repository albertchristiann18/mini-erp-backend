from rest_framework import status
from rest_framework.test import APITestCase

from apps.finance.tests.factories import CashAccountFactory
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class TestChannelWalletAccount(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.channel = MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity
        )
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="admin")
        self.client.force_authenticate(user=self.user)

    def test_channel_links_wallet_account_of_its_own_entity(self) -> None:
        wallet = CashAccountFactory(company=self.company, business_entity=self.entity)

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"cash_account_id": str(wallet.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["cash_account_id"], str(wallet.id))

    def test_channel_rejects_account_of_another_entity(self) -> None:
        other_entity = BusinessEntityFactory(company=self.company)
        wallet = CashAccountFactory(company=self.company, business_entity=other_entity)

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"cash_account_id": str(wallet.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cash_account_id", response.data)

    def test_channel_account_of_another_company_is_404(self) -> None:
        wallet = CashAccountFactory()

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"cash_account_id": str(wallet.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.channel.refresh_from_db()
        self.assertIsNone(self.channel.cash_account_id)

    def test_non_admin_cannot_set_channel_cash_account(self) -> None:
        wallet = CashAccountFactory(company=self.company, business_entity=self.entity)
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"cash_account_id": str(wallet.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.channel.refresh_from_db()
        self.assertIsNone(self.channel.cash_account_id)

    def test_non_admin_can_still_edit_channel_without_touching_cash_account(self) -> None:
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"display_name": "Renamed"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_without_profile_sees_no_channels(self) -> None:
        self.client.force_authenticate(user=UserFactory())

        response = self.client.get("/marketplace-connections/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [])

    def test_non_admin_with_foreign_cash_account_id_gets_403_not_404(self) -> None:
        wallet = CashAccountFactory()
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"cash_account_id": str(wallet.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_moving_channel_to_another_entity_with_old_account_attached_is_400(self) -> None:
        wallet = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.channel.cash_account = wallet
        self.channel.save()
        other_entity = BusinessEntityFactory(company=self.company)
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        response = self.client.patch(
            f"/marketplace-connections/{self.channel.id}/",
            {"business_entity_id": str(other_entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cash_account_id", response.data)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.business_entity_id, self.entity.id)


class TestChannelSwitchedOffEntity(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.active = BusinessEntityFactory(company=self.company)
        self.inactive = BusinessEntityFactory(company=self.company, is_active=False)
        user = UserFactory()
        UserProfileFactory(user=user, company=self.company, role="admin")
        self.client.force_authenticate(user=user)

    def _body(self, entity: BusinessEntity) -> dict[str, str]:
        return {
            "platform": "SHOPEE",
            "display_name": "Shop",
            "business_entity_id": str(entity.id),
        }

    def test_new_channel_cannot_use_a_switched_off_entity(self) -> None:
        response = self.client.post(
            "/marketplace-connections/", self._body(self.inactive), format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(
            response.json(), {"business_entity_id": ["This business entity is switched off."]}
        )
        self.assertFalse(MarketplaceConnection.objects.exists())

    def test_channel_cannot_change_to_a_switched_off_entity(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.company, business_entity=self.active)

        response = self.client.patch(
            f"/marketplace-connections/{channel.id}/",
            {"business_entity_id": str(self.inactive.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual(
            response.json(), {"business_entity_id": ["This business entity is switched off."]}
        )
        channel.refresh_from_db()
        self.assertEqual(channel.business_entity_id, self.active.id)

    def test_channel_of_a_switched_off_entity_can_still_be_saved(self) -> None:
        channel = MarketplaceConnectionFactory(company=self.company, business_entity=self.inactive)
        url = f"/marketplace-connections/{channel.id}/"

        for method in (self.client.patch, self.client.put):
            response = method(url, self._body(self.inactive), format="json")

            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        channel.refresh_from_db()
        self.assertEqual(channel.display_name, "Shop")
        self.assertEqual(channel.business_entity_id, self.inactive.id)
