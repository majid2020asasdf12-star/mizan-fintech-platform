"""Shared validation, precise money and transaction contracts."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

MAX_ROWS = 50_000
MAX_BYTES = 8 * 1024 * 1024
MAX_AMOUNT = 100_000_000_000  # minor units per entry
CHANNELS = {"POS", "ECOM", "TRANSFER", "ATM", "OTHER"}
STATUSES = {"SETTLED", "PENDING", "FAILED", "REFUNDED"}
DIRECTIONS = {"IN", "OUT"}
CATEGORIES = {"sales", "salary", "rent", "supplier", "utilities", "food", "transport", "refund", "other", "transfer", "fees", "subscription"}
CSV_FIELDS = (
    "transaction_id",
    "timestamp",
    "account_id",
    "direction",
    "amount",
    "currency",
    "merchant",
    "category",
    "channel",
    "status",
)
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,80}\Z")


class ValidationError(ValueError):
    """Input does not satisfy a documented contract."""


class ConflictError(ValueError):
    """An immutable entity conflicts with a previous request."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_time(value: str) -> str:
    """Require an explicit offset; normalize UTC with microsecond precision."""
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("offset missing")
        result = result.astimezone(timezone.utc)
        if not 1900 <= result.year <= 2100:
            raise ValueError("year outside supported range")
        return result.isoformat(timespec="microseconds")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError("timestamp must be ISO 8601 with timezone") from exc


def parse_day(value: str) -> date:
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("noncanonical date")
        result = date.fromisoformat(value)
        if not 1900 <= result.year <= 2100:
            raise ValueError("year outside supported range")
        return result
    except (ValueError, TypeError) as exc:
        raise ValidationError("date must be YYYY-MM-DD") from exc


def text_field(value: Any, name: str, maximum: int = 120) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be text")
    result = value.strip()
    if not result or len(result) > maximum or any(ord(c) < 32 for c in result):
        raise ValidationError(f"invalid {name}")
    return result


def identifier(value: Any, name: str) -> str:
    result = text_field(value, name, 80)
    if not IDENTIFIER.fullmatch(result):
        raise ValidationError(f"invalid identifier: {name}")
    return result


def choice(value: Any, options: set[str], name: str) -> str:
    if not isinstance(value, str) or value not in options:
        raise ValidationError(f"invalid {name}: allowed {', '.join(sorted(options))}")
    return value


def minor_units(value: Any) -> int:
    """Convert a positive SAR amount to exact halalas; reject rounding."""
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0 or amount > Decimal(MAX_AMOUNT) / 100:
            raise ValidationError("amount outside positive supported range")
        if amount != amount.quantize(Decimal("0.01")):
            raise ValidationError("amount must have at most two decimal places")
        cents = amount * 100
        if cents != cents.to_integral_value():
            raise ValidationError("amount must have at most two decimal places")
        return int(cents)
    except (InvalidOperation, OverflowError) as exc:
        raise ValidationError("invalid amount") from exc


def money(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


def safe_ratio(a: float, b: float) -> float | None:
    return a / b if b else None


def bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    try:
        if isinstance(value, bool) or not re.fullmatch(r"-?\d+", str(value)):
            raise ValueError
        result = int(value)
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"{name} must be an integer") from exc
    if not minimum <= result <= maximum:
        raise ValidationError(f"{name} must be {minimum}..{maximum}")
    return result


def finite_float(value: Any, name: str, low: float, high: float) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        result = float(value)
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"{name} must be numeric") from exc
    if not math.isfinite(result) or not low <= result <= high:
        raise ValidationError(f"{name} must be {low}..{high}")
    return result


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Transaction:
    transaction_id: str
    timestamp: str
    account_id: str
    direction: str
    amount_minor: int
    currency: str
    merchant: str
    category: str
    channel: str
    status: str

    @classmethod
    def from_mapping(cls, row: dict[str, Any]) -> Transaction:
        missing = set(CSV_FIELDS) - row.keys()
        if missing:
            raise ValidationError(f"missing fields: {', '.join(sorted(missing))}")
        return cls(
            transaction_id=identifier(row["transaction_id"], "transaction_id"),
            timestamp=parse_time(row["timestamp"]),
            account_id=identifier(row["account_id"], "account_id"),
            direction=choice(row["direction"], DIRECTIONS, "direction"),
            amount_minor=minor_units(row["amount"]),
            currency=choice(row["currency"], {"SAR"}, "currency"),
            merchant=text_field(row["merchant"], "merchant"),
            category=choice(row["category"], CATEGORIES, "category"),
            channel=choice(row["channel"], CHANNELS, "channel"),
            status=choice(row["status"], STATUSES, "status"),
        )

    @property
    def signed_minor(self) -> int:
        return self.amount_minor if self.direction == "IN" else -self.amount_minor

    @property
    def is_posted(self) -> bool:
        return self.status == "SETTLED"

    @property
    def day(self) -> str:
        return self.timestamp[:10]

    @property
    def fingerprint(self) -> str:
        return digest(asdict(self))

    def csv_row(self) -> dict[str, Any]:
        result = asdict(self)
        result["amount"] = money(result.pop("amount_minor"))
        return result


@dataclass(frozen=True, slots=True)
class RejectedRow:
    line: int
    reason: str


@dataclass(slots=True)
class ParsedCSV:
    transactions: list[Transaction]
    rejected: list[RejectedRow]
    total: int


def decode_csv(raw: bytes) -> str:
    if len(raw) > MAX_BYTES:
        raise ValidationError("CSV exceeds 8 MiB")
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("CSV must use UTF-8") from exc
    if "\x00" in decoded:
        raise ValidationError("CSV contains NUL")
    return decoded


def parse_csv(raw: bytes) -> ParsedCSV:
    source = io.StringIO(decode_csv(raw), newline="")
    reader = csv.DictReader(source, strict=True)
    accepted: list[Transaction] = []
    rejected: list[RejectedRow] = []
    total = 0
    try:
        headers = reader.fieldnames or []
        if len(set(headers)) != len(headers) or set(headers) != set(CSV_FIELDS):
            raise ValidationError("CSV headers must match the supplied sample exactly")
        for row in reader:
            total += 1
            if total > MAX_ROWS:
                raise ValidationError("CSV exceeds row limit")
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValidationError("incorrect column count")
                accepted.append(Transaction.from_mapping(row))
            except ValidationError as exc:
                rejected.append(RejectedRow(reader.line_num, str(exc)))
    except csv.Error as exc:
        raise ValidationError("malformed CSV") from exc
    return ParsedCSV(accepted, rejected, total)


def spreadsheet_safe(value: Any) -> Any:
    """Prevent formula interpretation on human-facing CSV exports."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def csv_bytes(fields: Iterable[str], rows: Iterable[dict[str, Any]], *, sanitize: bool = True) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(fields), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: spreadsheet_safe(value) if sanitize else value for key, value in row.items()})
    return stream.getvalue().encode("utf-8-sig")
