"""Reproducible payment and liquidity metrics; all money is integer halalas."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from statistics import median
from typing import Iterable

from .core import Transaction, parse_day, safe_ratio


def select_period(transactions: Iterable[Transaction], start: str | None = None, end: str | None = None) -> list[Transaction]:
    if start:
        parse_day(start)
    if end:
        parse_day(end)
    if start and end and start > end:
        from .core import ValidationError
        raise ValidationError("start must precede end")
    return [tx for tx in transactions if (not start or tx.day >= start) and (not end or tx.day <= end)]


def summarize(transactions: Iterable[Transaction]) -> dict:
    rows = list(transactions)
    posted = [tx for tx in rows if tx.is_posted]
    inflow = sum(tx.amount_minor for tx in posted if tx.direction == "IN")
    outflow = sum(tx.amount_minor for tx in posted if tx.direction == "OUT")
    counts = Counter(tx.status for tx in rows)
    finalized = counts["SETTLED"] + counts["FAILED"] + counts["REFUNDED"]
    sales = [tx for tx in posted if tx.category == "sales" and tx.direction == "IN"]
    return {
        "transactions": len(rows),
        "posted": len(posted),
        "inflow_minor": inflow,
        "outflow_minor": outflow,
        "net_minor": inflow - outflow,
        "gross_sales_minor": sum(tx.amount_minor for tx in sales),
        "average_sale_minor": round(sum(tx.amount_minor for tx in sales) / len(sales)) if sales else None,
        "median_payment_minor": round(median(tx.amount_minor for tx in posted)) if posted else None,
        "settlement_rate": safe_ratio(counts["SETTLED"], finalized),
        "failure_rate": safe_ratio(counts["FAILED"], finalized),
        "pending": counts["PENDING"],
        "refunded": counts["REFUNDED"],
        "failed": counts["FAILED"],
        "cash_retention": safe_ratio(inflow - outflow, inflow),
        "accounts": len({tx.account_id for tx in rows}),
        "start": min((tx.day for tx in rows), default=None),
        "end": max((tx.day for tx in rows), default=None),
    }


def daily_cashflow(transactions: Iterable[Transaction]) -> list[dict]:
    rows = list(transactions)
    if not rows:
        return []
    grouped = defaultdict(lambda: [0, 0, 0])
    for tx in rows:
        if tx.is_posted:
            cell = grouped[tx.day]
            cell[0 if tx.direction == "IN" else 1] += tx.amount_minor
            cell[2] += 1
    start = date.fromisoformat(min(tx.day for tx in rows))
    end = date.fromisoformat(max(tx.day for tx in rows))
    if (end - start).days > 3660:
        from .core import ValidationError
        raise ValidationError("analysis period exceeds ten years; select a shorter period")
    balance = 0
    result = []
    while start <= end:
        day = start.isoformat()
        inflow, outflow, count = grouped[day]
        net = inflow - outflow
        balance += net
        result.append({
            "day": day,
            "inflow_minor": inflow,
            "outflow_minor": outflow,
            "net_minor": net,
            "cumulative_minor": balance,
            "posted": count,
        })
        start += timedelta(days=1)
    return result


def grouped_metrics(transactions: Iterable[Transaction], field: str) -> list[dict]:
    if field not in {"category", "channel", "merchant", "account_id", "direction"}:
        from .core import ValidationError
        raise ValidationError("unsupported group field")
    groups = defaultdict(list)
    for tx in transactions:
        groups[getattr(tx, field)].append(tx)
    output = []
    for key, rows in groups.items():
        stats = summarize(rows)
        output.append({
            "name": key,
            "count": stats["transactions"],
            "inflow_minor": stats["inflow_minor"],
            "outflow_minor": stats["outflow_minor"],
            "net_minor": stats["net_minor"],
            "failure_rate": stats["failure_rate"],
        })
    return sorted(output, key=lambda row: (-row["count"], row["name"]))


def monthly_cashflow(transactions: Iterable[Transaction]) -> list[dict]:
    months = defaultdict(list)
    for tx in transactions:
        months[tx.day[:7]].append(tx)
    result = []
    previous = None
    for month, rows in sorted(months.items()):
        stats = summarize(rows)
        inflow = stats["inflow_minor"]
        change = safe_ratio(inflow - previous, previous) if previous is not None else None
        result.append({
            "month": month,
            "inflow_minor": inflow,
            "outflow_minor": stats["outflow_minor"],
            "net_minor": stats["net_minor"],
            "inflow_change_vs_previous_observed_month": change,
        })
        previous = inflow
    return result


def concentration(transactions: Iterable[Transaction]) -> dict:
    totals = defaultdict(int)
    for tx in transactions:
        if tx.is_posted and tx.direction == "IN" and tx.category == "sales":
            totals[tx.merchant] += tx.amount_minor
    total = sum(totals.values())
    ranks = sorted(totals.items(), key=lambda row: (-row[1], row[0]))
    if not total:
        return {"hhi": None, "top_three_share": None, "merchants": []}
    shares = [{"merchant": key, "amount_minor": value, "share": value / total} for key, value in ranks]
    return {
        "hhi": sum(row["share"] ** 2 for row in shares),
        "top_three_share": sum(row["share"] for row in shares[:3]),
        "merchants": shares,
    }


def budget_report(transactions: Iterable[Transaction], budgets: dict[str, int], month: str) -> list[dict]:
    totals = defaultdict(int)
    for tx in transactions:
        if tx.is_posted and tx.direction == "OUT" and tx.day.startswith(month + "-"):
            totals[tx.category] += tx.amount_minor
    return [
        {
            "category": category,
            "limit_minor": limit,
            "spent_minor": totals[category],
            "remaining_minor": limit - totals[category],
            "utilization": totals[category] / limit,
            "state": "OVER" if totals[category] > limit else "WATCH" if totals[category] >= limit * .8 else "OK",
        }
        for category, limit in sorted(budgets.items())
    ]


def recurring_payments(transactions: Iterable[Transaction]) -> list[dict]:
    """Heuristic: 3+ stable monthly/weekly outflows, at most one per day."""
    groups = defaultdict(list)
    for tx in transactions:
        if tx.is_posted and tx.direction == "OUT":
            groups[(tx.account_id, tx.merchant, tx.category)].append(tx)
    candidates = []
    for (account, merchant, category), rows in groups.items():
        rows.sort(key=lambda tx: tx.timestamp)
        if len(rows) < 3:
            continue
        dates = [date.fromisoformat(tx.day) for tx in rows]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        typical = median(gaps)
        if 6 <= typical <= 8:
            interval = 7
            tolerance = 2
        elif 27 <= typical <= 32:
            interval = 30
            tolerance = 4
        else:
            continue
        consistency = sum(abs(gap - interval) <= tolerance for gap in gaps) / len(gaps)
        amounts = [tx.amount_minor for tx in rows]
        typical_amount = median(amounts)
        stable_amount = sum(abs(amount - typical_amount) <= typical_amount * .15 for amount in amounts) / len(amounts)
        if consistency >= .8 and stable_amount >= .8:
            candidates.append({
                "account_id": account,
                "merchant": merchant,
                "category": category,
                "occurrences": len(rows),
                "interval_days": interval,
                "median_minor": round(typical_amount),
                "next_estimated_day": (dates[-1] + timedelta(days=interval)).isoformat(),
                "consistency": consistency,
                "amount_stability": stable_amount,
            })
    return sorted(candidates, key=lambda row: (-row["median_minor"], row["merchant"]))


def reconciliation(transactions: Iterable[Transaction], settlements: Iterable[dict], as_of: date, grace_days: int = 2) -> dict:
    """Reconcile gross incoming POS/ECOM payments to net plus processor fee."""
    by_id = {row["transaction_id"]: row for row in settlements}
    items = []
    counts = Counter()
    discrepancy = 0
    for tx in transactions:
        if not (tx.is_posted and tx.direction == "IN" and tx.channel in {"POS", "ECOM"}):
            continue
        if tx.day > as_of.isoformat():
            continue
        record = by_id.get(tx.transaction_id)
        age = (as_of - date.fromisoformat(tx.day)).days
        difference = None
        settled_minor = None
        fee_minor = None
        if record and record["settlement_day"] <= as_of.isoformat():
            settled_minor = record["settled_minor"]
            fee_minor = record["fee_minor"]
            difference = tx.amount_minor - settled_minor - fee_minor
            if difference:
                state = "MISMATCH"
                discrepancy += abs(difference)
            elif record["settlement_day"] < tx.day:
                state = "INVALID_DATE"
            else:
                state = "MATCHED"
        else:
            state = "OVERDUE" if age > grace_days else "AWAITING"
        counts[state] += 1
        items.append({
            "transaction_id": tx.transaction_id,
            "day": tx.day,
            "merchant": tx.merchant,
            "gross_minor": tx.amount_minor,
            "settled_minor": settled_minor,
            "fee_minor": fee_minor,
            "difference_minor": difference,
            "age_days": age,
            "state": state,
        })
    items.sort(key=lambda row: (row["state"] == "MATCHED", -row["age_days"], row["transaction_id"]))
    return {
        "as_of": as_of.isoformat(),
        "eligible": len(items),
        "matched": counts["MATCHED"],
        "match_rate": safe_ratio(counts["MATCHED"], len(items)),
        "counts": dict(counts),
        "absolute_mismatch_minor": discrepancy,
        "unsettled_gross_minor": sum(row["gross_minor"] for row in items if row["state"] in {"OVERDUE", "AWAITING"}),
        "items": items,
    }
