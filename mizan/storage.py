"""Transactional SQLite repository and double-entry cash movement ledger."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from .core import ConflictError, MAX_ROWS, Transaction, ValidationError, canonical, digest, utc_now

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS transactions (
    transaction_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    account_id TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('IN','OUT')),
    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
    currency TEXT NOT NULL CHECK(currency = 'SAR'),
    merchant TEXT NOT NULL,
    category TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    fingerprint TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tx_time ON transactions(timestamp);
CREATE INDEX IF NOT EXISTS tx_account_time ON transactions(account_id,timestamp);
CREATE TABLE IF NOT EXISTS ledger (
    transaction_id TEXT NOT NULL REFERENCES transactions(transaction_id),
    leg INTEGER NOT NULL CHECK(leg IN (1,2)),
    account TEXT NOT NULL,
    amount_minor INTEGER NOT NULL CHECK(amount_minor != 0),
    PRIMARY KEY(transaction_id,leg)
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL,
    previous_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cases (
    case_id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id TEXT NOT NULL UNIQUE REFERENCES transactions(transaction_id),
    score REAL NOT NULL CHECK(score >= 0 AND score <= 100),
    reasons TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('OPEN','REVIEW','RESOLVED','DISMISSED')),
    note TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS settlement (
    reference TEXT PRIMARY KEY,
    transaction_id TEXT NOT NULL UNIQUE REFERENCES transactions(transaction_id),
    settled_minor INTEGER NOT NULL CHECK(settled_minor >= 0),
    fee_minor INTEGER NOT NULL CHECK(fee_minor >= 0),
    settlement_day TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,
    limit_minor INTEGER NOT NULL CHECK(limit_minor > 0)
);
"""
TX_COLUMNS = tuple(Transaction.__dataclass_fields__)
TRANSITIONS = {
    "OPEN": {"REVIEW", "DISMISSED"},
    "REVIEW": {"RESOLVED", "DISMISSED", "OPEN"},
    "RESOLVED": set(),
    "DISMISSED": set(),
}


