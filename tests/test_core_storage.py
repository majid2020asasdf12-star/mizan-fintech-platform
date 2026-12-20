from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from mizan.core import (
    ConflictError, ValidationError, Transaction, bounded_int, canonical,
    csv_bytes, digest, finite_float, identifier, minor_units, money,
    parse_csv, parse_day, parse_time, safe_ratio, spreadsheet_safe,
)
from mizan.service import Service, nonnegative_minor, parse_settlements, signed_minor
from mizan.storage import Repository
from tests.helpers import tx, tx_csv


class MoneyTests(unittest.TestCase):
    def test_exact_minor_units(self):
        self.assertEqual(minor_units("0.01"), 1)
        self.assertEqual(minor_units("12.30"), 1230)
        self.assertEqual(minor_units("1000000000.00"), 100_000_000_000)

    def test_invalid_amounts(self):
        for value in ("0", "-1", "0.001", "0.010000000000000000000000000000000000001", "NaN", "Infinity", "abc", "1000000000.01", True):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                minor_units(value)

    def test_signed_and_zero(self):
        self.assertEqual(nonnegative_minor("0.00"), 0)
        self.assertEqual(signed_minor("-12.34"), -1234)
        self.assertEqual(signed_minor("12.34"), 1234)
        self.assertEqual(signed_minor("-0.0"), 0)

    def test_money_rendering(self):
        self.assertEqual(money(1), "0.01")
        self.assertEqual(money(-150), "-1.50")
        self.assertEqual(money(0), "0.00")

    def test_ratio_zero(self):
        self.assertIsNone(safe_ratio(10, 0))
        self.assertEqual(safe_ratio(0, 2), 0)
        self.assertEqual(safe_ratio(2, 4), .5)


