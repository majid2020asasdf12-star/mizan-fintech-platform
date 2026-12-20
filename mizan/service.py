"""Application layer: contracts, reports and safe dataset operations."""
from __future__ import annotations

import csv
import io
from dataclasses import asdict
from datetime import date
from decimal import Decimal, InvalidOperation

from . import analytics, economics, forecast, risk
from .core import (
    CATEGORIES, CSV_FIELDS, MAX_ROWS, ValidationError, bounded_int, choice,
    csv_bytes, decode_csv, finite_float, identifier, minor_units, money,
    parse_csv, parse_day, text_field,
)
from .demo import SETTLEMENT_FIELDS, demo_settlement_csv, demo_transaction_csv, generate_demo
from .storage import Repository, TRANSITIONS


def nonnegative_minor(value) -> int:
    try:
        number = Decimal(str(value))
        if number.is_finite() and number == 0:
            return 0
    except InvalidOperation:
        pass
    return minor_units(value)


def signed_minor(value) -> int:
    try:
        number = Decimal(str(value))
        if number.is_finite() and number < 0:
            return -minor_units(-number)
    except InvalidOperation:
        pass
    return nonnegative_minor(value)


def parse_settlements(raw: bytes) -> list[dict]:
    reader = csv.DictReader(io.StringIO(decode_csv(raw), newline=""), strict=True)
    rows = []
    try:
        headers = reader.fieldnames or []
        if len(headers) != len(SETTLEMENT_FIELDS) or set(headers) != set(SETTLEMENT_FIELDS):
            raise ValidationError("settlement headers must match sample")
        for row in reader:
            if len(rows) >= MAX_ROWS:
                raise ValidationError("settlement row limit exceeded")
            if None in row or any(value is None for value in row.values()):
                raise ValidationError(f"invalid column count at line {reader.line_num}")
            try:
                rows.append({
                    "reference": identifier(row["reference"], "reference"),
                    "transaction_id": identifier(row["transaction_id"], "transaction_id"),
                    "settled_minor": nonnegative_minor(row["net_amount"]),
                    "fee_minor": nonnegative_minor(row["fee"]),
                    "settlement_day": parse_day(row["settlement_day"]).isoformat(),
                })
            except ValidationError as exc:
                raise ValidationError(f"line {reader.line_num}: {exc}") from exc
    except csv.Error as exc:
        raise ValidationError("malformed settlement CSV") from exc
    return rows