class Repository:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        finally:
            db.close()

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _audit(db: sqlite3.Connection, action: str, details: dict) -> str:
        previous = db.execute("SELECT event_hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        previous_hash = previous[0] if previous else "0" * 64
        timestamp = utc_now()
        payload = {
            "timestamp": timestamp,
            "action": action,
            "details": details,
            "previous_hash": previous_hash,
        }
        event_hash = digest(payload)
        db.execute(
            "INSERT INTO audit(timestamp,action,details,previous_hash,event_hash) VALUES (?,?,?,?,?)",
            (timestamp, action, canonical(details), previous_hash, event_hash),
        )
        return event_hash

    def import_transactions(self, transactions: list[Transaction]) -> dict:
        """Atomic batch; repeated identical IDs are no-ops, conflicts roll back."""
        inserted = 0
        repeated = 0
        with self.connect(write=True) as db:
            existing_count = db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            for tx in transactions:
                old = db.execute(
                    "SELECT fingerprint FROM transactions WHERE transaction_id=?",
                    (tx.transaction_id,),
                ).fetchone()
                if old:
                    if old[0] != tx.fingerprint:
                        raise ConflictError(f"transaction ID conflict: {tx.transaction_id}")
                    repeated += 1
                    continue
                if existing_count + inserted >= MAX_ROWS:
                    raise ValidationError("database transaction limit reached")
                values = asdict(tx)
                fields = ",".join(TX_COLUMNS) + ",fingerprint"
                placeholders = ",".join("?" for _ in range(len(TX_COLUMNS) + 1))
                db.execute(
                    f"INSERT INTO transactions({fields}) VALUES ({placeholders})",
                    tuple(values[k] for k in TX_COLUMNS) + (tx.fingerprint,),
                )
                if tx.is_posted:
                    db.executemany(
                        "INSERT INTO ledger(transaction_id,leg,account,amount_minor) VALUES (?,?,?,?)",
                        (
                            (tx.transaction_id, 1, f"cash:{tx.account_id}", tx.signed_minor),
                            (tx.transaction_id, 2, "external:clearing", -tx.signed_minor),
                        ),
                    )
                inserted += 1
            if inserted or repeated:
                self._audit(db, "IMPORT", {"inserted": inserted, "repeated": repeated})
        return {"inserted": inserted, "repeated": repeated}

    def transactions(self, account: str | None = None) -> list[Transaction]:
        sql = "SELECT * FROM transactions"
        params = ()
        if account is not None:
            sql += " WHERE account_id=?"
            params = (account,)
        sql += " ORDER BY timestamp, transaction_id"
        with self.connect() as db:
            rows = db.execute(sql, params).fetchall()
        return [Transaction(**{key: row[key] for key in TX_COLUMNS}) for row in rows]

    def accounts(self) -> list[str]:
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT account_id FROM transactions ORDER BY account_id")]

    def balances(self) -> dict[str, int]:
        with self.connect() as db:
            return dict(db.execute("SELECT account,SUM(amount_minor) FROM ledger GROUP BY account"))

    def ledger_integrity(self) -> dict:
        with self.connect() as db:
            bad = db.execute("""
                SELECT t.transaction_id FROM transactions t
                LEFT JOIN ledger l ON t.transaction_id=l.transaction_id
                GROUP BY t.transaction_id
                HAVING (t.status='SETTLED' AND (
                    COUNT(l.leg)!=2 OR COALESCE(SUM(l.amount_minor),0)!=0
                    OR SUM(CASE WHEN l.leg=1 AND l.account='cash:'||t.account_id
                        AND l.amount_minor=CASE t.direction WHEN 'IN' THEN t.amount_minor ELSE -t.amount_minor END
                        THEN 1 ELSE 0 END)!=1
                    OR SUM(CASE WHEN l.leg=2 AND l.account='external:clearing'
                        AND l.amount_minor=CASE t.direction WHEN 'IN' THEN -t.amount_minor ELSE t.amount_minor END
                        THEN 1 ELSE 0 END)!=1
                )) OR (t.status!='SETTLED' AND COUNT(l.leg)!=0)
            """).fetchall()
            legs = db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            total = db.execute("SELECT COALESCE(SUM(amount_minor),0) FROM ledger").fetchone()[0]
        return {"valid": not bad and total == 0, "legs": legs, "net_minor": total, "invalid_ids": [r[0] for r in bad]}

    def audit_events(self, limit: int = 100) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "details": json.loads(row["details"])} for row in rows]

    def verify_audit(self) -> dict:
        previous = "0" * 64
        count = 0
        with self.connect() as db:
            for row in db.execute("SELECT * FROM audit ORDER BY seq"):
                count += 1
                try:
                    data = json.loads(row["details"])
                    actual = digest({
                        "timestamp": row["timestamp"],
                        "action": row["action"],
                        "details": data,
                        "previous_hash": previous,
                    })
                except (ValueError, TypeError):
                    actual = "invalid"
                if row["previous_hash"] != previous or row["event_hash"] != actual:
                    return {"valid": False, "checked": count, "bad_sequence": row["seq"]}
                previous = actual
        return {"valid": True, "checked": count, "head": previous}

    def create_cases(self, alerts: list[dict], threshold: float) -> int:
        created = 0
        with self.connect(write=True) as db:
            for alert in alerts:
                if alert["score"] < threshold:
                    continue
                timestamp = utc_now()
                cursor = db.execute("""
                    INSERT INTO cases(transaction_id,score,reasons,state,created,updated)
                    VALUES (?,?,?,'OPEN',?,?) ON CONFLICT(transaction_id) DO NOTHING
                """, (alert["transaction_id"], alert["score"], canonical(alert["reasons"]), timestamp, timestamp))
                created += cursor.rowcount
            if created:
                self._audit(db, "CASES_CREATED", {"count": created, "threshold": threshold})
        return created

    def cases(self, state: str | None = None) -> list[dict]:
        sql = "SELECT * FROM cases"
        params = ()
        if state:
            sql += " WHERE state=?"
            params = (state,)
        sql += " ORDER BY score DESC,case_id"
        with self.connect() as db:
            return [{**dict(r), "reasons": json.loads(r["reasons"])} for r in db.execute(sql, params)]

    def update_case(self, case_id: int, state: str, note: str, version: int) -> dict:
        with self.connect(write=True) as db:
            old = db.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()
            if not old:
                raise ValidationError("case not found")
            if old["version"] != version:
                raise ConflictError("case was changed; refresh first")
            if state not in TRANSITIONS[old["state"]]:
                raise ValidationError("invalid case transition")
            if state in {"RESOLVED", "DISMISSED"} and not note.strip():
                raise ValidationError("closing a case requires a note")
            db.execute("UPDATE cases SET state=?,note=?,updated=?,version=version+1 WHERE case_id=?", (state, note, utc_now(), case_id))
            self._audit(db, "CASE_UPDATE", {"case_id": case_id, "from": old["state"], "to": state})
            return {"case_id": case_id, "state": state, "version": version + 1}

    def import_settlements(self, records: list[dict]) -> dict:
        inserted = repeated = 0
        with self.connect(write=True) as db:
            for record in records:
                fields = ("reference", "transaction_id", "settled_minor", "fee_minor", "settlement_day")
                values = tuple(record[field] for field in fields)
                old = db.execute("SELECT * FROM settlement WHERE reference=? OR transaction_id=?", values[:2]).fetchone()
                if old:
                    if tuple(old[field] for field in fields) != values:
                        raise ConflictError("settlement reference or transaction conflict")
                    repeated += 1
                    continue
                tx = db.execute("SELECT status,direction FROM transactions WHERE transaction_id=?", (record["transaction_id"],)).fetchone()
                if not tx or tx["status"] != "SETTLED" or tx["direction"] != "IN":
                    raise ValidationError("settlement must refer to a settled incoming payment")
                db.execute("INSERT INTO settlement VALUES (?,?,?,?,?)", values)
                inserted += 1
            if inserted:
                self._audit(db, "SETTLEMENT_IMPORT", {"count": inserted})
        return {"inserted": inserted, "repeated": repeated}

    def settlements(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM settlement ORDER BY settlement_day,reference")]

    def budgets(self) -> dict[str, int]:
        with self.connect() as db:
            return dict(db.execute("SELECT category,limit_minor FROM budgets ORDER BY category"))

    def set_budget(self, category: str, limit_minor: int) -> None:
        with self.connect(write=True) as db:
            db.execute("INSERT INTO budgets VALUES (?,?) ON CONFLICT(category) DO UPDATE SET limit_minor=excluded.limit_minor", (category, limit_minor))
            self._audit(db, "BUDGET_SET", {"category": category, "limit_minor": limit_minor})