class ValidationTests(unittest.TestCase):
    def test_timezone_normalization(self):
        self.assertEqual(parse_time("2026-01-01T02:00:00+03:00"), "2025-12-31T23:00:00.000000+00:00")
        self.assertEqual(parse_time("2026-01-01T00:00:00Z"), "2026-01-01T00:00:00.000000+00:00")

    def test_invalid_time(self):
        for value in ("2026-01-01", "2026-01-01T12:00:00", "yesterday", "2026-02-30T12:00Z"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_time(value)

    def test_invalid_day(self):
        for value in ("2026-02-30", "20260101", "2026-W01-1", "9999-01-01", "bad", None):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_day(value)

    def test_identifier(self):
        self.assertEqual(identifier("A-1:02", "ID"), "A-1:02")
        for value in ("<script>", "a b", "", "a" * 81, 1, "a\n1"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                identifier(value, "ID")

    def test_integer_limits(self):
        self.assertEqual(bounded_int("10", "n", 1, 10), 10)
        for value in (True, 1.2, "1.0", "-1", "11", None):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                bounded_int(value, "n", 1, 10)

    def test_float_limits(self):
        self.assertEqual(finite_float(".5", "x", 0, 1), .5)
        for value in (float("nan"), float("inf"), "2", False, None):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                finite_float(value, "x", 0, 1)

    def test_canonical_hash(self):
        self.assertEqual(digest({"a": 1, "b": 2}), digest({"b": 2, "a": 1}))
        self.assertNotEqual(digest({"a": 1}), digest({"a": 2}))
        self.assertIn("ع", canonical({"a": "ع"}))

    def test_transaction_contract(self):
        row = tx(direction="OUT", amount="20.25")
        self.assertEqual(row.signed_minor, -2025)
        self.assertTrue(row.is_posted)
        self.assertFalse(replace(row, status="FAILED").is_posted)
        self.assertEqual(Transaction.from_mapping(row.csv_row()), row)

    def test_invalid_transaction_fields(self):
        for kwargs in ({"currency": "USD"}, {"status": "DONE"}, {"direction": "CREDIT"}, {"channel": "WEB"}, {"category": "unknown"}, {"merchant": ""}, {"merchant": "x\x01"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                tx(**kwargs)

    def test_missing_fields(self):
        row = tx().csv_row()
        del row["merchant"]
        with self.assertRaises(ValidationError):
            Transaction.from_mapping(row)


class CSVTests(unittest.TestCase):
    def test_roundtrip_unicode(self):
        original = tx(merchant="متجر جدة, فرع 1")
        parsed = parse_csv(tx_csv(original))
        self.assertEqual(parsed.transactions, [original])
        self.assertEqual(parsed.total, 1)
        self.assertFalse(parsed.rejected)

    def test_partial_invalid_rows(self):
        bad = tx("BAD").csv_row()
        bad["amount"] = "0.001"
        parsed = parse_csv(tx_csv(tx(), bad))
        self.assertEqual(parsed.total, 2)
        self.assertEqual(len(parsed.transactions), 1)
        self.assertEqual(parsed.rejected[0].line, 3)

    def test_bad_headers(self):
        for raw in (b"id,amount\n1,2\n", b"", b"a,a\n"):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                parse_csv(raw)

    def test_invalid_encoding(self):
        with self.assertRaises(ValidationError):
            parse_csv(b"\xff\xff")

    def test_null_character(self):
        with self.assertRaises(ValidationError):
            parse_csv(b"a\x00")

    def test_column_count(self):
        raw = tx_csv(tx())
        raw = raw.rstrip(b"\r\n") + b",extra\n"
        parsed = parse_csv(raw)
        self.assertEqual(len(parsed.rejected), 1)

    def test_export_formula_guard(self):
        for value in ("=1+1", "+cmd", "-cmd", "@SUM(1)", "  =SUM(2)"):
            self.assertTrue(spreadsheet_safe(value).startswith("'"))
        self.assertEqual(spreadsheet_safe("Shop"), "Shop")
        self.assertEqual(spreadsheet_safe(-10), -10)
        self.assertIn(b"'=1+1", csv_bytes(["name"], [{"name": "=1+1"}]))

    def test_settlement_contract(self):
        raw = b"reference,transaction_id,net_amount,fee,settlement_day\nR1,T1,9.00,1.00,2026-01-02\n"
        rows = parse_settlements(raw)
        self.assertEqual(rows[0]["settled_minor"], 900)
        self.assertEqual(rows[0]["fee_minor"], 100)

    def test_bad_settlement(self):
        raw = b"reference,transaction_id,net_amount,fee,settlement_day\nR1,T1,9,-1,2026-01-02\n"
        with self.assertRaises(ValidationError):
            parse_settlements(raw)


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = Repository(Path(self.directory.name) / "data.sqlite")
        self.service = Service(self.repo)

    def tearDown(self):
        self.directory.cleanup()

    def test_initial_empty(self):
        self.assertEqual(self.repo.transactions(), [])
        self.assertTrue(self.repo.ledger_integrity()["valid"])
        self.assertTrue(self.repo.verify_audit()["valid"])

    def test_double_entry(self):
        incoming = tx("IN", amount="50.00")
        outgoing = tx("OUT", amount="12.50", direction="OUT")
        pending = tx("P", amount="999", status="PENDING")
        self.repo.import_transactions([incoming, outgoing, pending])
        self.assertEqual(self.repo.balances(), {"cash:A1": 3750, "external:clearing": -3750})
        integrity = self.repo.ledger_integrity()
        self.assertTrue(integrity["valid"])
        self.assertEqual(integrity["legs"], 4)

    def test_idempotency(self):
        original = tx()
        self.assertEqual(self.repo.import_transactions([original])["inserted"], 1)
        self.assertEqual(self.repo.import_transactions([original])["repeated"], 1)
        self.assertEqual(len(self.repo.transactions()), 1)
        self.assertEqual(self.repo.ledger_integrity()["legs"], 2)

    def test_conflicting_batch_rolls_back(self):
        self.repo.import_transactions([tx()])
        with self.assertRaises(ConflictError):
            self.repo.import_transactions([tx("NEW"), tx(amount="11")])
        self.assertEqual([t.transaction_id for t in self.repo.transactions()], ["T1"])
        self.assertEqual(self.repo.verify_audit()["checked"], 1)

    def test_duplicate_inside_batch(self):
        original = tx()
        result = self.repo.import_transactions([original, original])
        self.assertEqual(result, {"inserted": 1, "repeated": 1})

    def test_account_filter(self):
        self.repo.import_transactions([tx("T1"), tx("T2", account_id="A2")])
        self.assertEqual(self.repo.accounts(), ["A1", "A2"])
        self.assertEqual([r.transaction_id for r in self.repo.transactions("A2")], ["T2"])
        self.assertEqual(self.repo.transactions("A3"), [])

    def test_persistence(self):
        self.repo.import_transactions([tx()])
        reopened = Repository(self.repo.path)
        self.assertEqual(reopened.transactions(), [tx()])
        self.assertTrue(reopened.verify_audit()["valid"])

    def test_detect_ledger_tampering(self):
        self.repo.import_transactions([tx()])
        with self.repo.connect(write=True) as db:
            db.execute("UPDATE ledger SET amount_minor=amount_minor*2")
        integrity = self.repo.ledger_integrity()
        self.assertFalse(integrity["valid"])
        self.assertEqual(integrity["invalid_ids"], ["T1"])
        self.assertEqual(integrity["net_minor"], 0)

    def test_detect_audit_tampering(self):
        self.repo.import_transactions([tx()])
        with self.repo.connect(write=True) as db:
            db.execute("UPDATE audit SET details='{}'")
        result = self.repo.verify_audit()
        self.assertFalse(result["valid"])
        self.assertEqual(result["bad_sequence"], 1)

    def test_strict_csv_atomic(self):
        bad = tx("T2").csv_row()
        bad["currency"] = "USD"
        result = self.service.import_csv(tx_csv(tx(), bad))
        self.assertFalse(result["committed"])
        self.assertEqual(result["rejected_count"], 1)
        self.assertEqual(self.repo.transactions(), [])

    def test_partial_csv_opt_in(self):
        bad = tx("T2").csv_row()
        bad["currency"] = "USD"
        result = self.service.import_csv(tx_csv(tx(), bad), strict=False)
        self.assertTrue(result["committed"])
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(self.repo.transactions(), [tx()])

    def test_budget_update(self):
        self.repo.set_budget("rent", 50000)
        self.repo.set_budget("rent", 65000)
        self.assertEqual(self.repo.budgets(), {"rent": 65000})
        self.assertEqual(self.repo.verify_audit()["checked"], 2)

    def test_settlement_idempotency(self):
        self.repo.import_transactions([tx()])
        record = {"reference": "R1", "transaction_id": "T1", "settled_minor": 900, "fee_minor": 100, "settlement_day": "2026-01-02"}
        self.assertEqual(self.repo.import_settlements([record])["inserted"], 1)
        self.assertEqual(self.repo.import_settlements([record])["repeated"], 1)
        with self.assertRaises(ConflictError):
            self.repo.import_settlements([{**record, "fee_minor": 99}])
        self.assertEqual(self.repo.settlements(), [record])

    def test_settlement_requires_transaction(self):
        record = {"reference": "R1", "transaction_id": "T1", "settled_minor": 900, "fee_minor": 100, "settlement_day": "2026-01-02"}
        with self.assertRaises(ValidationError):
            self.repo.import_settlements([record])
        self.repo.import_transactions([tx(status="FAILED")])
        with self.assertRaises(ValidationError):
            self.repo.import_settlements([record])

    def test_case_workflow(self):
        self.repo.import_transactions([tx()])
        alerts = [{"transaction_id": "T1", "score": 70, "reasons": [{"code": "demo"}]}]
        self.assertEqual(self.repo.create_cases(alerts, 60), 1)
        self.assertEqual(self.repo.create_cases(alerts, 60), 0)
        case = self.repo.cases()[0]
        self.assertEqual(case["state"], "OPEN")
        with self.assertRaises(ValidationError):
            self.repo.update_case(case["case_id"], "RESOLVED", "note", 1)
        self.repo.update_case(case["case_id"], "REVIEW", "", 1)
        with self.assertRaises(ConflictError):
            self.repo.update_case(case["case_id"], "RESOLVED", "note", 1)
        with self.assertRaises(ValidationError):
            self.repo.update_case(case["case_id"], "RESOLVED", "", 2)
        self.repo.update_case(case["case_id"], "RESOLVED", "Reviewed evidence", 2)
        self.assertEqual(self.repo.cases()[0]["version"], 3)
        with self.assertRaises(ValidationError):
            self.repo.update_case(case["case_id"], "OPEN", "", 3)
        self.assertTrue(self.repo.verify_audit()["valid"])
