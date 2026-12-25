import calendar
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any, Literal, overload
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from apps.finance.models import PeriodClose
from apps.finance.services.openings_upload_service import MAX_EXPANDED_BYTES, MAX_UPLOAD_BYTES
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.finance.services.workbook_archive import WorkbookArchiveError, read_workbook_archive
from apps.marketplace.models import BusinessEntity
from core.models import Company

SHEETS = (
    "P&L Performance",
    "Sales & Expenses",
    "Income Statement",
    "Financial Position",
    "Recap transaction",
    "COGS Endorse",
    "COGS Sales",
)
MAX_ROWS = 100000
AMOUNT_LIMIT = Decimal(10) ** 16


class HistoricalWorkbookError(ValueError):
    pass


@overload
def _amount(value: Any, required: Literal[True]) -> str: ...


@overload
def _amount(value: Any, required: Literal[False] = False) -> str | None: ...


def _amount(value: Any, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if type(value) not in (int, float):
        raise HistoricalWorkbookError("Workbook contains an invalid or uncached amount")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or abs(amount) >= AMOUNT_LIMIT:
            raise HistoricalWorkbookError("Workbook amount is outside the supported range")
        return str(amount)
    except InvalidOperation as error:
        raise HistoricalWorkbookError("Workbook contains an invalid amount") from error


def _text(value: Any) -> str | None:
    return str(value).strip() if value is not None else None


def _date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return (value.replace(tzinfo=COMPANY_TZ) if timezone.is_naive(value) else value).isoformat()
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=COMPANY_TZ).isoformat()
    return None


def _rows(sheet: Any, columns: int) -> list[tuple[Any, ...]]:
    rows = []
    for number, cells in enumerate(sheet.iter_rows(max_col=columns), 1):
        if number > MAX_ROWS:
            raise HistoricalWorkbookError("Workbook sheet exceeds the row limit")
        rows.append(tuple(cell.value for cell in cells))
    return rows


def _label(value: Any) -> str:
    return (_text(value) or "").casefold()


def _id(entity: BusinessEntity, period: str, sheet: str, number: int) -> str:
    return f"retroloaded:{entity.pk}:{period}:{sheet}:{number}"


def _category(*values: Any) -> str | None:
    categories = {
        "sales": "SALES",
        "marketing": "MARKETING",
        "salary": "SALARY",
        "ops": "OPERATIONAL",
        "operational": "OPERATIONAL",
        "others": "OTHERS",
        "other": "OTHERS",
        "order": "ORDER",
        "shipping": "SHIPPING",
        "tax": "TAX",
        "loan": "LOAN",
        "interest": "LOAN_INTEREST",
        "equity": "EQUITY",
    }
    for value in values:
        words = re.findall(r"[a-z]+", _label(value))
        for word in reversed(words):
            if word in categories:
                return categories[word]
    return None


