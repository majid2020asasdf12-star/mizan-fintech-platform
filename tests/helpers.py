from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from mizan.core import CSV_FIELDS, Transaction, csv_bytes


def tx(transaction_id="T1", day="2026-01-01", amount="10.00", **changes):
    row = {
        "transaction_id": transaction_id,
        "timestamp": day + "T12:00:00+00:00",
        "account_id": "A1",
        "direction": "IN",
        "amount": amount,
        "currency": "SAR",
        "merchant": "Shop",
        "category": "sales",
        "channel": "POS",
        "status": "SETTLED",
    }
    row.update(changes)
    return Transaction.from_mapping(row)


def tx_csv(*rows):
    return csv_bytes(CSV_FIELDS, [row.csv_row() if isinstance(row, Transaction) else row for row in rows], sanitize=False)


def daily_series(days=100, start=date(2026, 1, 1)):
    rows = []
    cumulative = 0
    for index in range(days):
        incoming = 10000 + (index % 7) * 100
        outgoing = 6000 + (index % 7) * 50
        cumulative += incoming - outgoing
        rows.append({
            "day": (start + timedelta(days=index)).isoformat(),
            "inflow_minor": incoming,
            "outflow_minor": outgoing,
            "net_minor": incoming - outgoing,
            "cumulative_minor": cumulative,
            "posted": 2,
        })
    return rows
