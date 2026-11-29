from rest_framework import status
from rest_framework.test import APITestCase

from core.factories import CompanyFactory, UserFactory, UserProfileFactory


class CompanyCutoffAPITest(APITestCase):
    def setUp(self) -> None:
        self.company = CompanyFactory()
        self.other_company = CompanyFactory(cutoff_day=10)
        self.admin = UserFactory()
        UserProfileFactory(user=self.admin, company=self.company, role="admin")
        self.client.force_authenticate(user=self.admin)

    def test_admin_sets_cutoff_and_reads_it_back(self) -> None:
        response = self.client.put(
            "/finance/cutoff/", {"cutoff_day": 20, "cutoff_time": "21:30:00"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        read = self.client.get("/finance/cutoff/")
        self.assertEqual(read.data["cutoff_day"], 20)
        self.assertEqual(read.data["cutoff_time"], "21:30:00")
        self.assertEqual(read.data["accounting_basis"], "ACCRUAL")

    def test_cutoff_day_29_is_rejected(self) -> None:
        response = self.client.put(
            "/finance/cutoff/", {"cutoff_day": 29, "cutoff_time": "22:00:00"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cutoff_day", response.data)

    def test_accounting_basis_other_than_accrual_is_rejected(self) -> None:
        response = self.client.put(
            "/finance/cutoff/",
            {"cutoff_day": 25, "cutoff_time": "22:00:00", "accounting_basis": "CASH"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_non_admin_cannot_change_cutoff_but_can_read_it(self) -> None:
        viewer = UserFactory()
        UserProfileFactory(user=viewer, company=self.company, role="finance")
        self.client.force_authenticate(user=viewer)

        write = self.client.put(
            "/finance/cutoff/", {"cutoff_day": 20, "cutoff_time": "21:30:00"}, format="json"
        )
        read = self.client.get("/finance/cutoff/")

        self.assertEqual(write.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(read.status_code, status.HTTP_200_OK)

    def test_cutoff_update_never_touches_another_company(self) -> None:
        # The endpoint has no scope id, so "cross-company" means the other company is untouched.
        self.client.put(
            "/finance/cutoff/", {"cutoff_day": 20, "cutoff_time": "21:30:00"}, format="json"
        )

        self.other_company.refresh_from_db()
        self.assertEqual(self.other_company.cutoff_day, 10)
