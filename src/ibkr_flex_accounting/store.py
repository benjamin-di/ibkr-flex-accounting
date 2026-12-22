"""Persistence and multi-lane acquisition for IBKR Flex-owned accounts.

Archived Flex XML is sufficient to bootstrap the normalized account store;
superseded period windows can be compacted in memory and safely pruned on disk
while retaining every daily generation.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from decimal import Decimal
from pathlib import Path

import yaml

from . import account, reporting
from ._io import atomic_write

_ARCHIVE_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}-ibkr-flex-([0-9a-f]{16})\.xml$")


def configuration(path: str | Path) -> dict:
    """Load YAML configuration with IBKR_FLEX_* environment overrides."""
    result = yaml.safe_load(Path(path).read_text()) or {}
    for key in ("account", "query_id", "query_name", "token_expires", "base_currency"):
        result[key] = os.environ.get("IBKR_FLEX_" + key.upper()) or result.get(key)
    return result


def known_shas(store: dict) -> set[str]:
    """Content a store has already weighed: accepted reports and generations it superseded."""
    return {r["sha256"] for r in store["reports"]} | set(store.get("superseded", ()))


def bootstrap(
    archive: str | Path,
    config: dict,
    *,
    known: frozenset[str] | set[str] = frozenset(),
    into: dict | None = None,
    base_currency: str | None = None,
) -> tuple[dict, list[dict]]:
    """Rebuild accepted source windows from immutable XML without network access."""
    store, rejected = (account.empty_store() if into is None else into), []
    prefixes = {sha[:16] for sha in known}
    effective_base = base_currency if base_currency is not None else config.get("base_currency")
    for path in sorted(Path(archive).glob("*-ibkr-flex-*.xml")):
        named = _ARCHIVE_NAME.match(path.name)
        if named and named.group(1) in prefixes:
            continue
        try:
            payload = path.read_bytes()
            if hashlib.sha256(payload).hexdigest() in known:
                continue
            parsed = account.parse(
                payload,
                account=config["account"],
                query_name=config["query_name"],
                source=str(path),
                timezone=config.get("timezone", "America/New_York"),
                base_currency=effective_base,
            )
            account.merge(store, parsed, in_place=True)
        except (reporting.ReportingError, OSError) as exc:
            rejected.append(dict(code="source_rejected", source=path.name, message=str(exc), retryable=False))
    return store, rejected


def missing_performance_days(store: dict, config: dict, when: dt.date | str):
    """Weekdays without a complete daily performance close, newest first."""
    complete = {
        r["end"] for r in periods(store, when) if r["start"] == r["end"] and (r.get("performance") or {}).get("mtm")
    }
    day = reporting.date(when) - dt.timedelta(days=1)
    start = max(reporting.date(config["anchor"]), day.replace(month=1, day=1) - dt.timedelta(days=1))
    while day >= start:
        if day.weekday() < 5 and str(day) not in complete:
            yield str(day)
        day -= dt.timedelta(days=1)


def missing_performance_day(store: dict, config: dict, when: dt.date | str) -> str | None:
    return next(missing_performance_days(store, config, when), None)


def collect(
    store: dict,
    config: dict,
    state_dir: str | Path,
    archive: str | Path,
    when: dt.date | str,
    *,
    token: str | None,
    now: dt.datetime | None = None,
    transport=reporting.request,
    base_currency: str | None = None,
) -> tuple[dict, list[tuple[Path, dict, dt.date]], list[dict]]:
    """Independent daily, period and history requests; a slow backfill blocks none.

    Each lane performs at most one network request/retrieval per invocation. The
    caller acknowledges retrieved sources only after atomic publication.
    """
    if not token:
        return (
            store,
            [],
            [
                dict(
                    code="source_token_unavailable",
                    lane="credentials",
                    retryable=True,
                    message="IBKR Flex token unavailable (unset); latest accepted Flex retained",
                )
            ],
        )
    when = reporting.date(when)
    now = now or dt.datetime.now(dt.UTC)
    effective_base = base_currency if base_currency is not None else config.get("base_currency")
    ytd, mtd = str(when.replace(month=1, day=1)), str(when.replace(day=1))
    windows: dict[str, tuple[str, str]] = {"daily": (str(when), str(when))}

    def last_generated(window):
        return max((r["generated_at"] for r in store["reports"] if (r["start"], r["end"]) == window), default="")

    periods_to_refresh = list(dict.fromkeys(((ytd, str(when)), (mtd, str(when)))))
    windows["period"] = min(periods_to_refresh, key=last_generated)
    valid = {(p["start"], p["end"]) for p in periods(store, when)}

    def detail_unavailable(window, required):
        def query_lacked(report, detail):
            return any(
                i.get("detail") == detail
                and str(i.get("message", "")).startswith("Missing ")
                and "broker performance total" not in str(i.get("message", ""))
                for i in report.get("issues", [])
            )

        return window in valid and any(
            (r["start"], r["end"]) == window
            and r["generated_at"][:10] > window[1]
            and not all((r.get("performance") or {}).get(k) for k in required)
            and not any(query_lacked(r, k) for k in required if not (r.get("performance") or {}).get(k))
            for r in store["reports"]
        )

    unavailable = []
    for day in missing_performance_days(store, config, when):
        if detail_unavailable((day, day), ("mtm",)):
            unavailable.append((day, day))
            continue
        windows["performance_history"] = (day, day)
        break
    start = reporting.date(config.get("history_start", config["anchor"]))
    history_end = when.replace(month=1, day=1) - dt.timedelta(days=1)
    while start <= history_end:
        end = min(history_end, start.replace(month=12, day=31), start + dt.timedelta(days=364))
        window = (str(start), str(end))
        matching = [r for r in store["reports"] if (r["start"], r["end"]) == window]
        complete = any(
            r.get("period") and all((r.get("performance") or {}).get(k) for k in ("mtm", "realized_unrealized"))
            for r in matching
        )
        if not complete:
            if not detail_unavailable(window, ("mtm", "realized_unrealized")):
                windows["history"] = window
                break
            unavailable.append(window)
        start = end + dt.timedelta(days=1)
    acknowledgements, findings = [], []
    if unavailable:
        shown = ", ".join(f"{a}/{b}" for a, b in unavailable[:5]) + (" …" if len(unavailable) > 5 else "")
        findings.append(
            dict(
                code="source_detail_unavailable",
                lane="backfill",
                retryable=False,
                message=f"Broker performance detail is absent from {len(unavailable)} accepted window(s) "
                f"generated after their close; not requested again: {shown}",
            )
        )

    def final(window):
        return any(
            (r["start"], r["end"]) == window
            and r["generated_at"][:10] > window[1]
            and (r.get("performance") or {}).get("mtm")
            and window in valid
            for r in store["reports"]
        )

    def _parser(payload, **kwargs):
        return account.parse(payload, base_currency=effective_base, **kwargs)

    for lane, window in windows.items():
        path = Path(state_dir) / (lane + ".json")
        parsed, state = None, None
        if lane in ("daily", "period") and final(window):
            continue
        try:
            parsed, state = reporting.acquisition(
                config,
                path,
                archive,
                when,
                window,
                token=token,
                now=now,
                transport=transport,
                parser=_parser,
                shared_records=reporting.token_records(state_dir, token),
            )
            if parsed is not None:
                store = account.merge(store, parsed)
                acknowledgements.append((path, state, when))
        except reporting.ReportingError as error:
            affected_window = error.window
            if parsed is not None and state is not None and not error.retryable:
                pending = state.pop("pending")
                affected_window = [pending["start"], pending["end"]]
                state["rejected"] = dict(
                    window=affected_window,
                    source=parsed["source"],
                    retry_after=(now + dt.timedelta(hours=1)).isoformat(),
                    code=error.code,
                    message=str(error),
                    retryable=False,
                )
                atomic_write(path, json.dumps(state))
            findings.append(
                dict(
                    code="source_pending" if error.retryable else "source_rejected",
                    lane=lane,
                    window=affected_window,
                    message=str(error),
                    retryable=error.retryable,
                    provider_code=error.code,
                )
            )
        except (json.JSONDecodeError, reporting.JournalError):
            try:
                data = path.read_bytes()
                backup = path.with_suffix(".invalid-" + hashlib.sha256(data).hexdigest()[:16])
                atomic_write(backup, data)
                path.unlink()
            except OSError:
                pass
            findings.append(
                dict(
                    code="source_pending",
                    lane=lane,
                    message="Damaged Flex request state archived; next scheduled run will request again",
                    retryable=True,
                )
            )
        except OSError:
            findings.append(
                dict(
                    code="source_pending",
                    lane=lane,
                    message="Flex request state or archive temporarily unavailable",
                    retryable=True,
                )
            )
    return store, acknowledgements, findings


_RESOLVED: dict = {}


def _content_key(store, *parts):
    """Cache identity: the object and the accepted reports it holds (merge replaces, never mutates)."""
    return (
        id(store),
        tuple((r.get("sha256"), r.get("generated_at"), r.get("start"), r.get("end")) for r in store["reports"]),
        *parts,
    )


def _memo(key, compute, store):
    """The store object is retained with its result so an address cannot be recycled for another store."""
    entry = _RESOLVED.get(key)
    if entry is None or entry[0] is not store:
        if len(_RESOLVED) > 64:
            _RESOLVED.clear()
        entry = _RESOLVED[key] = (store, compute())
    return entry[1]


def _priority(report: dict) -> tuple[str, str, str]:
    """One definition of 'newest' for posting ownership, shared by resolution and compaction."""
    return (report["generated_at"], report["start"], report["end"])


def superseded(store: dict) -> list[dict]:
    """Period windows that can never own a posting."""
    windows = [r for r in store["reports"] if r["start"] != r["end"]]
    return [
        r
        for r in windows
        if any(
            o is not r
            and o["start"] == r["start"]
            and o["end"] >= r["end"]
            and set(r.get("sections", [])) <= set(o.get("sections", []))
            and _priority(o) > _priority(r)
            for o in windows
        )
    ]


def _period_original(payload: bytes) -> bool:
    """Deletion needs positive raw-byte evidence of one period, never a daily."""
    try:
        root = reporting.xml(payload)
        statements = root.findall("./FlexStatements/FlexStatement")
        if (
            root.tag != "FlexQueryResponse"
            or root.get("type") != "AF"
            or not root.get("queryName")
            or len(statements) != 1
            or len(root.findall(".//FlexStatement")) != 1
        ):
            return False
        statement = statements[0]
        return bool(
            statement.get("accountId")
            and reporting.date(statement.get("fromDate")) < reporting.date(statement.get("toDate"))
        )
    except (ValueError, LookupError):
        return False


def _has_covering_original(payload: bytes, by_prefix: dict[str, Path], reports: list[dict]) -> bool:
    """SHA-only supersession must still have a complete, retained raw replacement."""
    root = reporting.xml(payload)
    statement = root.find("./FlexStatements/FlexStatement")
    assert statement is not None
    start, end = (reporting.date(statement.get(key)) for key in ("fromDate", "toDate"))
    try:
        generated = dt.datetime.strptime(statement.get("whenGenerated", ""), "%Y%m%d;%H%M%S")
    except ValueError:
        return False
    sections = {section.tag for section in statement}
    for report in reports:
        path = by_prefix.get(report["sha256"][:16])
        if path is None:
            continue
        candidate = path.read_bytes()
        if hashlib.sha256(candidate).hexdigest() != report["sha256"] or not _period_original(candidate):
            continue
        other_root = reporting.xml(candidate)
        other = other_root.find("./FlexStatements/FlexStatement")
        assert other is not None
        try:
            generation = dt.datetime.strptime(other.get("whenGenerated", ""), "%Y%m%d;%H%M%S")
        except ValueError:
            continue
        other_start, other_end = (reporting.date(other.get(key)) for key in ("fromDate", "toDate"))
        if (
            other_root.get("queryName") == root.get("queryName")
            and other.get("accountId") == statement.get("accountId")
            and other_start == start
            and other_end >= end
            and (generation, other_start, other_end) > (generated, start, end)
            and sections <= {section.tag for section in other}
        ):
            return True
    return False


def prune_superseded(archive: str | Path, store: dict) -> list[str]:
    """Prune superseded period originals while retaining every daily generation."""
    archive = Path(archive)
    by_prefix: dict[str, Path] = {}
    for path in archive.glob("*-ibkr-flex-*.xml"):
        named = _ARCHIVE_NAME.match(path.name)
        if named:
            by_prefix[named.group(1)] = path
    covered = superseded(store)
    covered_ids = {id(r) for r in covered}
    doomed = {sha: by_prefix[sha[:16]] for sha in store.get("superseded", ()) if sha[:16] in by_prefix}
    for r in covered:
        if r["sha256"][:16] not in by_prefix:
            continue
        covering = [
            o
            for o in store["reports"]
            if id(o) not in covered_ids
            and o is not r
            and o["start"] == r["start"]
            and o["end"] >= r["end"]
            and _priority(o) > _priority(r)
            and set(r.get("sections", [])) <= set(o.get("sections", []))
        ]
        if any(
            o["sha256"][:16] in by_prefix
            and hashlib.sha256(by_prefix[o["sha256"][:16]].read_bytes()).hexdigest() == o["sha256"]
            for o in covering
        ):
            doomed[r["sha256"]] = by_prefix[r["sha256"][:16]]
    removed: list[str] = []
    for sha, path in sorted(doomed.items(), key=lambda item: item[1].name):
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != sha:
            continue
        if not _period_original(payload):
            continue
        if not _has_covering_original(payload, by_prefix, [r for r in store["reports"] if id(r) not in covered_ids]):
            continue
        path.unlink()
        removed.append(path.name)
    return removed


def compact(store: dict) -> dict:
    """Drop activity payloads from superseded period windows while keeping closes and performance."""
    for r in superseded(store):
        if r.get("activity"):
            r["activity"], r["compacted"] = {}, True
    _RESOLVED.clear()
    return store


def periods(store: dict, when: dt.date | str) -> list[dict]:
    """Latest broker-reported result per exact window, never spliced with estimates."""
    when_str = str(reporting.date(when))
    complete = _memo(_content_key(store, "periods"), lambda: _periods(store, "9999-12-31"), store)
    return [r for r in complete if r["end"] <= when_str]


def _periods(store: dict, when: dt.date | str) -> list[dict]:
    navs = nav_history(store, when)
    results = []
    for report in store["reports"]:
        period = report.get("period")
        if not period or reporting.date(report["end"]) > reporting.date(when):
            continue
        opening = str(reporting.date(report["start"]) - dt.timedelta(days=1))
        if any(
            day in navs and abs(Decimal(period[side]) - Decimal(navs[day]["total"])) > account.TOL
            for day, side in ((opening, "opening"), (report["end"], "closing"))
        ):
            continue  # A restated endpoint invalidates the old period result.
        results.append(dict(period, performance=report.get("performance")))
    return results


def nav_history(store: dict, when: dt.date | str) -> dict[str, dict]:
    """Latest generation for each broker NAV date, including rows in wider reports."""
    when_str = str(reporting.date(when))
    complete = _memo(_content_key(store, "nav_history"), lambda: _nav_history(store, "9999-12-31"), store)
    return {day: row for day, row in complete.items() if day <= when_str}


def _nav_history(store: dict, when: dt.date | str) -> dict[str, dict]:
    selected: dict[str, tuple[tuple[str, str], dict]] = {}
    for report in store["reports"]:
        for day, nav in report["nav_history"].items():
            if reporting.date(day) > reporting.date(when):
                continue
            priority = (report["generated_at"], report["start"])
            if day not in selected or priority > selected[day][0]:
                selected[day] = (priority, nav)
    return {day: row[1] for day, row in sorted(selected.items())}


def activity(store: dict, section: str, when: dt.date | str, *, issues=None, predicate=None) -> list[dict]:
    """Resolve complete-window replacements, then corrections by broker identity."""
    if issues is None and predicate is None:
        when_str = str(reporting.date(when))
        complete = _memo(
            _content_key(store, "activity", section), lambda: _activity(store, section, "9999-12-31"), store
        )
        return [row for row in complete if row["posting_date"] <= when_str]
    return _activity(store, section, when, issues=issues, predicate=predicate)


def _activity(store: dict, section: str, when: dt.date | str, *, issues=None, predicate=None) -> list[dict]:
    candidates = [r for r in store["reports"] if section in r.get("sections", [])]
    priority = _priority
    selected: dict = {}
    conflicted: dict = {}
    for report in sorted(candidates, key=priority):
        fund_dates: dict = {}
        if section == "CashTransactions":
            for fund in report["activity"].get("StmtFunds", []):
                if fund.get("levelOfDetail") == "Currency" and fund.get("transactionID"):
                    fund_dates.setdefault((fund["transactionID"], fund.get("currency")), []).append(fund)
        for raw in report["activity"].get(section, []):
            row = dict(raw)
            if predicate and not predicate(row):
                continue
            try:
                raw_day = row.get("reportDate") or row.get("date") or row.get("tradeDate") or row.get("dateTime")
                if section == "CashTransactions":
                    reporting.number(row, "amount")
                    reporting.date(row.get("dateTime"))
                    if not row.get("currency") or not row.get("transactionID"):
                        raise reporting.ReportingError("Cash transaction identity or currency is missing")
                    raw_day = row.get("dateTime")
                    postings = fund_dates.get((row.get("transactionID"), row.get("currency")), [])
                    if postings:
                        matches = [
                            p
                            for p in postings
                            if abs(reporting.number(p, "amount") - reporting.number(row, "amount")) <= Decimal("0.011")
                        ]
                        dates = {p.get("reportDate") for p in matches}
                        if len(dates) != 1 or None in dates:
                            raise reporting.ReportingError("Cash transaction differs from Statement of Funds")
                        raw_day = dates.pop()
                if not raw_day:
                    continue
                day = str(reporting.date(raw_day))
                if not report["start"] <= day <= report["end"]:
                    continue
            except reporting.ReportingError as error:
                if issues is None:
                    raise
                issues.append(
                    dict(
                        code="income_detail_unavailable",
                        isin=row.get("isin"),
                        ccy=row.get("currency"),
                        message=str(error),
                    )
                )
                continue
            stable = row.get("transactionID") or row.get("ibExecID")
            if stable and section == "CashTransactions":
                key: tuple = (stable, row.get("currency"), row.get("type"), row.get("description"))
            elif stable and section == "Trades":
                key = (stable, row.get("currency"))
            else:
                key = (
                    (stable, row.get("currency"), row.get("levelOfDetail"), row.get("conid"), row.get("type"))
                    if stable
                    else (json.dumps(row, sort_keys=True),)
                )
            old = selected.get(key)
            if conflicted.get(key, "") >= report["generated_at"]:
                continue
            if old and old[0] == report["generated_at"] and old[2] != row:
                if issues is None:
                    raise reporting.ReportingError("Conflicting activity at the same broker generation")
                issues.append(
                    dict(
                        code="income_detail_unavailable",
                        isin=row.get("isin"),
                        ccy=row.get("currency"),
                        message="Conflicting activity at the same broker generation",
                    )
                )
                selected.pop(key)
                conflicted[key] = report["generated_at"]
                continue
            selected[key] = (report["generated_at"], day, row, report)
    result = []
    for _, day, row, report in sorted(selected.values(), key=lambda r: (r[1], json.dumps(r[2], sort_keys=True))):
        owner = max((r for r in candidates if r["start"] <= day <= r["end"]), key=priority)
        if day <= str(when) and owner is report:
            result.append(dict(row, source=report["source"], posting_date=day))
    return result


def income_facts(store: dict, when: dt.date | str) -> dict:
    """Flex payment evidence for cross-account dividend/coupon reconciliation."""
    entitlements, grouped, unmatched, receipts, issues = [], {}, [], [], []
    when_date = reporting.date(when)
    changes = activity(store, "ChangeInDividendAccruals", when_date, issues=issues)
    latest_report = account.latest(store, when_date)
    if latest_report:
        changes += [dict(r, source=latest_report["source"]) for r in latest_report["dividend_inventory"]]
    for row in changes:
        if not row.get("isin") or not row.get("exDate") or not row.get("payDate"):
            continue
        if "Re" in str(row.get("code") or "").split(";"):
            continue
        try:
            entitlements.append(
                dict(
                    account="IBKR",
                    isin=row["isin"],
                    ccy=row["currency"],
                    ex_date=str(reporting.date(row["exDate"])),
                    pay_date=str(reporting.date(row["payDate"])),
                    gross_per_unit=float(reporting.number(row, "grossRate")),
                    gross_local=float(reporting.number(row, "grossAmount")),
                    net_local=float(reporting.number(row, "netAmount")),
                    source=row["source"],
                )
            )
        except (reporting.ReportingError, KeyError) as error:
            issues.append(
                dict(
                    code="income_detail_unavailable",
                    isin=row.get("isin"),
                    ccy=row.get("currency"),
                    message="Invalid dividend entitlement: " + str(error),
                )
            )

    def relevant_receipt(row):
        return bool(row.get("isin")) and (
            row.get("type") in ("Dividends", "Withholding Tax", "Payment In Lieu Of Dividends")
            or (
                row.get("type") == "Bond Interest Received"
                and "bond coupon payment" in row.get("description", "").casefold()
            )
        )

    for row in activity(store, "CashTransactions", when_date, issues=issues, predicate=relevant_receipt):
        kind = row.get("type", "")
        coupon = kind == "Bond Interest Received" and "bond coupon payment" in row.get("description", "").casefold()
        if kind not in ("Dividends", "Withholding Tax", "Payment In Lieu Of Dividends") and not coupon:
            continue
        if not row.get("isin"):
            continue
        day = row["posting_date"]
        grouped.setdefault((row["isin"], row["currency"], day), []).append(row)
    for (isin, currency, day), rows in grouped.items():
        gross = sum((reporting.number(r, "amount") for r in rows if r["type"] != "Withholding Tax"), Decimal(0))
        net = sum((reporting.number(r, "amount") for r in rows), Decimal(0))
        coupon = any(r["type"] == "Bond Interest Received" for r in rows)
        value_dates = {str(reporting.date(r["dateTime"])) for r in rows}
        matches = {
            (e["ex_date"], e["gross_per_unit"])
            for e in entitlements
            if (e["isin"], e["ccy"]) == (isin, currency) and e["pay_date"] in value_dates | {day}
        }
        common = dict(
            account="IBKR",
            isin=isin,
            ccy=currency,
            cash_date=day,
            amount_local=float(net),
            gross_local=float(gross),
            source=rows[-1]["source"],
            posting_id="+".join(sorted(r["transactionID"] for r in rows)),
            kind="coupon" if coupon else "dividend",
        )
        if gross > 0 and (coupon or len(matches) == 1):
            ex, rate = (day, None) if coupon else next(iter(matches))
            if rate is not None and rate <= 0:
                unmatched.append(common)
                continue
            receipts.append(dict(common, ex_date=ex, **({"gross_per_unit": rate} if rate else {})))
        else:
            unmatched.append(common)
    issues.extend(
        dict(
            code="income_detail_unavailable",
            isin=r["isin"],
            ccy=r["ccy"],
            message="Cash income has no unique reported entitlement",
            retryable=(when_date - dt.date.fromisoformat(r["cash_date"])).days <= 7,
        )
        for r in unmatched
    )
    return dict(
        income_receipts=receipts,
        income_entitlements=entitlements,
        unmatched_income=unmatched,
        dividend_checkpoints=[],
        issues=issues,
    )


def save(path: str | Path, store: dict) -> None:
    # Machine-read and rewritten on every run: indentation was over a third of a year's file.
    atomic_write(Path(path), json.dumps(store, sort_keys=True, separators=(",", ":")) + "\n")
