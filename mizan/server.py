"""Loopback-only HTTP service. No internet exposure or external integrations."""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .core import ConflictError, MAX_BYTES, ValidationError, canonical
from .service import Service, parse_settlements

LOG = logging.getLogger("mizan")
ASSETS = Path(__file__).resolve().parent.parent / "templates"


class RateLimiter:
    def __init__(self, maximum: int = 160, seconds: int = 60):
        self.maximum = maximum
        self.seconds = seconds
        self.requests = deque()
        self.lock = threading.Lock()

    def accept(self) -> bool:
        now = time.monotonic()
        with self.lock:
            while self.requests and self.requests[0] <= now - self.seconds:
                self.requests.popleft()
            if len(self.requests) >= self.maximum:
                return False
            self.requests.append(now)
            return True


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16

    def __init__(self, port: int, service: Service):
        self.service = service
        self.token = secrets.token_urlsafe(32)
        self.limiter = RateLimiter()
        self.heavy_lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    server: LocalServer
    protocol_version = "HTTP/1.0"
    server_version = "MIZAN"
    sys_version = ""

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def log_message(self, fmt, *args):
        # Never log query strings, bodies, customer names or tokens.
        return

    def respond(self, status: int, content: bytes, content_type: str, filename: str | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(content)

    def json(self, status: int, payload: dict | list):
        self.respond(status, canonical(payload).encode("utf-8"), "application/json; charset=utf-8")

    def guard(self, write: bool = False) -> bool:
        host = self.headers.get("Host", "")
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if host not in allowed:
            self.json(403, {"error": "invalid host"})
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{item}" for item in allowed}:
            self.json(403, {"error": "invalid origin"})
            return False
        if not self.server.limiter.accept():
            self.json(429, {"error": "local rate limit reached"})
            return False
        if write and not secrets.compare_digest(self.headers.get("X-Mizan-Token", ""), self.server.token):
            self.json(403, {"error": "missing or invalid session token"})
            return False
        return True

    def parse_path(self):
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc or len(self.path) > 4096:
            raise ValidationError("invalid request path")
        try:
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=30)
        except ValueError as exc:
            raise ValidationError("invalid query") from exc
        if any(len(values) != 1 for values in query.values()):
            raise ValidationError("duplicate query parameter")
        return parsed.path, {key: values[0] for key, values in query.items()}

    def read_body(self, max_size: int, media_type: str) -> bytes:
        if self.headers.get("Transfer-Encoding"):
            raise ValidationError("transfer encoding unsupported")
        if self.headers.get_content_type() != media_type:
            raise ValidationError(f"Content-Type must be {media_type}")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError as exc:
            raise ValidationError("valid Content-Length required") from exc
        if not 0 <= size <= max_size:
            raise ValidationError("request body exceeds limit")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValidationError("incomplete request body")
        return raw

    def read_json(self) -> dict:
        try:
            result = json.loads(self.read_body(16_384, "application/json"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("invalid JSON") from exc
        if not isinstance(result, dict):
            raise ValidationError("JSON object required")
        return result

    def handle_error(self, exc: Exception):
        if isinstance(exc, ConflictError):
            self.json(409, {"error": str(exc)})
        elif isinstance(exc, ValidationError):
            self.json(400, {"error": str(exc)})
        else:
            LOG.error("internal request error: %s", type(exc).__name__)
            self.json(500, {"error": "internal processing error"})

    def heavy(self, callback):
        if not self.server.heavy_lock.acquire(blocking=False):
            self.json(503, {"error": "analysis already running; retry shortly"})
            return
        try:
            self.json(200, callback())
        finally:
            self.server.heavy_lock.release()

    def do_GET(self):
        try:
            if not self.guard():
                return
            path, params = self.parse_path()
            service = self.server.service
            static = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                "/style.css": ("style.css", "text/css; charset=utf-8"),
            }
            if path in static:
                filename, media = static[path]
                self.respond(200, (ASSETS / filename).read_bytes(), media)
                return
            if path == "/api/session":
                self.json(200, {"token": self.server.token, "mode": "local research"})
                return
            if path == "/api/health":
                self.json(200, {"status": "ok", "mode": "loopback"})
                return
            routes = {
                "/api/overview": service.overview,
                "/api/transactions": service.transaction_page,
                "/api/reconciliation": service.reconciliation,
                "/api/budget": service.budget,
                "/api/economics": service.economics,
            }
            if path in routes:
                self.json(200, routes[path](params))
                return
            heavy = {
                "/api/risk": lambda: service.risk(params),
                "/api/anomalies": lambda: service.anomalies(params),
                "/api/forecast": lambda: service.forecast(params),
                "/api/benchmark": service.benchmark,
            }
            if path in heavy:
                self.heavy(heavy[path])
                return
            if path == "/api/cases":
                self.json(200, service.repo.cases()[:250])
                return
            if path == "/api/audit":
                self.json(200, {"integrity": service.repo.verify_audit(), "events": service.repo.audit_events()})
                return
            if path == "/api/quality":
                self.json(200, service.quality())
                return
            exports = {
                "/export/transactions.csv": lambda: service.export_transactions(params),
                "/export/cashflow.csv": lambda: service.export_daily(params),
                "/sample/transactions.csv": lambda: service.samples("transactions"),
                "/sample/settlements.csv": lambda: service.samples("settlements"),
            }
            if path in exports:
                self.respond(200, exports[path](), "text/csv; charset=utf-8", path.rsplit("/", 1)[-1])
                return
            self.json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.handle_error(exc)

    def do_POST(self):
        try:
            if not self.guard(write=True):
                return
            path, params = self.parse_path()
            service = self.server.service
            if path == "/api/import":
                raw = self.read_body(MAX_BYTES, "text/csv")
                strict = params.get("strict", "1") != "0"
                self.json(200, service.import_csv(raw, strict=strict))
                return
            if path == "/api/settlements":
                raw = self.read_body(MAX_BYTES, "text/csv")
                self.json(200, service.repo.import_settlements(parse_settlements(raw)))
                return
            body = self.read_json()
            if path == "/api/demo":
                self.heavy(service.demo)
                return
            if path == "/api/cases/create":
                self.heavy(lambda: service.create_cases(body))
                return
            if path == "/api/cases/update":
                self.json(200, service.update_case(body))
                return
            if path == "/api/budget":
                self.json(200, service.set_budget(body))
                return
            self.json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self.handle_error(exc)
