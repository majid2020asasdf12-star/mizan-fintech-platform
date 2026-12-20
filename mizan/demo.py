"""Deterministic, fictional Saudi-market sample data, never real customer records."""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone

from .core import CSV_FIELDS, Transaction, csv_bytes, money

SETTLEMENT_FIELDS = ("reference", "transaction_id", "net_amount", "fee", "settlement_day")


def generate_demo(days: int = 120, seed: int = 42, end: date = date(2026, 12, 1)) -> tuple[list[Transaction], list[dict], dict[str, bool]]:
    rng = random.Random(seed)
    start = end - timedelta(days=days - 1)
    transactions = []
    labels = {}
    settlements = []
    number = 0

    def add(day: date, hour: int, minute: int, account: str, direction: str, amount: int, merchant: str, category: str, channel: str, status: str = "SETTLED", injected: bool = False) -> Transaction:
        nonlocal number
        number += 1
        tx = Transaction.from_mapping({
            "transaction_id": f"DEMO-{number:06d}",
            "timestamp": datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc).isoformat(),
            "account_id": account,
            "direction": direction,
            "amount": money(amount),
            "currency": "SAR",
            "merchant": merchant,
            "category": category,
            "channel": channel,
            "status": status,
        })
        transactions.append(tx)
        labels[tx.transaction_id] = injected
        if tx.is_posted and direction == "IN" and channel in {"POS", "ECOM"}:
            # Intentionally omit some settlements and inject small mismatches.
            if rng.random() >= .045:
                fee = max(1, round(amount * .012))
                discrepancy = 125 if rng.random() < .025 and amount - fee > 125 else 0
                settlements.append({
                    "reference": f"ST-{number:06d}",
                    "transaction_id": tx.transaction_id,
                    "settled_minor": amount - fee - discrepancy,
                    "fee_minor": fee,
                    "settlement_day": (day + timedelta(days=rng.choice([0, 1, 1, 2]))).isoformat(),
                })
        return tx

    for index in range(days):
        day = start + timedelta(days=index)
        for account, multiplier in (("SHOP-JED", 1.0), ("SHOP-MAK", .7)):
            weekend = day.weekday() in {4, 5}
            count = rng.randint(7, 12) + (4 if weekend else 0)
            for _ in range(count):
                amount = max(800, round(rng.lognormvariate(8.55, .75) * multiplier))
                status = rng.choices(["SETTLED", "FAILED", "PENDING", "REFUNDED"], [94, 3, 2, 1])[0]
                add(day, rng.randint(6, 20), rng.randrange(60), account, "IN", amount, rng.choice(["Retail counter", "Online store", "Delivery portal"]), "sales", rng.choice(["POS", "ECOM"]), status)
            if index % 2 == 0:
                add(day, 9, 0, account, "OUT", round(rng.randint(12_000, 30_000) * multiplier), "Wholesale supply", "supplier", "TRANSFER")
            if day.day == 1:
                add(day, 7, 30, account, "OUT", round(120_000 * multiplier), "Commercial landlord", "rent", "TRANSFER")
            if day.day == 25:
                add(day, 8, 30, account, "OUT", round(250_000 * multiplier), "Payroll service", "salary", "TRANSFER")
            if day.weekday() == 0:
                add(day, 10, 10, account, "OUT", 3_500, "Cloud POS subscription", "subscription", "ECOM")
            if rng.random() < .4:
                add(day, 11, 5, account, "OUT", rng.randint(2_000, 9_000), "Courier service", "transport", "POS")
        if index > 20 and index % 17 == 0:
            for minute in range(8):
                add(day, 22, minute, "SHOP-JED", "OUT", 480_000, "Unusual demo merchant", "other", "ECOM", "FAILED" if minute < 2 else "SETTLED", True)
            add(day, 22, 12, "SHOP-MAK", "OUT", 1_450_000, "Unusual demo merchant", "other", "TRANSFER", injected=True)
    return sorted(transactions, key=lambda tx: (tx.timestamp, tx.transaction_id)), settlements, labels


def demo_transaction_csv(transactions: list[Transaction]) -> bytes:
    return csv_bytes(CSV_FIELDS, (tx.csv_row() for tx in transactions), sanitize=False)


def demo_settlement_csv(settlements: list[dict]) -> bytes:
    rows = (
        {
            "reference": row["reference"],
            "transaction_id": row["transaction_id"],
            "net_amount": money(row["settled_minor"]),
            "fee": money(row["fee_minor"]),
            "settlement_day": row["settlement_day"],
        }
        for row in settlements
    )
    return csv_bytes(SETTLEMENT_FIELDS, rows, sanitize=False)
