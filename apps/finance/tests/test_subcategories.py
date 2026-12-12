from rest_framework import status
from rest_framework.test import APITestCase

from apps.finance.models import RecapCategory, Subcategory
from apps.finance.tests.factories import RecapTransactionFactory, SubcategoryFactory
from core.factories import CompanyFactory, UserFactory, UserProfileFactory

URL = "/finance/subcategories/"


class SubcategoryAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.user = UserFactory()
        UserProfileFactory(user=self.user, company=self.company, role="finance")
        self.client.force_authenticate(user=self.user)

    def test_finance_user_creates_subcategory_under_a_category(self) -> None:
        response = self.client.post(URL, {"category": "MARKETING", "name": "KOL"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["category"], "MARKETING")
        self.assertEqual(response.data["name"], "KOL")
        self.assertTrue(response.data["is_active"])
        self.assertEqual(Subcategory.objects.get().company_id, self.company.id)

    def test_duplicate_name_in_same_category_is_rejected(self) -> None:
        SubcategoryFactory(company=self.company, category=RecapCategory.MARKETING, name="KOL")

        response = self.client.post(URL, {"category": "MARKETING", "name": "KOL"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_same_name_in_another_category_is_allowed(self) -> None:
        SubcategoryFactory(company=self.company, category=RecapCategory.MARKETING, name="Misc")

        response = self.client.post(URL, {"category": "OPERATIONAL", "name": "Misc"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_transfer_has_no_subcategories(self) -> None:
        response = self.client.post(URL, {"category": "TRANSFER", "name": "X"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_filters_by_category_and_active_and_hides_other_company(self) -> None:
        keep = SubcategoryFactory(company=self.company, category=RecapCategory.SALARY)
        SubcategoryFactory(company=self.company, category=RecapCategory.MARKETING)
        SubcategoryFactory(company=self.company, category=RecapCategory.SALARY, is_active=False)
        SubcategoryFactory(category=RecapCategory.SALARY)

        response = self.client.get(f"{URL}?category=SALARY&is_active=true")

        self.assertEqual([r["id"] for r in response.data["results"]], [str(keep.id)])

    def test_rename_and_deactivate(self) -> None:
        sub = SubcategoryFactory(company=self.company, name="Old")

        renamed = self.client.patch(f"{URL}{sub.id}/", {"name": "New"}, format="json")
        deactivated = self.client.patch(f"{URL}{sub.id}/", {"is_active": False}, format="json")

        self.assertEqual(renamed.status_code, status.HTTP_200_OK)
        self.assertEqual(deactivated.status_code, status.HTTP_200_OK)
        sub.refresh_from_db()
        self.assertEqual(sub.name, "New")
        self.assertFalse(sub.is_active)

    def test_rename_to_an_existing_name_is_rejected(self) -> None:
        SubcategoryFactory(company=self.company, category=RecapCategory.OPERATIONAL, name="Rent")
        sub = SubcategoryFactory(
            company=self.company, category=RecapCategory.OPERATIONAL, name="Other"
        )

        response = self.client.patch(f"{URL}{sub.id}/", {"name": "Rent"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_category_cannot_change(self) -> None:
        sub = SubcategoryFactory(company=self.company, category=RecapCategory.OPERATIONAL)

        self.client.patch(f"{URL}{sub.id}/", {"category": "SALARY"}, format="json")

        sub.refresh_from_db()
        self.assertEqual(sub.category, RecapCategory.OPERATIONAL)

    def test_unused_subcategory_can_be_deleted(self) -> None:
        sub = SubcategoryFactory(company=self.company)

        response = self.client.delete(f"{URL}{sub.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Subcategory.objects.exists())

    def test_used_subcategory_cannot_be_deleted_only_deactivated(self) -> None:
        sub = SubcategoryFactory(company=self.company)
        RecapTransactionFactory(company=self.company, subcategory=sub, category=sub.category)

        response = self.client.delete(f"{URL}{sub.id}/")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(Subcategory.objects.filter(id=sub.id).exists())

    def test_only_admin_and_finance_write_others_read(self) -> None:
        sub = SubcategoryFactory(company=self.company)
        viewer = UserFactory()
        UserProfileFactory(user=viewer, company=self.company, role="viewer")
        self.client.force_authenticate(user=viewer)

        read = self.client.get(URL)
        create = self.client.post(URL, {"category": "SALARY", "name": "X"}, format="json")
        patch = self.client.patch(f"{URL}{sub.id}/", {"name": "Y"}, format="json")
        delete = self.client.delete(f"{URL}{sub.id}/")

        self.assertEqual(read.status_code, status.HTTP_200_OK)
        self.assertEqual(create.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(patch.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(delete.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_can_write(self) -> None:
        admin = UserFactory()
        UserProfileFactory(user=admin, company=self.company, role="admin")
        self.client.force_authenticate(user=admin)

        response = self.client.post(URL, {"category": "SALARY", "name": "X"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_other_company_subcategory_is_404_on_every_detail_call(self) -> None:
        foreign = SubcategoryFactory()
        url = f"{URL}{foreign.id}/"

        self.assertEqual(
            self.client.patch(url, {"name": "x"}, format="json").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_404_NOT_FOUND)
