"""Merchant unit economics and deterministic sensitivity analysis.

The tariff model is a user-defined scenario, not a Saudi market tariff.
Observed processor fees and modeled costs are reported separately.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from .core import Transaction, ValidationError, safe_ratio


def rounded_minor(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class Tariff:
    basis_points: int
    fixed_minor: int
    monthly_minor: int = 0

    def __post_init__(self):
        if not 0 <= self.basis_points <= 10_000:
            raise ValidationError("tariff basis points must be between 0 and 10000")
        if self.fixed_minor < 0 or self.monthly_minor < 0:
            raise ValidationError("tariff costs must be nonnegative")

    def payment_fee(self, amount_minor: int) -> int:
        return rounded_minor(Decimal(amount_minor) * self.basis_points / 10_000) + self.fixed_minor


def eligible_payments(transactions: list[Transaction]) -> list[Transaction]:
    return [
        tx for tx in transactions
        if tx.direction == "IN" and tx.is_posted and tx.channel in {"POS", "ECOM"}
    ]


def tariff_cost(payments: list[Transaction], tariff: Tariff) -> dict:
    observed_months = len({tx.day[:7] for tx in payments})
    gross = sum(tx.amount_minor for tx in payments)
    variable = sum(tariff.payment_fee(tx.amount_minor) for tx in payments)
    recurring = tariff.monthly_minor * observed_months
    total = variable + recurring
    return {
        "payments": len(payments),
        "gross_minor": gross,
        "per_payment_fees_minor": variable,
        "observed_months": observed_months,
        "monthly_cost_minor": recurring,
        "total_cost_minor": total,
        "effective_basis_points": safe_ratio(total * 10_000, gross),
        "net_after_modeled_cost_minor": gross - total,
    }


def compare_tariffs(transactions: list[Transaction], base: Tariff, alternative: Tariff) -> dict:
    eligible = eligible_payments(transactions)
    first = tariff_cost(eligible, base)
    second = tariff_cost(eligible, alternative)
    savings = first["total_cost_minor"] - second["total_cost_minor"]
    by_channel = defaultdict(list)
    for tx in eligible:
        by_channel[tx.channel].append(tx)
    breakdown = []
    for channel, rows in sorted(by_channel.items()):
        old = tariff_cost(rows, Tariff(base.basis_points, base.fixed_minor))
        new = tariff_cost(rows, Tariff(alternative.basis_points, alternative.fixed_minor))
        breakdown.append({
            "channel": channel,
            "payments": len(rows),
            "gross_minor": old["gross_minor"],
            "base_variable_minor": old["total_cost_minor"],
            "alternative_variable_minor": new["total_cost_minor"],
        })
    return {
        "base": first,
        "alternative": second,
        "savings_minor": savings,
        "relative_savings": safe_ratio(savings, first["total_cost_minor"]),
        "breakdown": breakdown,
        "scope": "Settled incoming POS/ECOM; one fixed monthly charge per observed month; hypothetical tariffs, no VAT or additional costs.",
    }


def observed_fees(transactions: list[Transaction], settlements: list[dict]) -> dict:
    eligible = {tx.transaction_id: tx for tx in eligible_payments(transactions)}
    groups = defaultdict(lambda: {"gross_minor": 0, "fee_minor": 0, "payments": 0})
    mismatches = 0
    for record in settlements:
        tx = eligible.get(record["transaction_id"])
        if tx is None:
            continue
        if record["settled_minor"] + record["fee_minor"] != tx.amount_minor or record["settlement_day"] < tx.day:
            mismatches += 1
            continue
        item = groups[tx.channel]
        item["gross_minor"] += tx.amount_minor
        item["fee_minor"] += record["fee_minor"]
        item["payments"] += 1
    rows = []
    for channel, item in sorted(groups.items()):
        rows.append({
            "channel": channel,
            **item,
            "effective_basis_points": safe_ratio(item["fee_minor"] * 10_000, item["gross_minor"]),
        })
    matched = sum(item["payments"] for item in rows)
    return {
        "eligible": len(eligible),
        "matched": matched,
        "excluded_mismatch": mismatches,
        "coverage": safe_ratio(matched, len(eligible)),
        "total_fee_minor": sum(item["fee_minor"] for item in rows),
        "channels": rows,
        "scope": "Matched settlement records only; not a statement of all costs.",
    }


def fee_sensitivity(transactions: list[Transaction], base: Tariff, alternatives: list[int]) -> list[dict]:
    eligible = eligible_payments(transactions)
    current = tariff_cost(eligible, base)["total_cost_minor"]
    rows = []
    for bps in sorted(set(alternatives)):
        scenario = Tariff(bps, base.fixed_minor, base.monthly_minor)
        modeled = tariff_cost(eligible, scenario)
        rows.append({
            "basis_points": bps,
            "total_cost_minor": modeled["total_cost_minor"],
            "savings_minor": current - modeled["total_cost_minor"],
        })
    return rows
