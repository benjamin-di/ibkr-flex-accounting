"""Read-only Flex acquisition and strict native-currency normalization.

The caller supplies the accounting parser, which owns broker closing FX.
Rejected candidates preserve accepted facts. Network errors never include
token-bearing URLs. One request or retrieval per scheduled lane attempt.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ._io import atomic_write

BASE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/"
RETRY_CODES = {1001, 1003, 1004, 1005, 1006, 1007, 1008, 1009, 1018, 1019, 1021}
TOKEN_ERROR_CODES = {1012, 1015}
# IBKR's temporary answer after too many failed attempts; it hides why the token failed.
LOCKOUT_CODE = 1025
REJECTION_COOLDOWN = dt.timedelta(hours=1)
LOCKOUT_COOLDOWN = dt.timedelta(hours=2)
# A refused token stays refused until it is replaced, and repeating it causes the lockout. One
# probe a day still notices a token IBKR has restored; a replaced token is used immediately.
TOKEN_COOLDOWN = dt.timedelta(hours=24)
D = Decimal
TOL = D("0.011")
MAX_RETRIEVAL_ATTEMPTS = 48  # about 24 hours at the 30-minute backoff cap


class ReportingError(ValueError):
    def __init__(self, message: str, *, retryable: bool = False, code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.code = code
        self.window: list[str] | None = None


class JournalError(ValueError):
    """A damaged request journal can be quarantined without changing accounting."""


def read_journal(path: Path) -> dict:
    try:
        state = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(state, dict):
            raise ValueError("object required")
        for name in ("pending", "rejected", "acquired_windows"):
            if name in state and not isinstance(state[name], dict):
                raise ValueError("object required")
        stamps = [state[k] for k in ("last_acquired_at",) if k in state]
        stamps += list(state.get("acquired_windows", {}).values())
        if state.get("pending"):
            p = state["pending"]
            if (
                not isinstance(p.get("scope"), dict)
                or not isinstance(p.get("reference"), str)
                or not isinstance(p.get("attempts"), int)
            ):
                raise ValueError("invalid pending reference")
            date(p["start"])
            date(p["end"])
            stamps.append(p["next_attempt"])
        if state.get("rejected"):
            stamps.append(state["rejected"]["retry_after"])
        for stamp in stamps:
            if dt.datetime.fromisoformat(stamp).tzinfo is None:
                raise ValueError("timezone required")
        return state
    except (ValueError, TypeError, KeyError):
        raise JournalError("Invalid Flex request journal") from None


def number(row: dict, key: str) -> Decimal:
    try:
        value = D(row[key])
        if not value.is_finite():
            raise InvalidOperation
        return value
    except (KeyError, InvalidOperation):
        raise ReportingError(f"Missing or invalid Flex numeric field: {key}") from None


def date(value: object) -> dt.date:
    text = str(value).split(";")[0].split(" ")[0]
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise ReportingError("Invalid Flex date") from None


def matches_window_start(value: object, start: dt.date) -> bool:
    """Flex sections may omit a weekend prefix, but never a reporting weekday."""
    first_weekday = start + dt.timedelta(days=7 - start.weekday()) if start.weekday() >= 5 else start
    return date(value) in (start, first_weekday)


def xml(payload: bytes, *, secrets: tuple[str, ...] = ()) -> ET.Element:
    if b"<!DOCTYPE" in payload.upper() or b"<!ENTITY" in payload.upper():
        raise ReportingError("Flex XML declarations are not allowed")
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        raise ReportingError("Invalid Flex XML response") from None
    error = root.findtext(".//ErrorCode")
    if error:
        code = int(error) if error.isdigit() else 0
        message = root.findtext(".//ErrorMessage") or ""
        for secret in secrets:
            if secret:
                message = message.replace(secret, "[redacted]")
        message = re.sub(r"https?://\S+", "[URL omitted]", message)
        message = " ".join(message.split())[:500]
        raise ReportingError(
            f"IBKR Flex error {code}" + (": " + message if message else ""),
            retryable=code in RETRY_CODES,
            code=code,
        )
    return root


def statement_url(value: str | None) -> str | None:
    """The GetStatement address IBKR returns with a reference, if it is safe to follow.

    IBKR's Flex Web Service v3 names the host that serves the statement in the
    SendRequest reply. Only an https IBKR GetStatement endpoint is accepted; the
    token is sent to it, so anything else falls back to the fixed service base.
    """
    try:
        parts = urllib.parse.urlsplit((value or "").strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or parts.port not in (None, 443)
        or parts.username
        or parts.password
        or not host.endswith(".interactivebrokers.com")
        or not parts.path.endswith("/GetStatement")
    ):
        return None
    return urllib.parse.urlunsplit(("https", host, parts.path, "", ""))


def request(
    operation: str,
    token: str,
    query: str,
    *,
    start: dt.date | None = None,
    end: dt.date | None = None,
    url: str | None = None,
) -> bytes:
    params = dict(t=token, q=query, v="3")
    if (start is None) != (end is None):
        raise ReportingError("Both start and end dates are required")
    if start is not None and end is not None:
        params.update(fd=start.strftime("%Y%m%d"), td=end.strftime("%Y%m%d"))
    endpoint = statement_url(url) if operation == "GetStatement" and url else None
    target_url = (endpoint or BASE + operation) + "?" + urllib.parse.urlencode(params)

    # Do not follow a redirect carrying the token to another origin.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    try:
        req = urllib.request.Request(target_url, headers={"User-Agent": "ibkr-flex-accounting/0.1"})  # noqa: S310
        with urllib.request.build_opener(NoRedirect).open(req, timeout=45) as response:
            data = response.read(32 * 1024 * 1024 + 1)
    except Exception:
        raise ReportingError("IBKR Flex transport unavailable", retryable=True) from None
    finally:
        # IBKR limits each token to one request/second. Include failed calls so
        # the next independent lane never bursts immediately.
        time.sleep(1.1)
    if len(data) > 32 * 1024 * 1024:
        raise ReportingError("Flex response exceeds size limit")
    return data


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _token_record(state: dict, token: str) -> dict | None:
    """This journal's record that IBKR refused the token itself, or locked it out."""
    record = state.get("rejected") or {}
    known = record.get("code") in TOKEN_ERROR_CODES | {LOCKOUT_CODE}
    return record if known and record.get("token_sha256") == _token_digest(token) else None