class Service:
    def __init__(self, repo: Repository):
        self.repo = repo

    def import_csv(self, content: bytes, strict: bool = True) -> dict:
        parsed = parse_csv(content)
        response = {
            "total": parsed.total,
            "valid_rows": len(parsed.transactions),
            "rejected_count": len(parsed.rejected),
            "rejected": [asdict(row) for row in parsed.rejected[:100]],
        }
        if parsed.rejected and strict:
            return {**response, "committed": False, "inserted": 0, "repeated": 0}
        return {**response, "committed": True, **self.repo.import_transactions(parsed.transactions)}

    def demo(self, days: int = 120) -> dict:
        txs, settlements, _ = generate_demo(days=days)
        result = self.repo.import_transactions(txs)
        result["settlements"] = self.repo.import_settlements(settlements)
        return result

    def get_transactions(self, params: dict) -> list:
        account = params.get("account") or None
        if account:
            identifier(account, "account")
        return analytics.select_period(self.repo.transactions(account), params.get("start") or None, params.get("end") or None)

    def overview(self, params: dict) -> dict:
        transactions = self.get_transactions(params)
        return {
            "summary": analytics.summarize(transactions),
            "daily": analytics.daily_cashflow(transactions),
            "monthly": analytics.monthly_cashflow(transactions),
            "categories": analytics.grouped_metrics(transactions, "category"),
            "channels": analytics.grouped_metrics(transactions, "channel"),
            "accounts": self.repo.accounts(),
            "concentration": analytics.concentration(transactions),
            "recurring": analytics.recurring_payments(transactions),
            "ledger_integrity_global": self.repo.ledger_integrity(),
        }

    def transaction_page(self, params: dict) -> dict:
        rows = self.get_transactions(params)
        status = params.get("status")
        if status:
            from .core import STATUSES
            choice(status, STATUSES, "status")
            rows = [tx for tx in rows if tx.status == status]
        query = params.get("q", "").strip().casefold()
        if len(query) > 120:
            raise ValidationError("search too long")
        if query:
            rows = [tx for tx in rows if query in tx.merchant.casefold() or query in tx.transaction_id.casefold()]
        limit = bounded_int(params.get("limit", 50), "limit", 1, 250)
        offset = bounded_int(params.get("offset", 0), "offset", 0, 1_000_000)
        rows.reverse()
        return {
            "total": len(rows),
            "limit": limit,
            "offset": offset,
            "items": [asdict(tx) for tx in rows[offset:offset + limit]],
        }

    def forecast(self, params: dict) -> dict:
        days = bounded_int(params.get("days", 30), "days", 1, 90)
        opening = signed_minor(params.get("opening", 0))
        income = finite_float(params.get("income_shock", 0), "income shock", -1, 2)
        expense = finite_float(params.get("expense_shock", 0), "expense shock", -1, 2)
        paths = bounded_int(params.get("paths", 400), "paths", 100, 2000)
        return forecast.forecast_cashflow(
            analytics.daily_cashflow(self.get_transactions(params)),
            days=days,
            opening_minor=opening,
            paths=paths,
            income_shock=income,
            expense_shock=expense,
        )

    def risk(self, params: dict) -> dict:
        selected = self.get_transactions(params)
        selected_ids = {tx.transaction_id for tx in selected}
        # Include history before the filter start, never transactions after end.
        all_params = {key: params[key] for key in ("account", "end") if key in params}
        history = self.get_transactions(all_params)
        scored = risk.rule_alerts(history)
        filtered = [row for row in scored if row["transaction_id"] in selected_ids]
        ranked = sorted(filtered, key=lambda row: (-row["score"], row["transaction_id"]))
        limit = bounded_int(params.get("limit", 100), "limit", 1, 250)
        return {"summary": risk.alert_summary(filtered), "items": ranked[:limit], "total": len(filtered)}

    def anomalies(self, params: dict) -> dict:
        rows = risk.rule_alerts(self.get_transactions(params))
        result = risk.anomaly_model(rows)
        if result.get("available"):
            limit = bounded_int(params.get("limit", 100), "limit", 1, 250)
            result["ranked"] = result["ranked"][:limit]
        return result

    def create_cases(self, body: dict) -> dict:
        threshold = finite_float(body.get("threshold", 60), "threshold", 1, 100)
        rows = risk.rule_alerts(self.repo.transactions())
        return {"created": self.repo.create_cases(rows, threshold)}

    def update_case(self, body: dict) -> dict:
        case_id = bounded_int(body.get("case_id"), "case ID", 1, 1_000_000_000)
        version = bounded_int(body.get("version"), "version", 1, 1_000_000_000)
        state = choice(body.get("state"), set(TRANSITIONS), "state")
        note = body.get("note", "")
        if note:
            note = text_field(note, "note", 500)
        elif note != "":
            raise ValidationError("note must be text")
        return self.repo.update_case(case_id, state, note, version)

    def reconciliation(self, params: dict) -> dict:
        transactions = self.get_transactions(params)
        as_of = params.get("as_of") or max((tx.day for tx in transactions), default=date.today().isoformat())
        grace = bounded_int(params.get("grace", 2), "grace", 0, 30)
        result = analytics.reconciliation(transactions, self.repo.settlements(), parse_day(as_of), grace)
        limit = bounded_int(params.get("limit", 100), "limit", 1, 250)
        result["items"] = result["items"][:limit]
        return result

    def budget(self, params: dict) -> dict:
        transactions = self.get_transactions(params)
        month = params.get("month") or max((tx.day[:7] for tx in transactions), default=date.today().isoformat()[:7])
        parse_day(month + "-01")
        return {"month": month, "items": analytics.budget_report(transactions, self.repo.budgets(), month)}

    def set_budget(self, body: dict) -> dict:
        category = choice(body.get("category"), CATEGORIES, "category")
        limit = minor_units(body.get("limit"))
        self.repo.set_budget(category, limit)
        return {"category": category, "limit_minor": limit}

    def economics(self, params: dict) -> dict:
        txs = self.get_transactions(params)
        def tariff(prefix: str, default: int) -> economics.Tariff:
            return economics.Tariff(
                bounded_int(params.get(prefix + "_bps", default), "basis points", 0, 10000),
                nonnegative_minor(params.get(prefix + "_fixed", 0)),
                nonnegative_minor(params.get(prefix + "_monthly", 0)),
            )
        base = tariff("base", 120)
        alternative = tariff("alternative", 95)
        result = economics.compare_tariffs(txs, base, alternative)
        result["observed"] = economics.observed_fees(txs, self.repo.settlements())
        result["sensitivity"] = economics.fee_sensitivity(txs, base, [50, 75, 100, 125, 150, 175, 200])
        return result

    def quality(self) -> dict:
        transactions = self.repo.transactions()
        return {
            "count": len(transactions),
            "unique_ids": len({tx.transaction_id for tx in transactions}),
            "currencies": sorted({tx.currency for tx in transactions}),
            "ledger": self.repo.ledger_integrity(),
            "audit": self.repo.verify_audit(),
            "note": "Accepted records only. This is not verification of source authenticity.",
        }

    def export_transactions(self, params: dict) -> bytes:
        return csv_bytes(CSV_FIELDS, (tx.csv_row() for tx in self.get_transactions(params)))

    def export_daily(self, params: dict) -> bytes:
        rows = analytics.daily_cashflow(self.get_transactions(params))
        fields = ("day", "inflow_sar", "outflow_sar", "net_sar", "cumulative_sar", "posted")
        return csv_bytes(fields, ({
            "day": row["day"],
            "inflow_sar": money(row["inflow_minor"]),
            "outflow_sar": money(row["outflow_minor"]),
            "net_sar": money(row["net_minor"]),
            "cumulative_sar": money(row["cumulative_minor"]),
            "posted": row["posted"],
        } for row in rows), sanitize=False)

    def benchmark(self) -> dict:
        """Isolated synthetic experiment; never mixes imported records with labels."""
        transactions, _, labels = generate_demo()
        scored = risk.rule_alerts(transactions)
        model = risk.anomaly_model(scored)
        split = model.get("split_timestamp") or scored[int(len(scored) * .7)]["timestamp"]
        holdout = [row for row in scored if row["timestamp"] >= split]
        result = {
            "dataset": "deterministic synthetic transactions, seed 42",
            "total": len(transactions),
            "holdout": len(holdout),
            "rule": risk.evaluate_labels(holdout, labels, "score", 60),
            "ml": None,
            "warning": "Injected patterns are illustrative; metrics cannot establish real-world fraud performance.",
        }
        if model.get("available"):
            result["ml"] = risk.evaluate_labels(model["ranked"], labels, "anomaly_percentile", 97)
        return result

    def samples(self, kind: str) -> bytes:
        transactions, settlements, _ = generate_demo()
        if kind == "transactions":
            return demo_transaction_csv(transactions)
        if kind == "settlements":
            return demo_settlement_csv(settlements)
        raise ValidationError("unknown sample")
