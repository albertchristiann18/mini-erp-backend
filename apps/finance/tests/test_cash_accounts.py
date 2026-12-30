from rest_framework import status
from rest_framework.test import APITestCase

from apps.finance.models import CashAccount
from apps.finance.tests.factories import CashAccountFactory
from apps.marketplace.tests.factories import (
    BusinessEntityFactory,
    MarketplaceConnectionFactory,
)
from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class CashAccountAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.entity = BusinessEntityFactory(company=self.company)
        self.admin = UserFactory()
        UserProfileFactory(user=self.admin, company=self.company, role="admin")
        self.client.force_authenticate(user=self.admin)

    def test_admin_creates_cash_account_owned_by_entity(self) -> None:
        response = self.client.post(
            "/finance/cash-accounts/",
            {
                "name": "BCA Main",
                "account_number": "123",
                "business_entity_id": str(self.entity.id),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["business_entity_id"], str(self.entity.id))
        self.assertTrue(response.data["is_active"])
        self.assertEqual(CashAccount.objects.get().company_id, self.company.id)

    def test_account_number_is_optional(self) -> None:
        response = self.client.post(
            "/finance/cash-accounts/",
            {"name": "Cash box", "business_entity_id": str(self.entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["account_number"], "")

    def test_list_returns_only_own_company_accounts_and_filters_by_entity(self) -> None:
        mine = CashAccountFactory(company=self.company, business_entity=self.entity)
        CashAccountFactory(company=self.company)
        CashAccountFactory()

        everything = self.client.get("/finance/cash-accounts/")
        filtered = self.client.get(f"/finance/cash-accounts/?entity={self.entity.id}")

        self.assertEqual(len(everything.data["results"]), 2)
        self.assertEqual([a["id"] for a in filtered.data["results"]], [str(mine.id)])

    def test_admin_archives_account_by_setting_inactive(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.entity)

        response = self.client.patch(
            f"/finance/cash-accounts/{account.id}/", {"is_active": False}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        account.refresh_from_db()
        self.assertFalse(account.is_active)

    def test_account_cannot_move_to_another_entity(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        other_entity = BusinessEntityFactory(company=self.company)

        response = self.client.patch(
            f"/finance/cash-accounts/{account.id}/",
            {"business_entity_id": str(other_entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_new_account_cannot_belong_to_a_switched_off_entity(self) -> None:
        self.entity.is_active = False
        self.entity.save()

        response = self.client.post(
            "/finance/cash-accounts/",
            {"name": "BCA Main", "business_entity_id": str(self.entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(), {"business_entity_id": ["This business entity is switched off."]}
        )
        self.assertFalse(CashAccount.objects.exists())

    def test_account_of_a_switched_off_entity_can_still_be_edited(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        self.entity.is_active = False
        self.entity.save()

        response = self.client.patch(
            f"/finance/cash-accounts/{account.id}/",
            {"name": "Renamed", "business_entity_id": str(self.entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        account.refresh_from_db()
        self.assertEqual(account.name, "Renamed")

    def test_unreferenced_account_can_be_deleted(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.entity)

        response = self.client.delete(f"/finance/cash-accounts/{account.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_account_linked_to_a_sales_channel_cannot_be_deleted(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        MarketplaceConnectionFactory(
            company=self.company, business_entity=self.entity, cash_account=account
        )

        response = self.client.delete(f"/finance/cash-accounts/{account.id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(CashAccount.objects.filter(id=account.id).exists())

    def test_non_admin_can_read_but_not_write(self) -> None:
        account = CashAccountFactory(company=self.company, business_entity=self.entity)
        finance = UserFactory()
        UserProfileFactory(user=finance, company=self.company, role="finance")
        self.client.force_authenticate(user=finance)

        read = self.client.get("/finance/cash-accounts/")
        create = self.client.post(
            "/finance/cash-accounts/",
            {"name": "X", "business_entity_id": str(self.entity.id)},
            format="json",
        )
        patch = self.client.patch(
            f"/finance/cash-accounts/{account.id}/", {"name": "Y"}, format="json"
        )
        delete = self.client.delete(f"/finance/cash-accounts/{account.id}/")

        self.assertEqual(read.status_code, status.HTTP_200_OK)
        self.assertEqual(create.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(patch.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(delete.status_code, status.HTTP_403_FORBIDDEN)

    def test_other_company_account_is_404_on_every_detail_call(self) -> None:
        foreign = CashAccountFactory()
        url = f"/finance/cash-accounts/{foreign.id}/"

        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(url, {"name": "x"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_404_NOT_FOUND)

    def test_malformed_entity_filter_is_404_not_500(self) -> None:
        response = self.client.get("/finance/cash-accounts/?entity=garbage")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_malformed_entity_in_body_is_404_not_500(self) -> None:
        response = self.client.post(
            "/finance/cash-accounts/",
            {"name": "X", "business_entity_id": "garbage"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_without_profile_is_403_not_500(self) -> None:
        self.client.force_authenticate(user=UserFactory())

        response = self.client.get("/finance/cash-accounts/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_creating_account_for_other_company_entity_is_404(self) -> None:
        foreign_entity = BusinessEntityFactory()

        response = self.client.post(
            "/finance/cash-accounts/",
            {"name": "Sneaky", "business_entity_id": str(foreign_entity.id)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(CashAccount.objects.exists())
