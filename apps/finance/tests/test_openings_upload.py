from decimal import Decimal
from io import BytesIO
from zipfile import ZipFile

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APITestCase

from apps.finance.tests.factories import CashAccountFactory
from apps.marketplace.tests.factories import BusinessEntityFactory
from core.factories import UserProfileFactory


def workbook_upload(
    cash: int | Decimal | str = Decimal("1200.10"),
    split: tuple[tuple[str, int], ...] = (),
    *,
    complete: bool = True,
    loan_amount: int | str = 700,
    capital_amount: int | str = 600,
) -> SimpleUploadedFile:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Financial Position "
    sheet.append(["", "Example Brand"])
    sheet.append(["", "Balance Sheet"])
    sheet.append(["", "ASSETS", None, None, "LIABILITIES & EQUITY"])
    sheet.append(["", "Cash", None, cash, "Loan Alex", None, loan_amount])
    for name, amount in split:
        sheet.append(["", f"Cash - {name}", None, amount])
    sheet.append(["", "Inventory", None, "=1+1"])
    sheet.append(["", "Upcoming Inventory", None, 400, "Capital - Taylor", None, capital_amount])
    sheet.append(["", "Total Current Assets", None, 1800, "Retained Earnings", None, -100])
    sheet.append(["", "TOTAL ASSETS", None, 1800])
    if complete:
        sheet.append(["", None, None, None, "TOTAL LIABILITIES & EQUITY", None, 1200])
    sheet.append(["", "History Transaction (Asset)"])
    sheet.append(["", "Cash", None, 800])
    file = BytesIO()
    workbook.save(file)
    return SimpleUploadedFile("previous.xlsx", file.getvalue())