def _parse(book: Any, company: Company, entity: BusinessEntity, period: str) -> dict[str, Any]:
    names = {}
    for name in SHEETS:
        matches = [item for item in book.sheetnames if item.strip().casefold() == name.casefold()]
        if len(matches) != 1:
            raise HistoricalWorkbookError(f"Missing or ambiguous {name} sheet")
        names[name] = matches[0]
    sheets = {name: _rows(book[actual], 20) for name, actual in names.items()}
    position_rows = sheets["Financial Position"]
    if len(position_rows) < 5:
        raise HistoricalWorkbookError("Financial Position period is missing")
    period_label = _label(position_rows[4][1])
    month_names = {
        calendar.month_name[int(period[5:])].casefold(),
        calendar.month_abbr[int(period[5:])].casefold(),
    }
    if period[:4] not in period_label or not any(
        re.search(rf"\b{month}\b", period_label) for month in month_names
    ):
        raise HistoricalWorkbookError("Workbook belongs to a different month")
    for name, headers in (
        ("Recap transaction", ("month", "date", "detail", "final group", "group 1", "value")),
        ("COGS Endorse", ("month", "to", "item", "cogs")),
        ("COGS Sales", ("sku", "order id", "cogs", "qty", "marketplace")),
    ):
        if (
            not sheets[name]
            or tuple(_label(value) for value in sheets[name][0][: len(headers)]) != headers
        ):
            raise HistoricalWorkbookError(f"Invalid {name} header")
    performance = sheets["P&L Performance"]
    if (
        len(performance) < 6
        or [_label(value) for value in performance[4][1:8]]
        != ["month", "sales", "cogs", "expense & interest", "p/l", "p/l %", "growth vs lm"]
        or [_label(value) for value in performance[4][9:19]]
        != [
            "month",
            "cogs sales %",
            "cogs endorse %",
            "marketing %",
            "salary %",
            "ops %",
            "tax %",
            "loan %",
            "others %",
            "p/l %",
        ]
    ):
        raise HistoricalWorkbookError("Invalid P&L Performance header")
    matches = [
        row for row in performance[5:] if _date(row[1]) and row[1].strftime("%Y-%m") == period
    ]
    if len(matches) != 1:
        raise HistoricalWorkbookError("Workbook does not contain exactly one requested month")
    row = matches[0]
    net = Decimal(_amount(row[2], True))
    values: dict[str, str | None] = {
        key: _amount(row[index], True)
        for key, index in (("net", 2), ("cogs", 3), ("exp_interest", 4), ("pl", 5))
    }
    values["growth"] = _amount(row[7])
    ratio_rows = [
        item for item in performance[5:] if _date(item[9]) and item[9].strftime("%Y-%m") == period
    ]
    if len(ratio_rows) != 1:
        raise HistoricalWorkbookError("Workbook does not contain the requested month ratios")
    ratios = ratio_rows[0]
    for key, index in (
        ("cogs_sales", 10),
        ("cogs_endorse", 11),
        ("marketing", 12),
        ("salary", 13),
        ("operational", 14),
        ("interest", 16),
        ("other_expense", 17),
    ):
        values[key] = str(Decimal(_amount(ratios[index], True)) * net)

    income_labels = {
        "sales": ("net", "Net Revenue"),
        "cost of goods sold (cogs)": ("cogs", "COGS"),
        "gross profit": ("gross_profit", "Gross Profit"),
        "operational expenses": ("OPERATIONAL", "Operational"),
        "marketing expenses": ("MARKETING", "Marketing"),
        "salary expenses": ("SALARY", "Salary"),
        "other expenses": ("OTHERS", "Other"),
        "ebit (earnings before interest & tax)": ("ebit", "EBIT"),
        "loan interest expense": ("LOAN_INTEREST", "Loan Interest"),
        "net income": ("net_profit", "Net Profit"),
    }
    income: list[dict[str, Any]] = [{"key": "gross", "label": "Gross Revenue", "amount": None}]
    for source in sheets["Income Statement"]:
        label = _label(source[1])
        if label in income_labels:
            key, name = income_labels[label]
            amount = _amount(
                source[2] if key in {"OPERATIONAL", "MARKETING", "SALARY", "OTHERS"} else source[3],
                True,
            )
            income.append({"key": key, "label": name, "amount": amount})
        elif label and (type(source[2]) in (int, float) or type(source[3]) in (int, float)):
            income.append(
                {
                    "key": f"source_{re.sub(r'[^a-z0-9]+', '_', label).strip('_')}",
                    "label": _text(source[1]),
                    "amount": _amount(source[2] if source[2] is not None else source[3], True),
                }
            )
    if not {"net", "cogs", "gross_profit", "ebit", "net_profit"}.issubset(
        {item["key"] for item in income}
    ):
        raise HistoricalWorkbookError("Income Statement is incomplete")

    sales = sheets["Sales & Expenses"]
    channels = []
    if len(sales) < 7:
        raise HistoricalWorkbookError("Sales & Expenses is incomplete")
    for index in (1, 4, 7):
        label = _text(sales[4][index]) or ""
        if label and sales[4][index + 1] is not None:
            channels.append(
                {
                    "entity": str(entity.pk),
                    "channel": label.upper(),
                    "label": label,
                    "gross": None,
                    "refunds": None,
                    "seller_vouchers": None,
                    "marketplace_fee": {"total": None, "items": []},
                    "pph22": None,
                    "return_cost": None,
                    "net": _amount(sales[4][index + 1], True),
                }
            )
    for key, index in (("cogs_sales", 5), ("cogs_endorse", 6)):
        if (
            _label(sales[index][10]).startswith(key.replace("_", " "))
            and sales[index][11] is not None
        ):
            values[key] = _amount(sales[index][11], True)
    for key, category in (
        ("operational", "OPERATIONAL"),
        ("marketing", "MARKETING"),
        ("salary", "SALARY"),
        ("other_expense", "OTHERS"),
        ("interest", "LOAN_INTEREST"),
    ):
        match = next((item for item in income if item["key"] == category), None)
        if match:
            values[key] = match["amount"]

    recap = []
    for number, source in enumerate(sheets["Recap transaction"][1:], 2):
        if all(value is None for value in source[:7]):
            continue
        recap_amount = _amount(source[5], True)
        recap_category = _category(source[4], source[3])
        group_direction = next(
            (
                direction_match.group(1).upper()
                for value in (source[3], source[4])
                if (direction_match := re.match(r"^(in|out)(?:\b|\s*\()", _label(value)))
            ),
            None,
        )
        direction = group_direction or ("OUT" if Decimal(recap_amount) < 0 else "IN")
        recap.append(
            {
                "id": _id(entity, period, "recap", number),
                "entity": str(entity.pk),
                "occurred_at": _date(source[1]),
                "label": _text(source[2]),
                "category": recap_category,
                "subcategory": None,
                "subcategory_name": None,
                "report_line": None,
                "direction": direction,
                "amount": str(abs(Decimal(recap_amount))),
                "cash_account": None,
                "is_system": True,
                "transfer_pair": None,
                "purpose": None,
                "counterparty_entity": None,
                "source_final_group": _text(source[3]),
                "source_group_1": _text(source[4]),
                "remarks": _text(source[6]),
                "status": "CLOSED",
            }
        )
    expenses = []
    for category, label in (
        ("OPERATIONAL", "Operational"),
        ("MARKETING", "Marketing"),
        ("SALARY", "Salary"),
        ("OTHERS", "Other"),
        ("LOAN_INTEREST", "Loan Interest"),
    ):
        match = next((item for item in income if item["key"] == category), None)
        members = [item for item in recap if item["category"] == category]
        expenses.append(
            {
                "category": label,
                "total": match["amount"] if match else None,
                "subcategories": [
                    {
                        "id": None,
                        "name": label,
                        "total": match["amount"] if match else None,
                        "rows": members,
                    }
                ]
                if members
                else [],
            }
        )

    if not any(
        _label(row[1]) == "assets" and _label(row[4]) == "liabilities & equity"
        for row in position_rows
    ):
        raise HistoricalWorkbookError("Invalid Financial Position header")
    asset_keys = {
        "cash": "cash",
        "inventory": "inventory",
        "upcoming inventory": "upcoming_inventory",
        "sales receivable": "sales_receivable",
        "equipment": "equipment",
        "loans given": "loans_given",
        "other receivable": "other_receivable",
        "total assets": "total",
    }
    liability_keys = {
        "other payable": "other_payable",
        "retained earnings": "retained_earnings",
        "total liabilities & equity": "total",
    }
    assets: list[dict[str, Any]] = []
    liabilities: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, str]]] = {"loans": [], "capital": []}
    for source in position_rows:
        for col, mapping, target in ((1, asset_keys, assets), (4, liability_keys, liabilities)):
            label = _label(source[col])
            if label in mapping:
                target.append(
                    {
                        "key": mapping[label],
                        "label": _text(source[col]),
                        "amount": _amount(source[col + 2]),
                    }
                )
            elif label.startswith("total ") and type(source[col + 2]) in (int, float):
                target.append(
                    {
                        "key": f"source_{len(target)}",
                        "label": _text(source[col]),
                        "amount": _amount(source[col + 2], True),
                    }
                )
        label = _label(source[4])
        for prefix, group in (("loan ", "loans"), ("capital ", "capital")):
            if label.startswith(prefix) and source[6] is not None:
                groups[group].append(
                    {"label": str(source[4]).strip(), "amount": _amount(source[6], True)}
                )
        if label == "total liabilities & equity":
            break
    if not any(item["key"] == "total" for item in assets) or not any(
        item["key"] == "total" for item in liabilities
    ):
        raise HistoricalWorkbookError("Financial Position totals are missing")
    for key, named_rows in groups.items():
        if named_rows:
            liabilities.append(
                {
                    "key": key,
                    "label": key.title(),
                    "amount": str(
                        sum((Decimal(item["amount"]) for item in named_rows), Decimal(0))
                    ),
                    "rows": named_rows,
                }
            )
    re_statement: dict[str, str | None] = {
        "opening": None,
        "net_profit": None,
        "adjustment_inventory": None,
        "closing": None,
    }
    for source in position_rows:
        label = _label(source[9])
        re_key = (
            "net_profit"
            if "net profit" in label
            else "adjustment_inventory"
            if "adjustment" in label
            else "opening"
            if "retained earnings" in label and source[10] is not None
            else None
        )
        if re_key:
            re_statement[re_key] = _amount(source[10])
    if len(position_rows) >= 33 and type(position_rows[32][10]) in (int, float):
        re_statement["closing"] = _amount(position_rows[32][10], True)
    blocks: list[dict[str, Any]] = []
    block: dict[str, Any] | None = None
    entry_count = 0
    for number, source in enumerate(position_rows):
        if (
            _label(source[1]) == "date"
            and _label(source[2]) == "desc"
            and _label(source[3]) == "amt"
        ):
            block = None
            block_name = _text(position_rows[number - 3][1]) if number >= 3 else None
            if not block_name:
                continue
            block = {"block": block_name, "in": [], "out": []}
            blocks.append(block)
        elif block is not None:
            if all(value is None for value in source[1:7]):
                block = None
                continue
            for direction, col in (("in", 1), ("out", 4)):
                if source[col + 1] is not None and source[col + 2] is not None:
                    entry_count += 1
                    if entry_count > MAX_ROWS:
                        raise HistoricalWorkbookError(
                            "Financial Position ledger exceeds the row limit"
                        )
                    block[direction].append(
                        {
                            "timestamp": _date(source[col]),
                            "label": _text(source[col + 1]),
                            "amount": _amount(source[col + 2], True),
                        }
                    )
    position = {
        "assets": assets,
        "liabilities_equity": liabilities,
        "re_statement": re_statement,
        "ledger_blocks": blocks,
    }

    cogs_rows, summaries = [], {}
    for number, source in enumerate(sheets["COGS Sales"][1:], 2):
        if source[0] is None and source[1] is None:
            continue
        if source[0] is None or source[1] is None:
            raise HistoricalWorkbookError("COGS Sales row is missing its SKU or order")
        channel = _text(source[4])
        cost = _amount(source[5])
        cogs_rows.append(
            {
                "id": _id(entity, period, "cogs_sales", number),
                "entity": str(entity.pk),
                "status": "CLOSED",
                "confirmed": None,
                "order_id": None,
                "order_number": _text(source[1]),
                "channel": channel.upper() if channel else None,
                "sku": _text(source[0]),
                "quantity": source[3],
                "cogs_per_unit": _amount(source[2]),
                "cogs": cost,
                "gross": None,
                "fifo_layers": [],
                "fifo_layers_complete": False,
                "source_start": _text(source[6]),
                "source_end": _text(source[7]),
                "source_time": _text(source[8]),
            }
        )
        if channel and cost is not None:
            key = channel.upper()
            current = Decimal(summaries.get(key, {}).get("confirmed_cogs", "0"))
            summaries[key] = {"confirmed_cogs": str(current + Decimal(cost))}
    endorse = []
    for number, source in enumerate(sheets["COGS Endorse"][1:], 2):
        if not any(value is not None for value in source[:4]):
            continue
        endorse.append(
            {
                "id": _id(entity, period, "cogs_endorse", number),
                "entity": str(entity.pk),
                "status": "CLOSED",
                "date": None,
                "sku": None,
                "quantity": None,
                "source_month": _text(source[0]),
                "notes": _text(source[1]),
                "item": _text(source[2]),
                "cogs": _amount(source[3]),
            }
        )
    start, end = period_bounds(company, period)
    return {
        "retroloaded": True,
        "period_bounds": {"start": start.isoformat(), "end": end.isoformat()},
        "pnl_performance": values,
        "income_statement": {"lines": income},
        "income_statement_exact": {"lines": income},
        "sales_expenses": {"channels": channels, "expenses": expenses},
        "sales_expenses_exact": {"channels": channels, "expenses": expenses},
        "financial_position": position,
        "financial_position_exact": position,
        "recap": {"rows": recap, "openings": {}},
        "cogs_sales": {"rows": cogs_rows, "summaries": summaries},
        "cogs_endorse": {"rows": endorse},
    }


