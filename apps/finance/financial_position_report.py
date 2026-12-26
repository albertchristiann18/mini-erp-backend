from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.utils import timezone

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
from apps.finance.selectors import (
    closed_entity_period,
    frozen_period_q,
    period_header,
    resolve_scope,
)
from apps.finance.services.intercompany_service import (
    IntercompanyPosition,
    intercompany_positions,
)
from apps.finance.services.period_service import period_bounds, period_for
from apps.marketplace.models import BusinessEntity
from core.models import Company


def consolidated_position(
    company: Company, params: dict[str, Any], entities: list[BusinessEntity]
) -> dict[str, Any]:
    closes = {
        str(getattr(close, "business_entity_id")): close
        for close in PeriodClose.objects.filter(
            frozen_period_q(),
            company=company,
            business_entity__in=entities,
            period=params["period"],
        )
    }
    live = [
        entity
        for entity in entities
        if not (
            str(entity.pk) in closes
            and isinstance(closes[str(entity.pk)].snapshot.get("financial_position"), dict)
        )
    ]
    start, end = period_bounds(company, params["period"])
    prior: dict[str, list[PeriodClose]] = {}
    for close in PeriodClose.objects.filter(
        company=company,
        business_entity__in=live,
        period__lt=params["period"],
        status=PeriodClose.Status.CLOSED,
    ).order_by("-period"):
        prior.setdefault(str(getattr(close, "business_entity_id")), []).append(close)
    adjustments = financial_position_adjustments(company, live, start, end) if live else []
    live_pnl = (
        pnl_report(company, params, details=False, round_lines=False, _entities=live)
        if live
        else {"lines": []}
    )
    profits = next(
        (line["entities"] for line in live_pnl["lines"] if line["key"] == "net_profit"), []
    )
    stocks = financial_position_stock(company, entities, params["period"])
    positions = intercompany_positions(
        company,
        params["period"],
        {
            str(entity.pk): prior[str(entity.pk)][0].period if prior.get(str(entity.pk)) else ""
            for entity in live
        },
    )
    reports = [
        financial_position_report(
            company,
            {**params, "scope": f"entity:{entity.pk}"},
            exact=True,
            _entity=entity,
            _close=closes.get(str(entity.pk)),
            _context={
                "previous": next(
                    (
                        close
                        for close in prior.get(str(entity.pk), [])
                        if close.period == start.strftime("%Y-%m")
                    ),
                    None,
                ),
                "baseline": next(iter(prior.get(str(entity.pk), [])), None),
                "adjustments": [row for row in adjustments if row["entity_id"] == str(entity.pk)],
                "net_profit": next(
                    (row["amount"] for row in profits if row["entity"] == str(entity.pk)),
                    Decimal(0),
                ),
                "intercompany": positions.get(str(entity.pk), IntercompanyPosition()),
                "stock": stocks[str(entity.pk)],
            },
        )
        for entity in entities
    ]

    def total(values: list[str | None]) -> str | None:
        if any(value is None for value in values):
            return None
        return str(
            sum((Decimal(value) for value in values if value is not None), Decimal(0)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )

    def grouped(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for entity, row in zip(entities, rows, strict=True):
            groups.setdefault(str(getattr(entity, "brand_id")), []).append(row)
        return [
            {
                "brand": brand,
                **{key: total([row[key] for row in members]) for key in keys},
                "entities": members,
            }
            for brand, members in groups.items()
        ]

    result = period_header(company, params["scope"], params["period"], entities)
    for section in ("assets", "liabilities_equity"):
        result[section] = []
        # Key order comes from the longest report: an older frozen one can lack a newer line.
        longest = max((report.get(section, []) for report in reports), key=len, default=[])
        lines = {line["key"]: line for line in longest} | {
            line["key"]: line for report in reports for line in report.get(section, [])
        }
        for line in lines.values():
            matching = [
                next(
                    (item for item in report.get(section, []) if item["key"] == line["key"]),
                    {"amount": None},
                )
                for report in reports
            ]
            line_rows: list[dict[str, Any]] = [
                {
                    "entity": str(entity.pk),
                    "amount": item["amount"],
                    **({"rows": item["rows"]} if "rows" in item else {}),
                }
                for entity, item in zip(entities, matching, strict=True)
            ]
            aggregate = {
                **line,
                "amount": total([row["amount"] for row in line_rows]),
                "entities": line_rows,
            }
            if "rows" in line:
                aggregate["rows"] = [
                    {**item, "entity": row["entity"], "amount": total([item["amount"]])}
                    for row in line_rows
                    for item in row.get("rows", [])
                ]
            if params["scope"] == "company":
                aggregate["brands"] = grouped(line_rows, ("amount",))
            for row in line_rows:
                row["amount"] = total([row["amount"]])
                for item in row.get("rows", []):
                    item["amount"] = total([item["amount"]])
            result[section].append(aggregate)
    keys = ("opening", "net_profit", "adjustment_inventory", "closing")
    rows = [
        {"entity": str(entity.pk), **{key: report.get("re_statement", {}).get(key) for key in keys}}
        for entity, report in zip(entities, reports, strict=True)
    ]
    statement: dict[str, Any] = {key: total([row[key] for row in rows]) for key in keys}
    statement["entities"] = rows
    if params["scope"] == "company":
        statement["brands"] = grouped(rows, keys)
    for row in rows:
        for key in keys:
            row[key] = total([row[key]])
    result["re_statement"] = statement
    result["stock_available_from"] = max(
        (report["stock_available_from"] for report in reports if report["stock_available_from"]),
        default=None,
    )
    result["ledger_blocks"] = []
    blocks = {
        block["block"]: block for report in reports for block in report.get("ledger_blocks", [])
    }
    for block in blocks.values():
        result["ledger_blocks"].append(
            {
                "block": block["block"],
                **{
                    direction: [
                        {**row, "entity": str(entity.pk), "amount": total([row["amount"]])}
                        for entity, report in zip(entities, reports, strict=True)
                        for source in report.get("ledger_blocks", [])
                        if source["block"] == block["block"]
                        for row in source.get(direction, [])
                    ]
                    for direction in ("in", "out")
                },
            }
        )
    return result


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
    company: Company,
    params: dict[str, Any],
    *,
    snapshot: dict[str, Any] | None = None,
    exact: bool = False,
    net_profit: Decimal | None = None,
    _entity: BusinessEntity | None = None,
    _close: PeriodClose | None = None,
    _context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entities = list(resolve_scope(company, params["scope"])) if _entity is None else [_entity]
    if not params["scope"].startswith("entity:"):
        return consolidated_position(company, params, entities)
    entity = entities[0]
    header = (
        period_header(company, params["scope"], params["period"], entities)
        if _entity is None
        else {}
    )
    frozen = (
        frozen_financial_position(company, entity, params["period"])
        if _entity is None
        else (_close.snapshot.get("financial_position") if _close else None)
    )
    if frozen is not None:
        if exact:
            close = (
                closed_entity_period(company, entity, params["period"])
                if _entity is None
                else _close
            )
            if close:
                exact_frozen = close.snapshot.get("financial_position_exact")
                if exact_frozen:
                    frozen = exact_frozen
                else:
                    # Older snapshots retain exact balances only for these top-level fields.
                    frozen = dict(frozen)
                    for section in ("assets", "liabilities_equity"):
                        frozen[section] = [
                            {**line, "amount": close.snapshot[line["key"]]}
                            if line["key"] in close.snapshot
                            and line["key"] not in ("loans", "capital")
                            else line
                            for line in frozen.get(section, [])
                        ]
                    for frozen_line in frozen["liabilities_equity"]:
                        if frozen_line["key"] in ("loans", "capital") and isinstance(
                            close.snapshot.get(frozen_line["key"]), list
                        ):
                            frozen_line["amount"] = str(
                                sum(
                                    (
                                        Decimal(row["amount"])
                                        for row in close.snapshot[frozen_line["key"]]
                                    ),
                                    Decimal(0),
                                )
                            )
                    try:
                        exact_total = (
                            Decimal(close.snapshot["other_payable"])
                            + Decimal(close.snapshot["retained_earnings"])
                            + sum(
                                (Decimal(row["amount"]) for row in close.snapshot["loans"]),
                                Decimal(0),
                            )
                            + sum(
                                (Decimal(row["amount"]) for row in close.snapshot["capital"]),
                                Decimal(0),
                            )
                        )
                    except (KeyError, TypeError, InvalidOperation):
                        pass
                    else:
                        for frozen_line in frozen["liabilities_equity"]:
                            if frozen_line["key"] == "total":
                                frozen_line["amount"] = str(exact_total)
        frozen_inventory = next(
            (line["amount"] for line in frozen.get("assets", []) if line["key"] == "inventory"),
            None,
        )
        available_from = None
        if frozen_inventory is None:
            stock = (
                _context["stock"]
                if _context is not None
                else financial_position_stock(company, entities, params["period"])[str(entity.pk)]
            )
            available_from = stock["available_from"]
        return {
            **{
                key: frozen.get(key, {} if key == "re_statement" else [])
                for key in ("assets", "liabilities_equity", "re_statement", "ledger_blocks")
            },
            "stock_available_from": available_from,
            **header,
        }
    start, end = period_bounds(company, params["period"])
    previous = (
        _context["previous"]
        if _context is not None
        else PeriodClose.objects.filter(
            company=company,
            business_entity=entity,
            period=start.strftime("%Y-%m"),
            status=PeriodClose.Status.CLOSED,
        ).first()
    )
    previous_snapshot = previous.snapshot if previous else {}
    balance_baseline = (
        _context["baseline"]
        if _context is not None
        else (
            PeriodClose.objects.filter(
                company=company,
                business_entity=entity,
                period__lt=params["period"],
                status=PeriodClose.Status.CLOSED,
            )
            .order_by("-period")
            .first()
        )
    )
    cash, cash_rows = financial_position_cash(company, entity, previous, start, end)
    current = params["period"] == period_for(company, timezone.now())
    stock = (
        _context["stock"]
        if _context is not None
        else financial_position_stock(company, entities, params["period"])[str(entity.pk)]
    )
    inventory = stock["inventory"]
    upcoming_inventory = stock["upcoming_inventory"]
    supplier_payable = stock["supplier_payable"]
    adjustments = (
        _context["adjustments"]
        if _context is not None
        else financial_position_adjustments(company, entities, start, end)
    )
    stock_rows = financial_position_stock_rows(
        company, entity, start, end, include_receipts=current
    )
    position: IntercompanyPosition = (
        _context["intercompany"]
        if _context is not None
        else intercompany_positions(
            company,
            params["period"],
            {str(entity.pk): balance_baseline.period if balance_baseline else ""},
        )[str(entity.pk)]
    )
    for amount in (position.payable, -position.receivable):
        if amount:
            stock_rows["Inventory"].append(
                {"timestamp": end, "label": "Stock transfer", "amount": amount}
            )
    for block, stock_block_rows in stock_rows.items():
        stock_block_rows.extend(
            {"timestamp": row["timestamp"], "label": row["label"], "amount": row["amount"]}
            for row in adjustments
            if row["block"] == block
        )
        stock_block_rows.sort(key=lambda row: (row["timestamp"] or end, row["label"]))
    adjustment = sum((row["amount"] for row in adjustments), Decimal("0"))
    net_profit = (
        Decimal(_context["net_profit"])
        if _context is not None
        else net_profit
        if net_profit is not None
        else Decimal(
            next(
                row["amount"]
                for row in pnl_report(company, params, details=False, round_lines=False)["lines"]
                if row["key"] == "net_profit"
            )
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
    baseline_snapshot = balance_baseline.snapshot if balance_baseline else {}
    amounts["other_receivable"] = (
        Decimal(baseline_snapshot.get("other_receivable", "0")) + position.other_receivable
    )
    amounts["other_payable"] = (
        Decimal(baseline_snapshot.get("other_payable", "0")) + position.other_payable
    )
    amounts["loans_given"] += position.loans_given
    sales_rows = financial_position_sales(company, entity, start, end)
    amounts["sales_receivable"] += sum((row["amount"] for row in sales_rows), Decimal("0"))
    groups: dict[str, dict[str, dict[str, Any]]] = {"loans": {}, "capital": {}}
    carried = {
        key: [(row["who"], Decimal(row["amount"])) for row in previous_snapshot.get(key, [])]
        for key in groups
    }
    carried["loans"].extend(position.loans)
    for key, named_amounts in carried.items():
        for who, amount in named_amounts:
            name = who.strip()
            group = groups[key].setdefault(name.casefold(), {"label": name, "amount": Decimal("0")})
            group["amount"] += amount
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
        if exact:
            return str(value) if value is not None else None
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
    liabilities = [
        line("other_payable", "Other Payable", amounts["other_payable"]),
        line("supplier_payable", "Supplier Payable", supplier_payable),
    ]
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
        None
        if supplier_payable is None
        else (
            amounts["other_payable"]
            + supplier_payable
            + sum((r["amount"] for r in groups["loans"].values()), Decimal("0"))
            + sum((r["amount"] for r in groups["capital"].values()), Decimal("0"))
            + closing_re
        )
    )
    liabilities.append(line("total", "Total Liabilities and Equity", liability_total))
    liabilities.append(
        line(
            "difference",
            "Difference",
            None
            if asset_total is None or liability_total is None
            else asset_total - liability_total,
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
        "stock_available_from": stock["available_from"] if inventory is None else None,
    }
