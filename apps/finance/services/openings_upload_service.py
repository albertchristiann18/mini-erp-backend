import re
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from django.contrib.auth.models import User
from django.core.files.uploadedfile import UploadedFile
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.exceptions import ValidationError

from apps.finance.models import CashAccount
from apps.finance.services.openings_service import SCALAR_LINES, save_openings
from apps.marketplace.models import BusinessEntity
from core.utils import round_decimal

SHEET_NAME = "financial position"
CASH_ACCOUNT_LABEL = re.compile(r"cash\s+-\s*(.*)", re.IGNORECASE)
ASSET_LINES = {
    "sales receivable",
    "upcoming inventory",
    "equipment",
    "loans given",
    "other receivable",
}
LIABILITY_LINES = {"other payable", "retained earnings"}
SCALAR_LABELS = {code.replace("_", " "): code for code in SCALAR_LINES}
NAMED_LABEL = re.compile(r"(loan|capital)(?:\s+-\s*|\s+)(.+)", re.IGNORECASE)
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_EXPANDED_BYTES = 200 * 1024 * 1024
ZIP_ENCRYPTION_FLAG = 1
AMOUNT_LIMIT = Decimal(10) ** 16


def _amount(value: object, label: str) -> Decimal:
    if type(value) not in (int, float):
        raise ValidationError({"file": f"{label} needs a saved numeric amount."})
    amount = Decimal(str(value))
    if not amount.is_finite() or abs(amount) >= AMOUNT_LIMIT:
        raise ValidationError({"file": f"{label} exceeds the supported amount range."})
    amount = round_decimal(amount, 2)
    if abs(amount) >= AMOUNT_LIMIT:
        raise ValidationError({"file": f"{label} exceeds the supported amount range."})
    return amount


def _label(value: object) -> str:
    return str(value).strip() if isinstance(value, str) else ""


def exceeds_expanded_size(archive: ZipFile) -> bool:
    return sum(member.file_size for member in archive.infolist()) > MAX_EXPANDED_BYTES


def _read_position(file: UploadedFile) -> tuple[Decimal, dict[str, Decimal], dict[str, Any]]:
    if file.size is None or file.size > MAX_UPLOAD_BYTES:
        raise ValidationError({"file": "The workbook exceeds 25 MB."})
    try:
        with ZipFile(file) as archive:
            if exceeds_expanded_size(archive):
                raise ValidationError({"file": "The expanded workbook exceeds 200 MB."})
            members = archive.infolist()
            if any(member.flag_bits & ZIP_ENCRYPTION_FLAG for member in members):
                raise ValidationError({"file": "Encrypted workbooks are not supported."})
        workbook = load_workbook(file, read_only=True, data_only=True, keep_links=False)
        try:
            names = [name for name in workbook.sheetnames if name.strip().casefold() == SHEET_NAME]
            if len(names) != 1:
                raise ValidationError({"file": "Provide one Financial Position sheet."})
            return _closing_balances(
                workbook[names[0]].iter_rows(max_row=256, max_col=32, values_only=True)
            )
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError, ValueError) as error:
        raise ValidationError({"file": "Provide a valid .xlsx workbook."}) from error


def _closing_balances(
    rows: Iterable[tuple[Any, ...]],
) -> tuple[Decimal, dict[str, Decimal], dict[str, Any]]:
    cash = None
    cash_breakdown: dict[str, Decimal] = {}
    seen_cash_names = set()
    lines: dict[str, Any] = {"loans": [], "capital": []}
    columns = None
    for row in rows:
        labels = [_label(cell).casefold() for cell in row]
        if columns is None:
            if "assets" in labels and "liabilities & equity" in labels:
                columns = labels.index("assets"), labels.index("liabilities & equity")
            continue
        asset, liability = columns
        if asset + 2 >= liability or liability + 2 >= len(row):
            raise ValidationError({"file": "Unsupported Financial Position column layout."})
        if labels[asset] == "cash":
            if cash is not None:
                raise ValidationError({"file": "Provide one closing Cash total."})
            cash = _amount(row[asset + 2], "Cash")
        cash_match = CASH_ACCOUNT_LABEL.fullmatch(_label(row[asset]))
        if cash_match:
            name = cash_match[1].strip()
            if not name:
                raise ValidationError({"file": "Each cash split row needs an account name."})
            if name.casefold() in seen_cash_names:
                raise ValidationError({"file": f"Duplicate cash account row: {name}."})
            seen_cash_names.add(name.casefold())
            cash_breakdown[name] = _amount(row[asset + 2], name)
        for index, allowed in ((asset, ASSET_LINES), (liability, LIABILITY_LINES)):
            label = labels[index]
            if label in allowed:
                code = SCALAR_LABELS[label]
                if code in lines:
                    raise ValidationError({"file": f"Duplicate closing row: {label}."})
                lines[code] = _amount(row[index + 2], label)
        match = NAMED_LABEL.fullmatch(_label(row[liability]))
        if match:
            kind = match[1].casefold()
            code = "loans" if kind == "loan" else "capital"
            who = match[2].strip()
            if not who or len(who) > 255:
                raise ValidationError({"file": "Loan and capital names must use 1–255 characters."})
            amount = _amount(row[liability + 2], f"{kind.capitalize()} amount")
            lines[code].append({"who": who, "amount": str(amount)})
        if labels[liability] == "total liabilities & equity":
            break
    else:
        raise ValidationError({"file": "The closing Financial Position section is incomplete."})
    if cash is None:
        raise ValidationError({"file": "Closing Cash row is missing from Financial Position."})
    return cash, cash_breakdown, lines


def _cash_allocations(
    entity: BusinessEntity,
    cash: Decimal,
    breakdown: dict[str, Decimal],
    cash_account: str | None,
) -> list[dict[str, Any]]:
    accounts = list(CashAccount.objects.filter(business_entity=entity, company=entity.company))
    if breakdown:
        if cash_account is not None:
            raise ValidationError(
                {"cash_account": "The workbook already assigns the cash balance."}
            )
        accounts_by_name: dict[str, list[CashAccount]] = defaultdict(list)
        for account in accounts:
            accounts_by_name[account.name.strip().casefold()].append(account)
        no_unique_match = [
            name for name in breakdown if len(accounts_by_name[name.casefold()]) != 1
        ]
        if no_unique_match:
            names = ", ".join(no_unique_match)
            raise ValidationError({"file": f"Cash account names without a unique match: {names}."})
        if sum(breakdown.values()) != cash:
            raise ValidationError(
                {"file": "The named cash balances must add up to the Cash total."}
            )
        return [
            {"account": str(accounts_by_name[name.casefold()][0].id), "amount": amount}
            for name, amount in breakdown.items()
        ]
    if cash_account is None:
        if len(accounts) != 1:
            raise ValidationError(
                {"cash_account": "Select a cash account for the entire Cash total."}
            )
        cash_account = str(accounts[0].id)
    elif cash_account not in {str(account.id) for account in accounts}:
        raise ValidationError(
            {"cash_account": "Select a cash account that belongs to this entity."}
        )
    return [{"account": cash_account, "amount": cash}]


def upload_openings(
    entity: BusinessEntity, period: str, file: UploadedFile, cash_account: str | None, user: User
) -> tuple[dict[str, Any], bool]:
    """Import the prior close. Split cash by adding `Cash - <account name>` rows under Assets."""
    cash, breakdown, lines = _read_position(file)
    accounts = _cash_allocations(entity, cash, breakdown, cash_account)
    return save_openings(entity, period, False, accounts, lines, user)
