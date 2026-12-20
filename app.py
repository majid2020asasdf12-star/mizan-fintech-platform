"""MIZAN command line and local web application entrypoint."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import webbrowser
from pathlib import Path

from mizan import __version__
from mizan.core import ConflictError, ValidationError, MAX_BYTES
from mizan.server import LocalServer
from mizan.service import Service, parse_settlements
from mizan.storage import Repository


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MIZAN | FinTech intelligence lab")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--db", default="data/mizan.sqlite3", help="local SQLite path")
    commands = parser.add_subparsers(dest="command")
    serve = commands.add_parser("serve", help="launch loopback dashboard")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--demo", action="store_true", help="import fictional data first")
    serve.add_argument("--no-browser", action="store_true")
    commands.add_parser("demo", help="load deterministic fictional dataset")
    imports = commands.add_parser("import", help="import UTF-8 transaction CSV")
    imports.add_argument("file", type=Path)
    imports.add_argument("--allow-rejected", action="store_true")
    settlement = commands.add_parser("settlements", help="import processor settlement CSV")
    settlement.add_argument("file", type=Path)
    report = commands.add_parser("report", help="generate JSON analysis")
    report.add_argument("kind", choices=("overview", "forecast", "risk", "anomalies", "reconciliation", "economics", "quality", "benchmark"))
    report.add_argument("--account")
    report.add_argument("--start")
    report.add_argument("--end")
    report.add_argument("--output", type=Path)
    samples = commands.add_parser("samples", help="write fictional CSV templates")
    samples.add_argument("directory", type=Path)
    export = commands.add_parser("export", help="export transactions or cashflows")
    export.add_argument("kind", choices=("transactions", "cashflow"))
    export.add_argument("file", type=Path)
    export.add_argument("--account")
    export.add_argument("--start")
    export.add_argument("--end")
    return parser


def read_limited(path: Path) -> bytes:
    if path.stat().st_size > MAX_BYTES:
        raise ValidationError("input file exceeds size limit")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValidationError("input file exceeds size limit")
    return data


def print_json(payload: dict, output: Path | None = None):
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    if output:
        output.write_text(text + "\n", encoding="utf-8")
        print(f"Wrote {output}")
    else:
        print(text)


def filters(args: argparse.Namespace) -> dict:
    return {key: getattr(args, key) for key in ("account", "start", "end") if getattr(args, key, None)}


def serve(service: Service, port: int, demo: bool, browser: bool) -> int:
    if not 0 <= port <= 65535:
        raise ValidationError("invalid port")
    if demo:
        print_json(service.demo())
    with LocalServer(port, service) as server:
        print(f"MIZAN running at {server.origin}\nCtrl+C to stop. Local use only.", flush=True)
        if browser:
            webbrowser.open(server.origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    try:
        service = Service(Repository(args.db))
        command = args.command or "serve"
        if command == "serve":
            return serve(service, getattr(args, "port", 8765), getattr(args, "demo", False), not getattr(args, "no_browser", False))
        if command == "demo":
            print_json(service.demo())
        elif command == "import":
            result = service.import_csv(read_limited(args.file), strict=not args.allow_rejected)
            print_json(result)
            return 0 if result["committed"] else 2
        elif command == "settlements":
            print_json(service.repo.import_settlements(parse_settlements(read_limited(args.file))))
        elif command == "samples":
            args.directory.mkdir(parents=True, exist_ok=True)
            for kind in ("transactions", "settlements"):
                path = args.directory / f"{kind}.csv"
                path.write_bytes(service.samples(kind))
                print(path)
        elif command == "export":
            handler = service.export_transactions if args.kind == "transactions" else service.export_daily
            args.file.write_bytes(handler(filters(args)))
            print(f"Wrote {args.file}")
        elif command == "report":
            handler = getattr(service, args.kind)
            result = handler() if args.kind in {"quality", "benchmark"} else handler(filters(args))
            print_json(result, args.output)
        return 0
    except (ValidationError, ConflictError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
