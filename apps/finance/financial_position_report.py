from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.db.models import Q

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
    _money_sum,
    _signed,
    closed_entity_period,
    frozen_period_q,
    period_header,
    resolve_scope,
)
from apps.finance.services.intercompany_service import (
    IntercompanyPosition,
    intercompany_positions,
)
from apps.finance.services.period_service import COMPANY_TZ, period_bounds
from apps.marketplace.models import BusinessEntity
from core.models import Company

# Older than any record.
NO_START = datetime(1900, 1, 1, tzinfo=COMPANY_TZ)


def _carried(
    company: Company, entities: list[BusinessEntity], params: dict[str, Any]
) -> dict[str, tuple[PeriodClose | None, datetime, Decimal]]:
    """Per entity id: the closed month to start from, the moment its records count from, and the
    retained earnings made from then until the shown month."""
    period = params["period"]
    start = period_bounds(company, period)[0]
    baselines: dict[str, PeriodClose] = {}
    opened_later = set()
    for close in PeriodClose.objects.filter(
        Q(period__lt=period) | Q(is_opening=True),
        company=company,
        business_entity__in=entities,
        status=PeriodClose.Status.CLOSED,
    ).order_by("-period"):
        key = str(getattr(close, "business_entity_id"))
        if close.period < period:
            baselines.setdefault(key, close)
        else:
            opened_later.add(key)
    carry_from: dict[str, datetime] = {}
    gaps: dict[datetime, list[BusinessEntity]] = {}
    for entity in entities:
        key = str(entity.pk)
        baseline = baselines.get(key)
        # Typed openings at or after the shown month already hold the gap, even past a closed month.
        if key in opened_later:
            carry_from[key] = start
        elif baseline:
            carry_from[key] = period_bounds(company, baseline.period)[1]
        else:
            carry_from[key] = NO_START
        if carry_from[key] < start:
            gaps.setdefault(carry_from[key], []).append(entity)
    earnings = {key: Decimal(0) for key in carry_from}
    for since, members in gaps.items():
        profit = pnl_report(
            company,
            params,
            details=False,
            round_lines=False,
            _entities=members,
            _window=(since, start),
        )
        for line in profit["lines"]:
            if line["key"] == "net_profit":
                for row in line["entities"]:
                    earnings[row["entity"]] += row["amount"]
        for adjustment in financial_position_adjustments(company, members, since, start):
            earnings[adjustment["entity_id"]] += adjustment["amount"]
    return {key: (baselines.get(key), carry_from[key], earnings[key]) for key in carry_from}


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
    carried = _carried(company, live, params)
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
    stock_rows = financial_position_stock_rows(company, live, params["period"], stocks)
    positions = intercompany_positions(
        company,
        params["period"],
        {key: baseline.period if baseline else "" for key, (baseline, _, _) in carried.items()},
        {key: carry_from for key, (_, carry_from, _) in carried.items()},
    )
    reports = [
        financial_position_report(
            company,
            {**params, "scope": f"entity:{entity.pk}"},
            exact=True,
            _entity=entity,
            _close=closes.get(str(entity.pk)),
            _context={
                # A frozen entity has none, and returns before reading it.
                "carried": carried.get(str(entity.pk)),
                "adjustments": [row for row in adjustments if row["entity_id"] == str(entity.pk)],
                "net_profit": next(
                    (row["amount"] for row in profits if row["entity"] == str(entity.pk)),
                    Decimal(0),
                ),
                "intercompany": positions.get(str(entity.pk), IntercompanyPosition()),
                "stock": stocks[str(entity.pk)],
                "stock_rows": stock_rows.get(str(entity.pk)),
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
    gap_start: datetime | None = None,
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
    if gap_start is not None and gap_start < start:
        for movement in (
            RecapTransaction.objects.filter(
                company=company,
                cash_account__company=company,
                cash_account__business_entity=entity,
                occurred_at__gt=gap_start,
                occurred_at__lte=start,
            )
            .values("cash_account_id")
            .annotate(net=_money_sum(_signed()))
        ):
            balances[movement["cash_account_id"]]["amount"] += movement["net"]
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
    baseline, carry_from, carried_earnings = (
        _context["carried"]
        if _context is not None
        else _carried(company, [entity], params)[str(entity.pk)]
    )
    cash, cash_rows = financial_position_cash(company, entity, baseline, start, end, carry_from)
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
    stock_rows = (
        _context["stock_rows"]
        if _context is not None
        else financial_position_stock_rows(
            company, entities, params["period"], {str(entity.pk): stock}
        )[str(entity.pk)]
    )
    position: IntercompanyPosition = (
        _context["intercompany"]
        if _context is not None
        else intercompany_positions(
            company,
            params["period"],
            {str(entity.pk): baseline.period if baseline else ""},
            {str(entity.pk): carry_from},
        )[str(entity.pk)]
    )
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
    baseline_snapshot = baseline.snapshot if baseline else {}
    opening_re = Decimal(baseline_snapshot.get("retained_earnings", "0")) + carried_earnings
    closing_re = opening_re + net_profit + adjustment
    amounts = {
        key: Decimal(baseline_snapshot.get(key, "0"))
        for key in (
            "sales_receivable",
            "equipment",
            "loans_given",
            "other_receivable",
            "other_payable",
        )
    }
    amounts["other_receivable"] += position.other_receivable
    amounts["other_payable"] += position.other_payable
    amounts["loans_given"] += position.loans_given
    sales_rows = financial_position_sales(company, entity, start, end)
    amounts["sales_receivable"] += sum((row["amount"] for row in sales_rows), Decimal("0"))
    if carry_from < start:
        # A second call: rows without a timestamp could not be split out of one wide window.
        amounts["sales_receivable"] += sum(
            (row["amount"] for row in financial_position_sales(company, entity, carry_from, start)),
            Decimal("0"),
        )
    groups: dict[str, dict[str, dict[str, Any]]] = {"loans": {}, "capital": {}}
    carried = {
        key: [(row["who"], Decimal(row["amount"])) for row in baseline_snapshot.get(key, [])]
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
        occurred_at__gt=carry_from,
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
                if transaction.occurred_at <= start:
                    continue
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
