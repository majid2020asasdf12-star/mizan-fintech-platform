from __future__ import annotations

import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from mizan.core import ValidationError
from mizan.server import LocalServer, RateLimiter
from mizan.service import Service
from mizan.storage import Repository
from tests.helpers import tx, tx_csv

ROOT = Path(__file__).resolve().parent.parent


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = Service(Repository(Path(self.directory.name) / "mizan.db"))
        self.service.repo.import_transactions([
            tx("A", day="2026-01-01", merchant="Jeddah shop"),
            tx("B", day="2026-01-02", merchant="Makkah store", account_id="A2"),
            tx("C", day="2026-01-03", merchant="Jeddah shop", status="FAILED"),
        ])

    def tearDown(self):
        self.directory.cleanup()

    def test_overview_filters(self):
        report = self.service.overview({"account": "A2"})
        self.assertEqual(report["summary"]["transactions"], 1)
        self.assertEqual(report["summary"]["inflow_minor"], 1000)
        self.assertEqual(report["accounts"], ["A1", "A2"])

    def test_transaction_paging(self):
        page1 = self.service.transaction_page({"limit": 1})
        page2 = self.service.transaction_page({"limit": 1, "offset": 1})
        self.assertEqual(page1["total"], 3)
        self.assertEqual(page1["items"][0]["transaction_id"], "C")
        self.assertEqual(page2["items"][0]["transaction_id"], "B")

    def test_query_and_status(self):
        page = self.service.transaction_page({"q": "JEDDAH", "status": "SETTLED"})
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["transaction_id"], "A")

    def test_invalid_query_limits(self):
        for params in ({"limit": 251}, {"offset": -1}, {"q": "x" * 121}, {"status": "OTHER"}):
            with self.subTest(params=params), self.assertRaises(ValidationError):
                self.service.transaction_page(params)

    def test_date_filter_risk(self):
        report = self.service.risk({"start": "2026-01-03"})
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["items"][0]["prior_count"], 1)

    def test_csv_export(self):
        export = self.service.export_transactions({"account": "A2"}).decode("utf-8-sig")
        self.assertIn("Makkah store", export)
        self.assertNotIn("Jeddah shop", export)
        self.assertIn("10.00", export)

    def test_daily_export(self):
        export = self.service.export_daily({}).decode("utf-8-sig")
        self.assertIn("2026-01-03,0.00,0.00,0.00,20.00,0", export)

    def test_budget_month(self):
        self.service.set_budget({"category": "rent", "limit": "250.25"})
        result = self.service.budget({"month": "2026-01"})
        self.assertEqual(result["items"][0]["limit_minor"], 25025)
        with self.assertRaises(ValidationError):
            self.service.budget({"month": "2026-13"})

    def test_tariff_parameters(self):
        result = self.service.economics({"base_bps": 100, "alternative_bps": 0})
        self.assertEqual(result["base"]["payments"], 2)
        self.assertEqual(result["base"]["total_cost_minor"], 20)
        self.assertEqual(result["savings_minor"], 20)

    def test_demo_samples_parse(self):
        from mizan.core import parse_csv
        from mizan.service import parse_settlements
        sample = parse_csv(self.service.samples("transactions"))
        settlements = parse_settlements(self.service.samples("settlements"))
        ids = {record.transaction_id for record in sample.transactions}
        self.assertGreater(sample.total, 2000)
        self.assertFalse(sample.rejected)
        self.assertTrue(all(record["transaction_id"] in ids for record in settlements))


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.service = Service(Repository(Path(cls.directory.name) / "mizan.db"))
        cls.server = LocalServer(0, cls.service)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.directory.cleanup()

    def request(self, method, path, payload=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, path, body=payload, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            return response.status, dict(response.getheaders()), data
        finally:
            connection.close()

    def json_request(self, method, path, body=None, authenticated=False):
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if authenticated:
            headers["X-Mizan-Token"] = self.server.token
        status, _, data = self.request(method, path, payload, headers)
        return status, json.loads(data)

    def test_health(self):
        status, data = self.json_request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["mode"], "loopback")

    def test_index_and_security_headers(self):
        status, headers, data = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"MIZAN", data)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_asset_whitelist(self):
        for path in ("/app.js", "/style.css"):
            status, _, content = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertGreater(len(content), 100)
        status, _, _ = self.request("GET", "/../app.py")
        self.assertEqual(status, 404)

    def test_wrong_host_rejected(self):
        status, _, _ = self.request("GET", "/api/session", headers={"Host": "foreign.example"})
        self.assertEqual(status, 403)

    def test_cross_origin_rejected(self):
        status, _, _ = self.request("GET", "/api/session", headers={"Origin": "https://foreign.example"})
        self.assertEqual(status, 403)

    def test_session(self):
        status, data = self.json_request("GET", "/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(data["token"], self.server.token)
        self.assertGreaterEqual(len(data["token"]), 32)

    def test_mutation_needs_token(self):
        status, _ = self.json_request("POST", "/api/budget", {"category": "rent", "limit": "100"})
        self.assertEqual(status, 403)

    def test_authenticated_mutation(self):
        status, data = self.json_request("POST", "/api/budget", {"category": "fees", "limit": "123"}, True)
        self.assertEqual(status, 200)
        self.assertEqual(data["limit_minor"], 12300)

    def test_invalid_mutation(self):
        status, _ = self.json_request("POST", "/api/budget", {"category": "not-category", "limit": "100"}, True)
        self.assertEqual(status, 400)

    def test_duplicate_query(self):
        status, data = self.json_request("GET", "/api/overview?account=A&account=B")
        self.assertEqual(status, 400)
        self.assertIn("duplicate", data["error"])

    def test_missing_route(self):
        status, data = self.json_request("GET", "/api/missing")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"], "not found")

    def test_wrong_content_type(self):
        status, _, _ = self.request("POST", "/api/budget", b"{}", {"Content-Type": "text/plain", "X-Mizan-Token": self.server.token})
        self.assertEqual(status, 400)

    def test_json_object_required(self):
        status, _ = self.json_request("POST", "/api/budget", [1, 2], True)
        self.assertEqual(status, 400)

    def test_oversized_json(self):
        status, _ = self.json_request("POST", "/api/budget", {"long": "x" * 17000}, True)
        self.assertEqual(status, 400)

    def test_import_and_conflict(self):
        headers = {"Content-Type": "text/csv", "X-Mizan-Token": self.server.token}
        first = tx("HTTP-1", merchant="HTTP test shop")
        status, _, data = self.request("POST", "/api/import", tx_csv(first), headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["inserted"], 1)
        status, _, data = self.request("POST", "/api/import", tx_csv(tx("HTTP-1", amount="20")), headers)
        self.assertEqual(status, 409)
        self.assertIn("conflict", json.loads(data)["error"])

    def test_download_headers(self):
        status, headers, data = self.request("GET", "/sample/transactions.csv")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="transactions.csv"')
        self.assertIn(b"transaction_id", data)

    def test_quality_endpoint(self):
        status, data = self.json_request("GET", "/api/quality")
        self.assertEqual(status, 200)
        self.assertTrue(data["ledger"]["valid"])
        self.assertTrue(data["audit"]["valid"])


class RateLimitTests(unittest.TestCase):
    def test_window_and_expiry(self):
        limiter = RateLimiter(maximum=2, seconds=10)
        with patch("mizan.server.time.monotonic", side_effect=[0, 1, 2, 10, 11]):
            self.assertTrue(limiter.accept())
            self.assertTrue(limiter.accept())
            self.assertFalse(limiter.accept())
            self.assertTrue(limiter.accept())
            self.assertTrue(limiter.accept())


class CLITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name)
        self.db = self.path / "cli.sqlite"

    def tearDown(self):
        self.directory.cleanup()

    def invoke(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "app.py"), "--db", str(self.db), *map(str, args)],
            text=True,
            capture_output=True,
            timeout=20,
            cwd=ROOT,
        )

    def test_import_and_report(self):
        file = self.path / "tx.csv"
        file.write_bytes(tx_csv(tx(amount="123.45")))
        result = self.invoke("import", file)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["inserted"], 1)
        result = self.invoke("report", "overview")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["summary"]["inflow_minor"], 12345)

    def test_rejected_csv_exit_status(self):
        file = self.path / "invalid.csv"
        file.write_bytes(b"wrong,headers\n1,2\n")
        result = self.invoke("import", file)
        self.assertEqual(result.returncode, 2)
        self.assertIn("headers", result.stderr)

    def test_samples_and_export(self):
        samples = self.path / "samples"
        self.assertEqual(self.invoke("samples", samples).returncode, 0)
        self.assertTrue((samples / "transactions.csv").exists())
        self.assertTrue((samples / "settlements.csv").exists())
        file = self.path / "export.csv"
        self.assertEqual(self.invoke("export", "cashflow", file).returncode, 0)
        self.assertIn("inflow_sar", file.read_text(encoding="utf-8-sig"))

    def test_report_output(self):
        file = self.path / "quality.json"
        result = self.invoke("report", "quality", "--output", file)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(file.read_text())["ledger"]["valid"])
