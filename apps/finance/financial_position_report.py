from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.finance.financial_position_sales import financial_position_sales
from apps.finance.financial_position_selectors import (
    financial_position_adjustments,
    frozen_financial_position,
)
from apps.finance.financial_position_stock import (
    financial_position_stock,
    financial_position_stock_rows,
)
from apps.finance.models import (
    CashAccount,
    PeriodClose,
    PeriodCloseBalance,
    RecapCategory,
    RecapTransaction,
)
from apps.finance.report_selectors import pnl_report
from apps.finance.selectors import period_header, resolve_scope
from apps.finance.services.period_service import period_bounds, period_for
from apps.marketplace.models import BusinessEntity
from core.models import Company


def financial_position_cash(
    company: Company,
    entity: BusinessEntity,
    previous_close: PeriodClose | None,
    start: datetime,
    end: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    accounts = CashAccount.objects.filter(company=company, business_entity=entity).order_by(
        "name", "pk"
    )
    openings = {}
    if previous_close is not None:
        openings = dict(
            PeriodCloseBalance.objects.filter(
                company=company,
                period_close=previous_close,
                cash_account__company=company,
                cash_account__business_entity=entity,
            ).values_list("cash_account_id", "amount")
        )
    balances = {
        account.pk: {
            "id": str(account.pk),
            "label": account.name,
            "amount": openings.get(account.pk, Decimal("0")),
        }
        for account in accounts
    }
    rows = []
    transactions = (
        RecapTransaction.objects.filter(
            company=company,
            cash_account__company=company,
            cash_account__business_entity=entity,
            occurred_at__gt=start,
            occurred_at__lte=end,
        )
        .select_related(
            "cash_account",
            "transfer_pair__cash_account__company",
            "transfer_pair__cash_account__business_entity",
        )
        .order_by("occurred_at", "pk")
    )
    for transaction in transactions:
        amount = (
            transaction.amount
            if transaction.direction == RecapTransaction.Direction.IN
            else -transaction.amount
        )
        balances[transaction.cash_account.pk]["amount"] += amount
        pair = transaction.transfer_pair
        if (
            transaction.category == RecapCategory.TRANSFER
            and pair is not None
            and pair.cash_account.company.pk == company.pk
            and pair.cash_account.business_entity.pk == entity.pk
        ):
            continue
        rows.append(
            {"timestamp": transaction.occurred_at, "label": transaction.label, "amount": amount}
        )
    return list(balances.values()), rows


def financial_position_report(
    company: Company, params: dict[str, Any], *, snapshot: dict[str, Any] | None = None
) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"]))
    if not params["scope"].startswith("entity:"):
        raise ValidationError({"code": "entity_scope_required"})
    entity = entities[0]
    header = period_header(company, params["scope"], params["period"], entities)
    frozen = frozen_financial_position(company, entity, params["period"])
    if frozen is not None:
        return {
            **{
                key: frozen[key]
                for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
            },
            **header,
        }
    start, end = period_bounds(company, params["period"])
    previous = PeriodClose.objects.filter(
        company=company,
        business_entity=entity,
        period=start.strftime("%Y-%m"),
        status=PeriodClose.Status.CLOSED,
    ).first()
    previous_snapshot = previous.snapshot if previous else {}
    cash, cash_rows = financial_position_cash(company, entity, previous, start, end)
    current = params["period"] == period_for(company, timezone.now())
    # shortcut: historical stock cutoffs unavailable, upgrade when period snapshots exist
    stock: dict[str, Decimal | None] = {"inventory": None, "upcoming_inventory": None}
    if current:
        stock.update(financial_position_stock(company, entity))
    inventory = stock["inventory"]
    upcoming_inventory = stock["upcoming_inventory"]
    adjustments = financial_position_adjustments(company, entities, start, end)
    stock_rows = financial_position_stock_rows(
        company, entity, start, end, include_receipts=current
    )
    for block, stock_block_rows in stock_rows.items():
        stock_block_rows.extend(
            {"timestamp": row["timestamp"], "label": row["label"], "amount": row["amount"]}
            for row in adjustments
            if row["block"] == block
        )
        stock_block_rows.sort(key=lambda row: (row["timestamp"] or end, row["label"]))
    adjustment = sum((row["amount"] for row in adjustments), Decimal("0"))
    net_profit = Decimal(
        next(
            row["amount"]
            for row in pnl_report(company, params, details=False, round_lines=False)["lines"]
            if row["key"] == "net_profit"
        )
    )
    opening_re = Decimal(previous_snapshot.get("retained_earnings", "0"))
    closing_re = opening_re + net_profit + adjustment
    amounts = {
        key: Decimal(previous_snapshot.get(key, "0"))
        for key in (
            "sales_receivable",
            "equipment",
            "loans_given",
            "other_receivable",
            "other_payable",
        )
    }
    sales_rows = financial_position_sales(company, entity, start, end)
    amounts["sales_receivable"] += sum((row["amount"] for row in sales_rows), Decimal("0"))
    groups: dict[str, dict[str, dict[str, Any]]] = {"loans": {}, "capital": {}}
    for key in groups:
        for row in previous_snapshot.get(key, []):
            name = row["who"].strip()
            group = groups[key].setdefault(name.casefold(), {"label": name, "amount": Decimal("0")})
            group["amount"] += Decimal(row["amount"])
    equipment_rows: list[dict[str, Any]] = []
    transactions = RecapTransaction.objects.filter(
        company=company,
        cash_account__company=company,
        cash_account__business_entity=entity,
        occurred_at__gt=start,
        occurred_at__lte=end,
        category__in=[RecapCategory.EQUIPMENT, RecapCategory.LOAN, RecapCategory.EQUITY],
    ).select_related("subcategory__company")
    for transaction in transactions:
        signed = (
            transaction.amount
            if transaction.direction == RecapTransaction.Direction.IN
            else -transaction.amount
        )
        if transaction.category == RecapCategory.EQUIPMENT:
            if transaction.direction == RecapTransaction.Direction.OUT:
                amounts["equipment"] -= signed
                equipment_rows.append(
                    {
                        "timestamp": transaction.occurred_at,
                        "label": transaction.label,
                        "amount": -signed,
                    }
                )
        else:
            key = "loans" if transaction.category == RecapCategory.LOAN else "capital"
            who = (
                transaction.subcategory.name
                if transaction.subcategory and transaction.subcategory.company.pk == company.pk
                else transaction.label
            ).strip()
            group = groups[key].setdefault(who.casefold(), {"label": who, "amount": Decimal("0")})
            group["amount"] += signed

    def money(value: Decimal | None) -> str | None:
        return (
            str(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if value is not None else None
        )

    def line(
        key: str, label: str, amount: Decimal | None, rows: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"key": key, "label": label, "amount": money(amount)}
        if rows is not None:
            result["rows"] = rows
        return result

    assets = [
        line(
            "cash",
            "Cash",
            sum((r["amount"] for r in cash), Decimal("0")),
            [{**r, "amount": money(r["amount"])} for r in cash],
        )
    ]
    assets += [
        line(key, label, amount)
        for key, label, amount in (
            ("sales_receivable", "Sales Receivable", amounts["sales_receivable"]),
            ("inventory", "Inventory", inventory),
            ("upcoming_inventory", "Upcoming Inventory", upcoming_inventory),
            ("equipment", "Equipment", amounts["equipment"]),
            ("loans_given", "Loans given", amounts["loans_given"]),
            ("other_receivable", "Other Receivable", amounts["other_receivable"]),
        )
    ]
    asset_total = (
        None
        if inventory is None or upcoming_inventory is None
        else (
            sum((r["amount"] for r in cash), Decimal("0"))
            + sum(
                amounts[key]
                for key in ("sales_receivable", "equipment", "loans_given", "other_receivable")
            )
            + inventory
            + upcoming_inventory
        )
    )
    assets.append(line("total", "Total Assets", asset_total))
    liabilities = [line("other_payable", "Other Payable", amounts["other_payable"])]
    for key, label in (("loans", "Loans"), ("capital", "Capital")):
        liabilities.append(
            line(
                key,
                label,
                sum((row["amount"] for row in groups[key].values()), Decimal("0")),
                [
                    {"label": row["label"], "amount": money(row["amount"])}
                    for _, row in sorted(groups[key].items())
                ],
            )
        )
    liabilities.append(line("retained_earnings", "Retained Earnings", closing_re))
    if snapshot is not None:
        snapshot.update({key: str(value) for key, value in amounts.items()})
        snapshot["retained_earnings"] = str(closing_re)
        for key in groups:
            snapshot[key] = [
                {"who": row["label"], "amount": str(row["amount"])}
                for _, row in sorted(groups[key].items())
            ]
    liability_total = (
        amounts["other_payable"]
        + sum((r["amount"] for r in groups["loans"].values()), Decimal("0"))
        + sum((r["amount"] for r in groups["capital"].values()), Decimal("0"))
        + closing_re
    )
    liabilities.append(line("total", "Total Liabilities and Equity", liability_total))
    liabilities.append(
        line(
            "difference",
            "Difference",
            None if asset_total is None else asset_total - liability_total,
        )
    )
    blocks = []
    ledger_sources: list[tuple[str, list[dict[str, Any]]]] = [
        ("Cash", cash_rows),
        ("Sales Receivable", [dict(row) for row in sales_rows]),
        ("Inventory", [dict(row) for row in stock_rows["Inventory"]]),
        ("Upcoming Inventory", [dict(row) for row in stock_rows["Upcoming Inventory"]]),
        ("Equipment", equipment_rows),
    ]
    for block, ledger_rows in ledger_sources:
        blocks.append(
            {
                "block": block,
                **{
                    direction: [
                        {
                            "timestamp": r["timestamp"],
                            "label": r["label"],
                            "amount": money(r["amount"]),
                        }
                        for r in ledger_rows
                        if (r["amount"] >= 0) == (direction == "in")
                    ]
                    for direction in ("in", "out")
                },
            }
        )
    return {
        **header,
        "assets": assets,
        "liabilities_equity": liabilities,
        "re_statement": {
            "opening": money(opening_re),
            "net_profit": money(net_profit),
            "adjustment_inventory": money(adjustment),
            "closing": money(closing_re),
        },
        "ledger_blocks": blocks,
    }
