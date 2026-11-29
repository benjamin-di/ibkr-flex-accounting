"""Command-line interface for ibkr-flex-accounting."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

from . import account, reporting, store


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    cfg = store.configuration(args.config)
    result, rejected = store.bootstrap(args.archive, cfg, base_currency=args.base_currency)
    if args.compact:
        store.compact(result)
    if not result["reports"]:
        print(f"No valid Flex snapshots found in {args.archive} (rejected: {len(rejected)})", file=sys.stderr)
        return 1
    store.save(args.output, result)
    print(f"Accepted {len(result['reports'])} Flex windows; rejected {len(rejected)}; wrote {args.output}")
    return 0


def _cmd_collect(args: argparse.Namespace) -> int:
    cfg = store.configuration(args.config)
    token = os.environ.get(args.token_env, "")
    existing = account.load(args.store) if args.store.exists() else account.empty_store()
    existing, rejected = store.bootstrap(
        args.archive, cfg, known=store.known_shas(existing), into=existing, base_currency=args.base_currency
    )
    when = reporting.date(args.as_of) if args.as_of else dt.date.today()
    updated, acks, findings = store.collect(
        existing,
        cfg,
        args.state_dir,
        args.archive,
        when,
        token=token,
        base_currency=args.base_currency,
    )
    store.compact(updated)
    store.save(args.store, updated)
    for state_path, state, _ in acks:
        reporting.acknowledge(state_path, state)
    summary = {
        "reports": len(updated["reports"]),
        "acknowledged": len(acks),
        "rejected_archive": len(rejected),
        "findings": findings,
    }
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    data = account.load(args.store)
    when = reporting.date(args.as_of) if args.as_of else dt.date.today()
    latest_report = account.latest(data, when)
    if latest_report is None:
        print(f"No Flex snapshot on or before {when}", file=sys.stderr)
        return 1
    summary = {
        "account": latest_report["account"],
        "base_currency": latest_report.get("base_currency"),
        "latest_window": [latest_report["start"], latest_report["end"]],
        "generated_at": latest_report["generated_at"],
        "nav": latest_report["nav"],
        "positions": len(latest_report["positions"]),
        "cash_currencies": [c["ccy"] for c in latest_report["cash"]],
        "controls": latest_report["controls"],
        "issues": latest_report["issues"],
        "total_windows": len(data["reports"]),
    }
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_prune(args: argparse.Namespace) -> int:
    data = account.load(args.store)
    removed = store.prune_superseded(args.archive, data)
    print(json.dumps({"removed": removed, "count": len(removed)}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ibkr-flex",
        description="Strict, resumable Interactive Brokers Flex Web Service v3 accounting CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_boot = sub.add_parser("bootstrap", help="Build a normalized account store from archived Flex XML files.")
    p_boot.add_argument("--archive", type=Path, required=True, help="Directory of *-ibkr-flex-*.xml files.")
    p_boot.add_argument("--config", type=Path, required=True, help="Path to ibkr-flex.yaml configuration.")
    p_boot.add_argument("--output", type=Path, required=True, help="Output JSON store path.")
    p_boot.add_argument("--base-currency", default=None, help="Enforce a specific base currency (default: infer).")
    p_boot.add_argument("--compact", action="store_true", help="Compact superseded period activity payloads.")
    p_boot.set_defaults(func=_cmd_bootstrap)

    p_col = sub.add_parser("collect", help="Run one resumable multi-lane Flex collection cycle.")
    p_col.add_argument("--archive", type=Path, required=True, help="Immutable XML archive directory.")
    p_col.add_argument("--config", type=Path, required=True, help="Path to ibkr-flex.yaml configuration.")
    p_col.add_argument("--state-dir", type=Path, required=True, help="Directory for per-lane request journals.")
    p_col.add_argument("--store", type=Path, required=True, help="Normalized JSON store path.")
    p_col.add_argument("--as-of", default=None, help="Reporting date YYYY-MM-DD (default: today).")
    p_col.add_argument("--token-env", default="IBKR_FLEX_TOKEN", help="Env var holding the Flex Web Service token.")
    p_col.add_argument("--base-currency", default=None, help="Enforce a specific base currency (default: infer).")
    p_col.set_defaults(func=_cmd_collect)

    p_ins = sub.add_parser("inspect", help="Print latest NAV, controls, and issues from a normalized store.")
    p_ins.add_argument("--store", type=Path, required=True, help="Normalized JSON store path.")
    p_ins.add_argument("--as-of", default=None, help="As-of date YYYY-MM-DD (default: today).")
    p_ins.set_defaults(func=_cmd_inspect)

    p_prune = sub.add_parser("prune", help="Safely remove superseded period XMLs while keeping all daily originals.")
    p_prune.add_argument("--archive", type=Path, required=True, help="Immutable XML archive directory.")
    p_prune.add_argument("--store", type=Path, required=True, help="Normalized JSON store path.")
    p_prune.set_defaults(func=_cmd_prune)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