class OpeningsUploadAPITest(APITestCase):
    def setUp(self) -> None:
        admin = UserProfileFactory(role="admin")
        self.entity = BusinessEntityFactory(company=admin.company)
        self.bank = CashAccountFactory(
            company=admin.company, business_entity=self.entity, name="Bank"
        )
        self.client.force_authenticate(user=admin.user)

    def _post(self, **overrides: object) -> Response:
        body: dict[str, object] = {
            "entity": str(self.entity.id),
            "period": "2025-06",
            "file": workbook_upload(),
        }
        body.update(overrides)
        return self.client.post("/finance/openings/upload/", body, format="multipart")

    def test_upload_uses_the_closing_rows_and_saves_to_the_only_cash_account(self) -> None:
        response = self._post()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.data["accounts"], [{"account": str(self.bank.id), "amount": "1200.10"}]
        )
        self.assertEqual(
            response.data["lines"],
            {
                "sales_receivable": "0.00",
                "upcoming_inventory": "400.00",
                "equipment": "0.00",
                "loans_given": "0.00",
                "other_receivable": "0.00",
                "other_payable": "0.00",
                "retained_earnings": "-100.00",
                "loans": [{"who": "Alex", "amount": "700.00"}],
                "capital": [{"who": "Taylor", "amount": "600.00"}],
            },
        )
        self.assertEqual(
            self.client.get(f"/finance/openings/?entity={self.entity.id}").data, response.data
        )

    def test_fresh_start_can_replace_uploaded_openings_before_the_first_close(self) -> None:
        self.assertEqual(self._post().status_code, status.HTTP_201_CREATED)

        response = self.client.post(
            "/finance/openings/",
            {"entity": str(self.entity.id), "period": "2025-05", "fresh_start": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["period"], "2025-05")
        self.assertEqual(
            response.data["accounts"], [{"account": str(self.bank.id), "amount": "0.00"}]
        )
        self.assertEqual(response.data["lines"]["retained_earnings"], "0.00")
        self.assertEqual(response.data["lines"]["loans"], [])
        self.assertEqual(
            self.client.get(f"/finance/openings/?entity={self.entity.id}").data, response.data
        )

    def test_upload_requires_selection_for_aggregate_cash_with_multiple_accounts(self) -> None:
        wallet = CashAccountFactory(
            company=self.entity.company, business_entity=self.entity, name="Wallet"
        )
        self.assertEqual(self._post().status_code, status.HTTP_400_BAD_REQUEST)

        other_account = CashAccountFactory()
        self.assertEqual(
            self._post(cash_account=str(other_account.id)).status_code, status.HTTP_400_BAD_REQUEST
        )
        response = self._post(cash_account=str(wallet.id))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            {account["account"]: account["amount"] for account in response.data["accounts"]},
            {str(self.bank.id): "0.00", str(wallet.id): "1200.10"},
        )

    def test_upload_assigns_named_balances_after_reconciling_to_the_cash_total(self) -> None:
        wallet = CashAccountFactory(
            company=self.entity.company, business_entity=self.entity, name="Wallet"
        )
        response = self._post(file=workbook_upload(1200, (("Bank", 300), ("Wallet", 900))))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            {account["account"]: account["amount"] for account in response.data["accounts"]},
            {str(self.bank.id): "300.00", str(wallet.id): "900.00"},
        )
        mismatch = self._post(file=workbook_upload(1200, (("Bank", 300), ("Wallet", 800))))
        self.assertEqual(mismatch.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(f"/finance/openings/?entity={self.entity.id}").data, response.data
        )

    def test_upload_lists_cash_names_without_a_match_in_the_entity(self) -> None:
        other_entity = BusinessEntityFactory(company=self.entity.company)
        CashAccountFactory(company=self.entity.company, business_entity=other_entity, name="Wallet")
        response = self._post(file=workbook_upload(1200, (("Wallet", 600), ("Other", 600))))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Wallet", str(response.data["file"]))
        self.assertIn("Other", str(response.data["file"]))

    def test_upload_rejects_another_company_entity(self) -> None:
        response = self._post(entity=str(BusinessEntityFactory().id))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_upload_rejects_periods_without_representable_cutoffs(self) -> None:
        for period in ("0000-12", "0001-01"):
            with self.subTest(period=period):
                response = self._post(period=period)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("period", response.data)

        read = self.client.get(f"/finance/openings/?entity={self.entity.id}")
        self.assertFalse(read.data["has_openings"])

    def test_upload_omits_names_from_invalid_loan_and_capital_amount_errors(self) -> None:
        for file, message in (
            (workbook_upload(loan_amount="=1+1"), "Loan amount needs a saved numeric amount."),
            (
                workbook_upload(capital_amount="=1+1"),
                "Capital amount needs a saved numeric amount.",
            ),
        ):
            with self.subTest(message=message):
                response = self._post(file=file)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["file"], message)

    def test_upload_requires_an_admin(self) -> None:
        staff = UserProfileFactory(company=self.entity.company, role="staff")
        self.client.force_authenticate(user=staff.user)

        self.assertEqual(self._post().status_code, status.HTTP_403_FORBIDDEN)

    def test_upload_rejects_oversized_request_before_parsing_multipart(self) -> None:
        response = self.client.generic(
            "POST",
            "/finance/openings/upload/",
            b"invalid multipart body",
            content_type="multipart/form-data",
            CONTENT_LENGTH=str(26 * 1024 * 1024),
        )

        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    def test_upload_rejects_an_archive_marked_as_encrypted(self) -> None:
        file = BytesIO()
        with ZipFile(file, "w") as archive:
            manifest = "[Content_Types].xml"
            archive.writestr(manifest, "")
            archive.getinfo(manifest).flag_bits |= 1  # ZIP encryption flag.

        response = self._post(file=SimpleUploadedFile("encrypted.xlsx", file.getvalue()))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["file"], "Encrypted workbooks are not supported.")

    def test_upload_rejects_invalid_workbooks_and_formulas_without_saved_amounts(self) -> None:
        for file in (
            SimpleUploadedFile("invalid.xlsx", b"invalid"),
            workbook_upload("=1+1"),
            workbook_upload(complete=False),
            workbook_upload(1200, (("", 1200),)),
        ):
            with self.subTest(file=file.name):
                self.assertEqual(self._post(file=file).status_code, status.HTTP_400_BAD_REQUEST)