def token_records(state_dir: str | Path, token: str) -> list[dict]:
    """Token refusals and lockouts in any lane's journal: all lanes share one token."""
    records = []
    for path in sorted(Path(state_dir).glob("*.json")):
        try:
            record = _token_record(read_journal(path), token)
        except (OSError, ValueError):
            continue  # a damaged journal is handled by its own lane
        if record:
            records.append(record)
    return records


def _stop_if_refused(records: list[dict], now: dt.datetime) -> None:
    """Raise the active refusal without touching the network or extending its cooldown."""
    active = [r for r in records if now < dt.datetime.fromisoformat(r["retry_after"])]
    if active:
        record = min(active, key=lambda r: r["code"] not in TOKEN_ERROR_CODES)  # the cause before its symptom
        raise ReportingError(record["message"], retryable=bool(record.get("retryable")), code=record["code"])


def report_file(pending: dict) -> str | None:
    """Archive file name of a retrieved report, resolved against the archive at read time."""
    stored = pending.get("report_file") or pending.get("report_path")
    return Path(stored).name if stored else None


def acquisition(
    config: dict,
    state_path: str | Path,
    archive: str | Path,
    when: dt.date | str,
    window: tuple[dt.date | str, dt.date | str],
    *,
    token: str,
    now: dt.datetime | None = None,
    transport=request,
    parser,
    shared_records: list[dict] | None = None,
) -> tuple[dict | None, dict]:
    """Resume a persisted report reference for one exact window; the journal is the only state.

    pending -> report_file -> parsed (acknowledged by the caller after publication) | rejected.
    `shared_records` are the other lanes' `token_records`; a refused token stops network use
    everywhere, while a report that is already archived is still read.
    """
    now = now or dt.datetime.now(dt.UTC)
    state_path, archive = Path(state_path), Path(archive)
    state = read_journal(state_path)
    if not token or not all(config.get(k) for k in ("account", "query_id", "query_name")):
        raise ReportingError("IBKR Flex credentials/query are not configured")
    start, end = map(date, window)
    if start > end or (end - start).days > 364 or end > date(when):
        raise ReportingError("Invalid requested Flex window")
    scope = dict(account=config["account"], query_id=str(config["query_id"]), query_name=config["query_name"])
    pending = state.get("pending")
    effective_window = (
        [pending["start"], pending["end"]] if pending and pending.get("scope") == scope else [str(start), str(end)]
    )
    try:
        records = [*(shared_records or []), *filter(None, [_token_record(state, token)])]
        return _acquire(config, state_path, archive, start, end, token, now, transport, parser, state, scope, records)
    except ReportingError as error:
        error.window = effective_window
        raise
    except OSError:
        error = ReportingError("Flex request state or archive temporarily unavailable", retryable=True)
        error.window = effective_window
        raise error from None