def import_historical_period(
    company: Company, entity: BusinessEntity, period: str, path: str
) -> PeriodClose:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise ValueError("Invalid period")
    try:
        start, end = period_bounds(company, period)
    except (ValueError, OverflowError) as error:
        raise ValueError("Invalid period bounds") from error
    if timezone.is_naive(start) or timezone.is_naive(end) or start >= end or timezone.now() <= end:
        raise ValueError("Period must have elapsed timezone-aware bounds")
    try:
        data = read_workbook_archive(path, MAX_UPLOAD_BYTES, MAX_EXPANDED_BYTES)
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            snapshot = _parse(book, company, entity, period)
        finally:
            book.close()
    except HistoricalWorkbookError:
        raise
    except WorkbookArchiveError as error:
        message = (
            "Workbook exceeds the file size limit"
            if str(error) == "compressed"
            else "Workbook archive is too large or encrypted"
        )
        raise HistoricalWorkbookError(message) from error
    except (BadZipFile, InvalidFileException, OSError, KeyError, ParseError, ValueError) as error:
        raise HistoricalWorkbookError("Invalid workbook") from error
    with transaction.atomic():
        if (
            not BusinessEntity.objects.select_for_update()
            .filter(pk=entity.pk, company=company)
            .exists()
        ):
            raise ValueError("Entity does not belong to company")
        opening = PeriodClose.objects.filter(business_entity=entity, is_opening=True).first()
        if opening and period > opening.period:
            raise ValueError("Historical period is later than the opening period")
        close = (
            PeriodClose.objects.select_for_update()
            .filter(business_entity=entity, period=period)
            .first()
        )
        if close:
            if close.snapshot.get("retroloaded"):
                if any(close.snapshot.get(key) != value for key, value in snapshot.items()):
                    raise ValueError("Historical snapshot differs from the existing snapshot")
                return close
            if not close.is_opening or close.status != PeriodClose.Status.CLOSED:
                raise ValueError("Period already has a close")
            close.snapshot = {**close.snapshot, **snapshot}
            close.save(update_fields=["snapshot"])
            return close
        return PeriodClose.objects.create(
            company=company,
            business_entity=entity,
            period=period,
            status=PeriodClose.Status.CLOSED,
            closed_at=timezone.now(),
            snapshot=snapshot,
        )
