from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.exceptions import NotFound, ValidationError

from apps.finance.models import ShopeeSaldoBalance
from apps.finance.services.openings_upload_service import (
    MAX_EXPANDED_BYTES,
    MAX_UPLOAD_BYTES,
    ZIP_ENCRYPTION_FLAG,
)
from apps.marketplace.models import BusinessEntity, MarketplaceConnection
from core.models import Company
from core.parsers.shopee_income_export import _amount
from core.parsers.shopee_order_export import order_time


@dataclass(frozen=True)
class SaldoRow:
    occurred_at: datetime
    balance: Decimal


def read_saldo(file: UploadedFile) -> tuple[str, list[SaldoRow]]:
    if file.size is None or file.size > MAX_UPLOAD_BYTES:
        raise ValidationError({"file": "The workbook exceeds 25 MB."})
    try:
        with ZipFile(file) as archive:
            members = archive.infolist()
            if sum(member.file_size for member in members) > MAX_EXPANDED_BYTES:
                raise ValidationError({"file": "The expanded workbook exceeds 200 MB."})
            if any(member.flag_bits & ZIP_ENCRYPTION_FLAG for member in members):
                raise ValidationError({"file": "Encrypted workbooks are not supported."})
        workbook = load_workbook(file, read_only=True, data_only=True, keep_links=False)
        try:
            if "Transaction Report" not in workbook.sheetnames:
                raise ValidationError({"file": "Missing Transaction Report sheet."})
            sheet = workbook["Transaction Report"]
            sheet.reset_dimensions()
            username = None
            headers = None
            result = []
            for number, row in enumerate(
                sheet.iter_rows(max_row=100001, max_col=257, values_only=True), start=1
            ):
                if number > 100000 or any(value is not None for value in row[256:]):
                    raise ValidationError({"file": "Unsupported workbook dimensions."})
                if headers is None:
                    for index, value in enumerate(row):
                        if not isinstance(value, str):
                            continue
                        label, separator, inline = value.partition(":")
                        if " ".join(label.casefold().split()) == "username (penjual)":
                            username = (
                                inline.strip()
                                if separator and inline.strip()
                                else next(
                                    (
                                        str(item).strip()
                                        for item in row[index + 1 :]
                                        if item is not None and str(item).strip() not in ("", ":")
                                    ),
                                    None,
                                )
                            )
                    required = ("Tanggal Transaksi", "Saldo Akhir")
                    if all(name in row for name in required):
                        if any(row.count(name) != 1 for name in required):
                            raise ValidationError({"file": "Duplicate balance headers."})
                        headers = tuple(row.index(name) for name in required)
                    continue
                if not any(value is not None for value in row):
                    continue
                timestamp, balance = (row[index] for index in headers)
                if timestamp is None or balance is None or balance == "":
                    raise ValidationError({"file": "Missing balance transaction value."})
                try:
                    occurred_at = order_time(timestamp)
                except (TypeError, OverflowError) as error:
                    raise ValidationError({"file": "Invalid balance date."}) from error
                result.append(SaldoRow(occurred_at, _amount(balance)))
            if not username or headers is None:
                raise ValidationError({"file": "Missing balance username or headers."})
            return username, result
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError, ValueError) as error:
        raise ValidationError({"file": "Provide a valid .xlsx workbook."}) from error


def balance_at_cutoff(rows: list[SaldoRow], start: datetime, cutoff: datetime) -> Decimal | None:
    eligible = (row for row in rows if start < row.occurred_at <= cutoff)
    latest = max(eligible, key=lambda row: row.occurred_at, default=None)
    return latest.balance if latest else None


def upload_saldo(company: Company, channel_id: str, file: UploadedFile) -> dict[str, int]:
    try:
        MarketplaceConnection.objects.get(pk=channel_id, company=company)
    except (MarketplaceConnection.DoesNotExist, ValueError) as error:
        raise NotFound("Sales channel not found.") from error
    username, rows = read_saldo(file)
    balances: dict[datetime, Decimal] = {}
    for row in rows:
        balances.setdefault(row.occurred_at, row.balance)
    with transaction.atomic():
        return _save_saldo(company, channel_id, username, balances)


def _save_saldo(
    company: Company, channel_id: str, username: str, balances: dict[datetime, Decimal]
) -> dict[str, int]:
    try:
        channel = (
            MarketplaceConnection.objects.select_for_update(of=("self",))
            .select_related(
                "business_entity__company", "cash_account__company", "cash_account__business_entity"
            )
            .get(pk=channel_id, company=company)
        )
    except (MarketplaceConnection.DoesNotExist, ValueError) as error:
        raise NotFound("Sales channel not found.") from error
    if (
        channel.platform != "SHOPEE"
        or not channel.is_active
        or channel.cash_account is None
        or channel.business_entity.company.pk != company.pk
        or channel.cash_account.company.pk != company.pk
        or channel.cash_account.business_entity.pk != channel.business_entity.pk
    ):
        raise ValidationError({"channel": "An active Shopee channel and wallet are required."})
    if not channel.shopee_seller_username or username != channel.shopee_seller_username:
        raise ValidationError({"file": "Seller username does not match the channel."})
    existing = ShopeeSaldoBalance.objects.filter(channel=channel, occurred_at__in=balances)
    updated = existing.count()
    existing.delete()
    ShopeeSaldoBalance.objects.bulk_create(
        [
            ShopeeSaldoBalance(
                company=company, channel=channel, occurred_at=moment, balance=balance
            )
            for moment, balance in balances.items()
        ]
    )
    return {"created": len(balances) - updated, "updated": updated, "held": 0, "mismatches": 0}


def saldo_prefills(
    company: Company, entity: BusinessEntity, start: datetime, cutoff: datetime
) -> dict[str, tuple[Decimal, bool]]:
    rows = (
        ShopeeSaldoBalance.objects.filter(
            company=company,
            channel__company=company,
            channel__business_entity=entity,
            channel__cash_account__company=company,
            channel__cash_account__business_entity=entity,
            occurred_at__lte=cutoff,
        )
        .select_related("channel__cash_account")
        .order_by("-occurred_at", "channel_id")
    )
    result: dict[str, tuple[Decimal, bool]] = {}
    for row in rows:
        account = row.channel.cash_account
        if account is not None:
            result.setdefault(str(account.pk), (row.balance, row.occurred_at > start))
    return result