def _acquire(config, state_path, archive, start, end, token, now, transport, parser, state, scope, records):
    token_digest = _token_digest(token)
    pending = state.get("pending")
    rejected = state.get("rejected")
    rejected_token = rejected.get("token_sha256") if rejected else None
    same_token = rejected_token is None or rejected_token == token_digest
    if (
        not pending
        and rejected
        and rejected.get("window") == [str(start), str(end)]
        and same_token
        and now < dt.datetime.fromisoformat(rejected["retry_after"])
    ):
        code = rejected.get("code")
        message = rejected.get("message", "")
        if code in TOKEN_ERROR_CODES | {LOCKOUT_CODE}:
            raise ReportingError(message, retryable=bool(rejected.get("retryable")), code=code)
        raise ReportingError(
            "Rejected Flex window awaits a fresh scheduled request: " + message,
            retryable=rejected.get("retryable", True),
            code=code,
        )
    window_key = str(start) + "/" + str(end)
    last_window_at = state.get("acquired_windows", {}).get(window_key)
    if not pending and last_window_at and now - dt.datetime.fromisoformat(last_window_at) < dt.timedelta(hours=24):
        return None, state
    if pending and pending.get("scope") != scope:
        pending = None
    downloaded = pending and report_file(pending) and (archive / report_file(pending)).exists()
    if not downloaded:
        _stop_if_refused(records, now)
    if pending and now < dt.datetime.fromisoformat(pending["next_attempt"]):
        raise ReportingError("IBKR Flex report pending; scheduled retry will resume", retryable=True)

    def reject(message, *, retryable=False, code=None, keep_pending=False):
        rejected_window = [pending["start"], pending["end"]] if pending else [str(start), str(end)]
        if code == LOCKOUT_CODE:
            recent = [
                r
                for r in records
                if r["code"] in TOKEN_ERROR_CODES
                and now - dt.datetime.fromisoformat(r["attempted_at"]) < 2 * TOKEN_COOLDOWN
            ]
            if recent:  # the lockout follows our own probe of a refused token: keep that cause
                code, message, keep_pending = recent[-1]["code"], recent[-1]["message"], False
            retryable = not recent
        cooldown = (
            TOKEN_COOLDOWN
            if code in TOKEN_ERROR_CODES
            else LOCKOUT_COOLDOWN
            if code == LOCKOUT_CODE
            else REJECTION_COOLDOWN
        )
        state["rejected"] = dict(
            window=rejected_window,
            source=report_file(pending or {}) or "",
            message=message,
            retryable=retryable,
            code=code,
            token_sha256=token_digest,
            attempted_at=now.isoformat(),
            retry_after=(now + cooldown).isoformat(),
        )
        if not keep_pending:
            state.pop("pending", None)
        atomic_write(state_path, json.dumps(state))
        raise ReportingError(message, retryable=retryable, code=code)

    if not pending:
        atomic_write(state_path, json.dumps(state))  # no request whose outcome could not be remembered
        try:
            root = xml(transport("SendRequest", token, scope["query_id"], start=start, end=end), secrets=(token,))
            reference = root.findtext("ReferenceCode")
            if root.findtext("Status") != "Success" or not reference:
                raise ReportingError("Flex request acknowledgement invalid", retryable=True)
        except ReportingError as error:
            reject(str(error), retryable=error.retryable, code=error.code)
        pending = dict(scope=scope, start=str(start), end=str(end), reference=reference, attempts=0)
        # IBKR documents the tag as both <Url> and <url>.
        where = statement_url(next((child.text for child in root if child.tag.lower() == "url"), None))
        if where:
            pending["url"] = where
        state["pending"] = pending
        state.pop("rejected", None)
        pending["next_attempt"] = (now + dt.timedelta(seconds=60)).isoformat()
        atomic_write(state_path, json.dumps(state))
        raise ReportingError("IBKR Flex report requested; scheduled retry will retrieve it", retryable=True)
    pending["attempts"] += 1
    if pending["attempts"] > MAX_RETRIEVAL_ATTEMPTS:
        reject("Flex reference abandoned after repeated retrieval failures; a fresh request follows the cooldown")
    pending["next_attempt"] = (now + dt.timedelta(seconds=min(1800, 60 * 2 ** min(5, pending["attempts"])))).isoformat()
    name = report_file(pending)
    pending.pop("report_path", None)  # journals written before file names were stored
    if name and not (archive / name).exists():
        name = None  # retrieved on another host and not synced here: retrieve it again rather than stall
    if name:
        pending["report_file"] = name
    else:
        pending.pop("report_file", None)
    atomic_write(state_path, json.dumps(state))

    def retrieve(reference, day):
        # Poll where IBKR said the statement is served; older journals use the fixed base.
        where = statement_url(pending.get("url"))
        data = transport("GetStatement", token, reference, **({"url": where} if where else {}))
        try:
            xml(data, secrets=(token,))
        except ReportingError as error:
            if error.code == 1017:
                state.pop("pending")
                atomic_write(state_path, json.dumps(state))
                raise ReportingError(
                    "Flex reference expired; scheduled retry will request a replacement", retryable=True
                ) from None
            if error.code in TOKEN_ERROR_CODES:
                reject(str(error), retryable=False, code=error.code)
            if error.code == LOCKOUT_CODE:
                reject(str(error), code=error.code, keep_pending=True)  # the reference outlives the lockout
            if error.retryable or pending["attempts"] < MAX_RETRIEVAL_ATTEMPTS:
                atomic_write(state_path, json.dumps(state))
                raise ReportingError("Flex retrieval returned no report yet: " + str(error), retryable=True) from None
            reject("Flex retrieval failed: " + str(error))
        checksum = hashlib.sha256(data).hexdigest()
        path = archive / f"{day}-ibkr-flex-{checksum[:16]}.xml"
        if path.exists() and path.read_bytes() != data:
            raise ReportingError("Immutable Flex archive collision")
        if not path.exists():
            atomic_write(path, data)
        return path

    if not name:
        name = pending["report_file"] = retrieve(pending["reference"], pending["end"]).name
        atomic_write(state_path, json.dumps(state))
    path = archive / name
    try:
        parsed = parser(
            path.read_bytes(),
            account=scope["account"],
            query_name=scope["query_name"],
            start=date(pending["start"]),
            end=date(pending["end"]),
            source=str(path),
            timezone=config.get("timezone", "America/New_York"),
        )
    except ReportingError as error:
        if not error.retryable:
            reject(str(error))
        raise
    # Do not clear the pending reference here: caller acknowledges only after publication.
    return parsed, state


def acknowledge(state_path: str | Path, state: dict, *, now: dt.datetime | None = None) -> None:
    """Record the accepted window with the coordinator's clock so cooldowns compare like with like."""
    now = now or dt.datetime.now(dt.UTC)
    pending = state.pop("pending")
    state.pop("rejected", None)
    state["last_window"] = [pending["start"], pending["end"]]
    state["last_acquired_at"] = now.isoformat()
    state.setdefault("acquired_windows", {})[pending["start"] + "/" + pending["end"]] = state["last_acquired_at"]
    # Daily windows are archived in XML; the request journal needs recent cooldowns only.
    state["acquired_windows"] = dict(sorted(state["acquired_windows"].items(), key=lambda item: item[1])[-32:])
    atomic_write(state_path, json.dumps(state))
