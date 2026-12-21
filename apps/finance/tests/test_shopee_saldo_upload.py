from datetime import datetime
from decimal import Decimal
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.finance.services.period_service import COMPANY_TZ
from apps.finance.services.shopee_saldo_upload_service import (
    balance_at_cutoff,
    read_saldo,
    saldo_prefills,
)
from apps.finance.tests.factories import CashAccountFactory
from apps.marketplace.tests.factories import MarketplaceConnectionFactory
from core.factories import UserProfileFactory


def workbook(username: bool = True) -> SimpleUploadedFile:
    book = Workbook()
    sheet = book.active
    sheet.title = "Transaction Report"
    if username:
        sheet.append(["Username (Penjual)", ":", "shop"])
    sheet.append(["Tanggal Transaksi", "Saldo Akhir"])
    sheet.append(["2026-12-02 12:00:00", 90])
    sheet.append(["2026-11-30 09:00:00", 70])
    sheet.append(["2026-11-30 09:00:00", 60])
    sheet.append(["2026-10-31 09:00:00", 50])
    data = BytesIO()
    book.save(data)
    return SimpleUploadedFile("saldo.xlsx", data.getvalue())


def test_balance_uses_first_file_row_at_latest_eligible_timestamp() -> None:
    username, rows = read_saldo(workbook())
    start = datetime(2026, 10, 31, 9, tzinfo=COMPANY_TZ)
    cutoff = datetime(2026, 11, 30, 9, tzinfo=COMPANY_TZ)
    assert username == "shop"
    assert balance_at_cutoff(rows, start, cutoff) == Decimal("70")
    assert balance_at_cutoff(rows, start, start) is None


def test_balance_requires_username() -> None:
    with pytest.raises(ValidationError):
        read_saldo(workbook(username=False))


def test_balance_rejects_invalid_transaction_date() -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "Transaction Report"
    sheet.append(["Username (Penjual)", "shop"])
    sheet.append(["Tanggal Transaksi", "Saldo Akhir"])
    sheet.append(["invalid", 10])
    data = BytesIO()
    book.save(data)
    with pytest.raises(ValidationError):
        read_saldo(SimpleUploadedFile("saldo.xlsx", data.getvalue()))


class SaldoUploadAPITest(APITestCase):
    def test_seller_match_persists_prefill_and_mismatch_is_rejected(self) -> None:
        profile = UserProfileFactory(role="finance")
        self.client.force_authenticate(user=profile.user)
        channel = MarketplaceConnectionFactory(
            company=profile.company, shopee_seller_username="shop"
        )
        wallet = CashAccountFactory(
            company=profile.company, business_entity=channel.business_entity
        )
        channel.cash_account = wallet
        channel.save(update_fields=["cash_account"])
        url = "/finance/uploads/shopee/saldo/"
        response = self.client.post(
            url, {"channel": str(channel.pk), "file": workbook()}, format="multipart"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["created"], 3)
        start = datetime(2026, 10, 31, 9, tzinfo=COMPANY_TZ)
        cutoff = datetime(2026, 11, 30, 9, tzinfo=COMPANY_TZ)
        self.assertEqual(
            saldo_prefills(profile.company, channel.business_entity, start, cutoff),
            {str(wallet.pk): (Decimal("70"), True)},
        )
        self.assertEqual(
            saldo_prefills(
                profile.company,
                channel.business_entity,
                datetime(2026, 12, 1, tzinfo=COMPANY_TZ),
                datetime(2026, 12, 1, 12, tzinfo=COMPANY_TZ),
            ),
            {str(wallet.pk): (Decimal("70"), False)},
        )
        channel.shopee_seller_username = "different"
        channel.save(update_fields=["shopee_seller_username"])
        response = self.client.post(
            url, {"channel": str(channel.pk), "file": workbook()}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)
