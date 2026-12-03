"""Broker-owned IBKR closes and derived market valuations.

No manual holdings, CSV statements, lot matching, market data or live trading API
are consulted when accepting a Flex report. Values remain Decimal strings in the
persisted report. Market valuation is a pure projection of an accepted close.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

from . import controls as ibkr_controls
from . import performance as ibkr_performance
from .reporting import ReportingError, date, matches_window_start, number, xml

SCHEMA = 1
TOL = D("0.05")
CORE = ("OpenPositions", "CashReport", "EquitySummaryInBase", "ConversionRates")
NAV_FIELDS = ("cash", "stock", "bonds", "interestAccruals", "dividendAccruals")
FUNDING_FIELDS = (
    "depositsWithdrawals",
    "internalCashTransfers",
    "assetTransfers",
    "linkingAdjustments",
    "debitCardActivity",
    "billPay",
    "donations",
    "paxosTransfers",
    "excessFundSweep",
)
ACTIVITY = (
    "Trades",
    "CashTransactions",
    "CorporateActions",
    "Transfers",
    "ChangeInDividendAccruals",
    "StmtFunds",
    "FxTransactions",
)


def _close(a: D, b: D, label: str, tolerance: D = TOL) -> None:
    if abs(a - b) > tolerance:
        raise ReportingError(f"Flex {label} does not reconcile")


def _optional(row: dict, key: str) -> D | None:
    return None if row.get(key) in (None, "") else number(row, key)


def _plain(value: object) -> dict:
    return json.loads(json.dumps(value, default=lambda v: str(v) if isinstance(v, (D, dt.date)) else v))


def parse(
    payload: bytes,
    *,
    account: str,
    query_name: str,
    start: dt.date | str | None = None,
    end: dt.date | str | None = None,
    source: str,
    timezone: str = "America/New_York",
    base_currency: str | None = None,
) -> dict:
    """Validate a complete closing snapshot independently of event interpretation.

    A requested window must match the statement's own; an archived file carries no
    external claim, so a caller may omit the window and accept the statement's.

    When ``base_currency`` is ``None``, the account's base currency is inferred from
    ``EquitySummaryInBase`` and enforced consistently across every section. Pass an
    explicit currency code (e.g. ``"EUR"`` or ``"USD"``) to reject other base currencies.
    """
    root = xml(payload)
    if root.tag != "FlexQueryResponse" or root.get("type") != "AF" or root.get("queryName") != query_name:
        raise ReportingError("Unexpected Flex query identity")
    statements = root.findall("./FlexStatements/FlexStatement")
    if len(statements) != 1:
        raise ReportingError("Flex account statement must be unique")
    statement = statements[0]
    start = date(statement.get("fromDate") if start is None else start)
    end = date(statement.get("toDate") if end is None else end)
    if (
        statement.get("accountId") != account
        or date(statement.get("fromDate")) != start
        or date(statement.get("toDate")) != end
        or start > end
    ):
        raise ReportingError("Flex account or reporting window mismatch")
    for element in statement.iter():
        if element.get("accountId", account) != account or element.get("model"):
            raise ReportingError("Mixed Flex account/model")
    try:
        generated = (
            dt.datetime.strptime(statement.attrib["whenGenerated"], "%Y%m%d;%H%M%S")
            .replace(tzinfo=ZoneInfo(timezone))
            .astimezone(dt.UTC)
            .isoformat()
        )
    except (ValueError, KeyError):
        raise ReportingError("Invalid Flex generation timestamp") from None
    for section in CORE:
        if statement.find(section) is None:
            raise ReportingError(f"Missing Flex section: {section}")

    def rows(section: str) -> list[dict]:
        return [dict(e.attrib) for e in statement.findall(f"./{section}/*")]

    navs: dict[str, dict] = {}
    base_ccy = base_currency
    for r in rows("EquitySummaryInBase"):
        at = str(date(r.get("reportDate")))
        row_ccy = r.get("currency")
        if base_ccy is None:
            if not row_ccy:
                raise ReportingError("Missing base currency in NAV row")
            base_ccy = row_ccy
        if at in navs or row_ccy != base_ccy or date(at) > end:
            raise ReportingError(f"Duplicate, future or non-{base_ccy} NAV row")
        components = {key: number(r, key) for key in NAV_FIELDS}
        _close(sum(components.values()), number(r, "total"), "NAV components")
        navs[at] = dict(components, total=number(r, "total"))
    if str(end) not in navs or not base_ccy:
        raise ReportingError("Closing NAV is absent")
    nav = navs[str(end)]
    fx: dict[str, D] = {base_ccy: D(1)}
    fx_basis: dict[str, str] = {base_ccy: "base"}

    def adopt(ccy, rate, basis):
        if not ccy or rate <= 0 or (ccy in fx and fx[ccy] != rate):
            raise ReportingError("Invalid or conflicting Flex FX")
        fx[ccy] = rate
        fx_basis.setdefault(ccy, basis)

    closing = [
        r for r in rows("ConversionRates") if date(r.get("reportDate")) == end and r.get("toCurrency") == base_ccy
    ]
    derived = bool(closing) and all(number(r, "rate") == -1 for r in closing)
    if derived:
        # IBKR writes -1 throughout when its closing rate table is not ready, while the
        # same generation still values every position at the closing rate it used for
        # the base-currency NAV. Adopt those rates; the cash, securities and accrual
        # controls below must then prove them against the reported NAV.
        for r in rows("OpenPositions"):
            if (
                r.get("levelOfDetail") == "SUMMARY"
                and date(r.get("reportDate")) == end
                and _optional(r, "fxRateToBase") is not None
            ):
                adopt(r.get("currency"), number(r, "fxRateToBase"), "position")
        dust = D("0.01")
        for ccy in {r.get("currency") for r in rows("CashReport")} - set(fx) - {"BASE_SUMMARY", None}:
            amounts = [
                number(r, k)
                for r in rows("CashReport")
                if r.get("currency") == ccy
                for k in ("endingCash", "endingSettledCash")
            ]
            amounts += [number(r, "endingAccrualBalance") for r in rows("InterestAccruals") if r.get("currency") == ccy]
            observed = [
                r
                for r in rows("StmtFunds")
                if r.get("currency") == ccy
                and _optional(r, "fxRateToBase") is not None
                and date(r.get("date") or r.get("reportDate")) == end
            ]
            if observed and all(abs(a) < dust for a in amounts):
                adopt(ccy, number(observed[-1], "fxRateToBase"), "residual")
    else:
        for r in closing:
            adopt(r.get("fromCurrency"), number(r, "rate"), "closing")

    def rate(ccy):
        if ccy not in fx:
            raise ReportingError("Missing closing Flex FX for " + str(ccy))
        return fx[ccy]

    cash, native_controls = [], {}
    for r in rows("CashReport"):
        if r.get("currency") == "BASE_SUMMARY":
            continue
        ccy = r.get("currency")
        if (
            not ccy
            or ccy in native_controls
            or not matches_window_start(r.get("fromDate"), start)
            or date(r.get("fromDate")) > end
            or date(r.get("toDate")) != end
        ):
            raise ReportingError("Invalid native Cash Report identity/window")
        native_controls[ccy] = r
        cash.append(
            dict(
                ccy=ccy,
                balance=number(r, "endingCash"),
                settled=number(r, "endingSettledCash"),
                fx=rate(ccy),
                collateral=_optional(r, "slbEndingCashCollateral"),
            )
        )
    if not cash:
        raise ReportingError("Native cash controls absent")
    _close(sum(r["balance"] * r["fx"] for r in cash), nav["cash"], "cash/NAV")

    issues: list[dict] = []

    def optional_detail(row, key):
        try:
            return _optional(row, key)
        except ReportingError:
            issues.append(dict(code="detail_unavailable", detail=key, message="Invalid optional Flex detail: " + key))
            return None

    securities = {r.get("conid"): r for r in rows("SecuritiesInfo")}
    positions, ids, totals = [], set(), {"STK": D(0), "BOND": D(0)}
    for r in rows("OpenPositions"):
        if r.get("levelOfDetail") == "LOT":
            continue  # Alternate detail, never additional holdings.
        if r.get("levelOfDetail") != "SUMMARY" or date(r.get("reportDate")) != end or not r.get("conid"):
            raise ReportingError("Invalid position detail/date/contract ID")
        key = (r["conid"], r.get("currency"))
        if key in ids:
            raise ReportingError("Duplicate Flex position")
        ids.add(key)
        asset, ccy = r.get("assetCategory"), r.get("currency")
        if asset not in (*totals, "FUT"):
            raise ReportingError("Unsupported NAV asset category: " + str(asset))
        qty, pos_value = number(r, "position"), number(r, "positionValue")
        multiplier = _optional(r, "multiplier")
        if asset == "FUT" and multiplier is None:
            raise ReportingError("Future requires an explicit contract multiplier")
        multiplier = D(1) if multiplier is None else multiplier
        if multiplier <= 0:
            raise ReportingError("Invalid position multiplier")
        scale = multiplier * (D("0.01") if asset == "BOND" else D(1))
        quote = _optional(r, "markPrice")
        if quote is not None:
            _close(qty * quote * scale, pos_value, "position price/quantity/value")
        elif qty:
            quote = pos_value / qty / scale  # Reported value-implied mark, not acquisition price.
        rowfx = _optional(r, "fxRateToBase")
        if rowfx is not None:
            _close(pos_value * rowfx, pos_value * rate(ccy), "position FX/value")
        cost, unrealized = optional_detail(r, "costBasisMoney"), optional_detail(r, "fifoPnlUnrealized")
        if asset != "FUT" and cost is not None and unrealized is not None:
            if abs(pos_value - cost - unrealized) > TOL:
                cost, unrealized = None, None
                issues.append(
                    dict(
                        code="detail_unavailable",
                        detail="position_cost",
                        message="Flex position cost and unrealized detail differ",
                    )
                )
        metadata = securities.get(r["conid"], {})
        positions.append(
            dict(
                key=f"{r['conid']}:{ccy}",
                conid=r["conid"],
                isin=r.get("isin", ""),
                symbol=r.get("symbol", ""),
                name=r.get("description") or metadata.get("description") or r.get("symbol"),
                asset=asset,
                ccy=ccy,
                qty=qty,
                scale=scale,
                price=quote,
                value=pos_value,
                fx=rate(ccy),
                cost=cost,
                cost_price=optional_detail(r, "costBasisPrice"),
                unrealized=unrealized,
                accrued=optional_detail(r, "accruedInt"),
                listing=r.get("listingExchange") or metadata.get("listingExchange", ""),
                metadata=metadata,
            )
        )
        if asset == "FUT":
            # Raw positionValue remains auditable. Settled notional is not NAV.
            positions[-1].update(nav_value=D(0), notional_value=pos_value)
        else:
            totals[asset] += pos_value * rate(ccy)
    _close(totals["STK"], nav["stock"], "stock positions/NAV")
    _close(totals["BOND"], nav["bonds"], "bond positions/NAV")

    # Closing total is valid even when a detail section/split is unavailable.
    details: dict[str, dict[str, D]] = {}
    for section, field, target in (
        ("InterestAccruals", "endingAccrualBalance", "interestAccruals"),
        ("OpenDividendAccruals", "netAmount", "dividendAccruals"),
    ):
        amounts: dict[str, D] = {}
        try:
            if statement.find(section) is None:
                raise ReportingError("Missing " + section)
            for r in rows(section):
                if r.get("currency") == "BASE_SUMMARY":
                    continue
                ccy = r.get("currency")
                amounts[ccy] = amounts.get(ccy, D(0)) + number(r, field)
                if section == "InterestAccruals":
                    if (
                        not matches_window_start(r.get("fromDate"), start)
                        or date(r.get("fromDate")) > end
                        or date(r.get("toDate")) != end
                    ):
                        raise ReportingError("Interest detail window mismatch")
                    _close(
                        number(r, "startingAccrualBalance")
                        + number(r, "interestAccrued")
                        + number(r, "accrualReversal"),
                        number(r, field),
                        "interest roll-forward",
                    )
            _close(sum(v * rate(c) for c, v in amounts.items()), nav[target], section)
            details[target] = amounts
        except ReportingError as exc:
            issues.append(dict(code="detail_unavailable", detail=target, message=str(exc)))

    bond_accruals: dict[str, D] | None = {}
    if all(r["accrued"] is not None for r in positions if r["asset"] == "BOND"):
        for r in positions:
            if r["asset"] == "BOND":
                bond_accruals[r["ccy"]] = bond_accruals.get(r["ccy"], D(0)) + r["accrued"]
    else:
        bond_accruals = None
    broker_accruals = None
    closing_row = next(r for r in rows("EquitySummaryInBase") if date(r.get("reportDate")) == end)
    gross_cash_long = optional_detail(closing_row, "cashLong")
    gross_cash_short = optional_detail(closing_row, "cashShort")
    gross_int_long = optional_detail(closing_row, "interestAccrualsLong")
    gross_int_short = optional_detail(closing_row, "interestAccrualsShort")
    equity_summary_base = None
    if all(v is not None for v in (gross_cash_long, gross_cash_short, gross_int_long, gross_int_short)):
        if gross_cash_long < 0 or gross_cash_short > 0 or gross_int_long < 0 or gross_int_short > 0:
            raise ReportingError("Invalid sign in EquitySummaryInBase gross balances")
        _close(gross_cash_long + gross_cash_short, nav["cash"], "gross cash")
        _close(gross_int_long + gross_int_short, nav["interestAccruals"], "gross interest accruals")
        equity_summary_base = dict(
            cash_long=gross_cash_long,
            cash_short=gross_cash_short,
            interest_accruals_long=gross_int_long,
            interest_accruals_short=gross_int_short,
            dividend_accruals=nav["dividendAccruals"],
        )
    reported_bond = optional_detail(closing_row, "bondInterestAccrualsComponent")
    reported_broker = optional_detail(closing_row, "brokerInterestAccrualsComponent")
    split_reported = (
        reported_bond is not None
        and reported_broker is not None
        and abs(reported_bond + reported_broker - nav["interestAccruals"]) <= TOL
    )
    if split_reported:
        if bond_accruals is not None:
            if abs(sum(v * rate(c) for c, v in bond_accruals.items()) - reported_bond) > TOL:
                issues.append(
                    dict(
                        code="detail_unavailable",
                        detail="interest_split",
                        message="Position accrued interest differs from the reported NAV split",
                    )
                )
                bond_accruals = None
        elif {r["ccy"] for r in positions if r["asset"] == "BOND"} == {base_ccy}:
            bond_accruals = {base_ccy: reported_bond}
    if "interestAccruals" in details and bond_accruals is not None:
        combined = details["interestAccruals"]
        broker_accruals = {
            c: combined.get(c, D(0)) - bond_accruals.get(c, D(0)) for c in combined.keys() | bond_accruals.keys()
        }

    # Reuse arithmetic controls. Activity descriptions need not be interpreted to
    # verify native running cash, the reported NAV bridge or FX detail identities.
    required: tuple[str, ...] = ("native_cash_ledger", "broker_fx_balances")
    if derived:
        if not statement.findall("./FxPositions/*"):
            required = ("native_cash_ledger",)
        issues.append(
            dict(
                code="fx_rates_derived",
                detail="closing_fx",
                retryable=False,
                message="IBKR's closing FX table was blank; used the rates on its own position valuations ("
                + ", ".join(f"{c} {fx[c]}" for c in sorted(fx) if fx_basis[c] == "position" and c != base_ccy)
                + f"), which reconcile to its {base_ccy} NAV",
            )
        )
    controls = ibkr_controls.validate(
        statement, native_controls, closing_row, start, end, checks=required, base_currency=base_ccy
    )
    for name in ("broker_nav_bridge", "broker_fx_realized"):
        try:
            controls.extend(
                ibkr_controls.validate(
                    statement, native_controls, closing_row, start, end, checks=(name,), base_currency=base_ccy
                )
            )
        except ReportingError as exc:
            issues.append(dict(code="detail_unavailable", detail=name, message=str(exc)))
    period = None
    change = statement.find("ChangeInNAV")
    if change is not None and "broker_nav_bridge" in controls:
        try:
            r = change.attrib
            flows = {k: number(r, k) for k in FUNDING_FIELDS}
            funding = sum(flows.values())
            period = dict(
                start=str(start),
                end=str(end),
                opening=number(r, "startingValue"),
                closing=number(r, "endingValue"),
                funding=funding,
                funding_components=flows,
                pnl=number(r, "endingValue") - number(r, "startingValue") - funding,
                twr=number(r, "twr") / 100,
                components={k: v for k, v in r.items() if k not in ("accountId", "acctAlias", "model")},
            )
        except ReportingError as exc:
            issues.append(dict(code="detail_unavailable", detail="period_performance", message=str(exc)))
    performance = ibkr_performance.parse(statement, period, issues)
    return _plain(
        dict(
            schema_version=SCHEMA,
            account=account,
            start=str(start),
            end=str(end),
            generated_at=generated,
            source=source,
            sha256=hashlib.sha256(payload).hexdigest(),
            base_currency=base_ccy,
            fx=fx,
            fx_basis=fx_basis,
            nav=nav,
            nav_history=navs,
            positions=positions,
            cash=cash,
            accruals=details,
            bond_accruals=bond_accruals,
            broker_accruals=broker_accruals,
            equity_summary_base=equity_summary_base,
            period=period,
            performance=performance,
            controls=controls,
            issues=issues,
            sections=[s.tag for s in statement],
            activity={name: rows(name) for name in ACTIVITY},
            dividend_inventory=rows("OpenDividendAccruals"),
        )
    )


def empty_store() -> dict:
    return dict(schema_version=SCHEMA, reports=[])


def _supersede(store: dict, sha: str) -> None:
    """Content the store weighed and set aside for a newer generation of the same window."""
    shas = store.setdefault("superseded", [])
    if sha not in shas:
        shas.append(sha)
        shas.sort()


def merge(store: dict, report: dict, *, in_place: bool = False) -> dict:
    """Replace one complete report window, preserving unrelated historical windows."""
    if store.get("schema_version") != SCHEMA or report.get("schema_version") != SCHEMA:
        raise ReportingError("Unknown IBKR account-store schema")
    out = store if in_place else deepcopy(store)

    def window(r):
        return (r["account"], r["start"], r["end"])

    for i, old in enumerate(out["reports"]):
        if old["account"] != report["account"]:
            raise ReportingError("Account store cannot mix accounts")
        if old.get("base_currency", "EUR") != report.get("base_currency", "EUR"):
            raise ReportingError("Account store cannot mix base currencies")
        if old["end"] == report["end"] and old["generated_at"] == report["generated_at"]:
            for component in (*NAV_FIELDS, "total"):
                _close(D(old["nav"][component]), D(report["nav"][component]), "same-generation closing NAV")

            def quantities(r):
                return {p["key"]: (D(p["qty"]), D(p["value"])) for p in r["positions"]}

            if quantities(old) != quantities(report):
                raise ReportingError("Conflicting same-generation closing positions")
        if window(old) != window(report):
            continue
        if old["sha256"] == report["sha256"]:
            return out
        if old["generated_at"] > report["generated_at"]:
            _supersede(out, report["sha256"])
            return out
        if old["generated_at"] == report["generated_at"]:
            raise ReportingError("Conflicting Flex content at the same generation")
        out["reports"][i] = deepcopy(report)
        _supersede(out, old["sha256"])
        break
    else:
        out["reports"].append(deepcopy(report))
    out["reports"].sort(key=lambda r: (r["end"], r["start"]))
    return out


def latest(store: dict, when: dt.date | str) -> dict | None:
    eligible = [r for r in store.get("reports", []) if date(r["end"]) <= date(when)]
    return max(eligible, key=lambda r: (r["end"], r["generated_at"], r["start"]), default=None)


def load(path: str | Path) -> dict:
    p = Path(path)
    result = json.loads(p.read_text()) if p.exists() else empty_store()
    if result.get("schema_version") != SCHEMA or not isinstance(result.get("reports"), list):
        raise ReportingError("Invalid IBKR account store")
    return result


def value(report: dict, when: dt.date | str, *, quote=None, fx=None, prior: dt.date | str | None = None) -> dict:
    """Market estimate on confirmed quantities; callbacks return value/date/basis.

    quote(position, date) -> {price, date, basis, compatible?};
    fx(currency, date) -> {rate, date, basis}. No callback changes accounting facts.
    Matched endpoint price and FX sources are required for market-movement P&L.
    """
    when = date(when)
    if date(report["end"]) > when:
        raise ReportingError("Cannot value from a future Flex snapshot")
    base_ccy = report.get("base_currency", "EUR")
    provisional = date(report["end"]) < when
    prior_date = date(prior) if prior is not None else None
    rows, cash, gaps, market_issues = [], [], [], []

    def market_fx(ccy, on, fallback):
        if ccy == base_ccy:
            return dict(rate=D(1), date=str(on), basis=base_ccy)
        try:
            observation = fx(ccy, on) if fx else None
            if observation:
                observation = dict(observation)
                observation["rate"] = number(observation, "rate")
                effective = date(observation.get("valid_for", observation["date"]))
                if (
                    observation["rate"] <= 0
                    or not date(report["end"]) <= effective <= on
                    or date(observation["date"]) > effective
                    or not observation.get("basis")
                ):
                    raise ReportingError("Invalid market FX observation")
                if on > date(report["end"]) and effective <= date(report["end"]):
                    return dict(rate=D(fallback), date=report["end"], basis="Flex")
                return observation
        except (ValueError, KeyError, OSError):
            market_issues.append(dict(code="invalid_market_fx", identity=ccy, date=str(on)))
        return dict(rate=D(fallback), date=report["end"], basis="Flex")

    def market_quote(p, on):
        try:
            observation = quote(p, on) if quote else None
            if observation:
                observation = dict(observation)
                observation["price"] = number(observation, "price")
                effective = date(observation.get("valid_for", observation["date"]))
                if (
                    not date(report["end"]) <= effective <= on
                    or date(observation["date"]) > effective
                    or not observation.get("basis")
                    or observation["price"] < 0
                    or not observation.get("compatible", True)
                ):
                    raise ReportingError("Invalid or incompatible market price observation")
                if on > date(report["end"]) and effective <= date(report["end"]):
                    return dict(
                        price=None if p["price"] is None else D(p["price"]),
                        date=report["end"],
                        price_ccy=p["ccy"],
                        basis="Flex",
                    )
                return observation
        except (ValueError, KeyError, OSError):
            market_issues.append(dict(code="invalid_market_price", identity=p["key"], date=str(on)))
        return dict(
            price=None if p["price"] is None else D(p["price"]),
            date=report["end"],
            price_ccy=p["ccy"],
            basis="Flex",
        )

    def paired(a, b, field, a_on=None, b_on=None):
        a_on = when if a_on is None else a_on
        b_on = prior_date if b_on is None else b_on
        return (
            a is not None
            and b is not None
            and a[field] is not None
            and b[field] is not None
            and a["basis"] == b["basis"]
            and a["basis"] != "Flex"
            and date(a.get("valid_for", a["date"])) == a_on
            and date(b.get("valid_for", b["date"])) == b_on
        )

    origin = date(report["end"])
    retained = []

    for p in report["positions"]:
        if p["asset"] == "FUT":
            rows.append(
                dict(
                    p,
                    market_value=D(0),
                    market_price=p["price"],
                    market_fx=p["fx"],
                    price_date=report["end"],
                    fx_date=report["end"],
                    price_ccy=p["ccy"],
                    native_fx_date=None,
                    price_basis="Flex settlement",
                    market_movement=None,
                )
            )
            if provisional:
                gaps.append(p["key"])
                market_issues.append(
                    dict(code="unsupported_market_projection", identity=p["key"], retryable=False, date=str(when))
                )
            continue
        factor, q = D(p["scale"]), D(p["qty"])
        if provisional:
            mark, exchange = market_quote(p, when), market_fx(p["ccy"], when, p["fx"])
            local = q * mark["price"] * factor if mark["price"] is not None else D(p["value"])
        else:
            mark = dict(
                price=None if p["price"] is None else D(p["price"]),
                date=report["end"],
                price_ccy=p["ccy"],
                basis="Flex",
            )
            exchange = dict(rate=D(p["fx"]), date=report["end"], basis="Flex")
            local = D(p["value"])
        movement = None
        if prior_date is not None and prior_date >= date(report["end"]):
            current_q, previous_q = market_quote(p, when), market_quote(p, prior_date)
            current_fx, previous_fx = market_fx(p["ccy"], when, p["fx"]), market_fx(p["ccy"], prior_date, p["fx"])
            if paired(current_q, previous_q, "price") and paired(current_fx, previous_fx, "rate"):
                movement = (
                    q * factor * (current_q["price"] * current_fx["rate"] - previous_q["price"] * previous_fx["rate"])
                )
        if provisional and (
            date(mark.get("valid_for", mark["date"])) < when or date(exchange.get("valid_for", exchange["date"])) < when
        ):
            gaps.append(p["key"])
        value_base, basis, venue_price = local * exchange["rate"], None, None
        if provisional and q and factor:
            base_q, base_fx = market_quote(p, origin), market_fx(p["ccy"], origin, p["fx"])
            mark_eff = date(mark.get("valid_for", mark["date"]))
            fx_eff = date(exchange.get("valid_for", exchange["date"]))
            mark_target = mark_eff if origin < mark_eff <= when else when
            fx_target = fx_eff if origin < fx_eff <= when else when
            if paired(mark, base_q, "price", mark_target, origin) and paired(
                exchange, base_fx, "rate", fx_target, origin
            ):
                carried = D(p["value"]) * D(p["fx"]) + q * factor * (
                    mark["price"] * exchange["rate"] - base_q["price"] * base_fx["rate"]
                )
                basis, value_base, venue_price = carried - value_base, carried, mark["price"]
                retained.append(basis)
                mark = dict(
                    mark,
                    price=carried / (q * factor * exchange["rate"]),
                    basis=mark["basis"] + " (Flex mark carried)",
                )
        rows.append(
            dict(
                p,
                market_value=value_base,
                market_price=mark["price"],
                market_fx=exchange["rate"],
                price_date=mark["date"],
                fx_date=exchange["date"],
                price_ccy=mark.get("price_ccy"),
                native_fx_date=mark.get("native_fx_date"),
                price_basis=mark["basis"],
                market_movement=movement,
                market_basis=basis,
                venue_price=venue_price,
            )
        )
    for r in report["cash"]:
        exchange = market_fx(r["ccy"], when, r["fx"]) if provisional else dict(rate=D(r["fx"]), date=report["end"])
        movement = None
        if provisional and prior_date is not None and prior_date >= date(report["end"]):
            previous_fx = market_fx(r["ccy"], prior_date, r["fx"])
            if paired(exchange, previous_fx, "rate"):
                movement = D(r["balance"]) * (exchange["rate"] - previous_fx["rate"])
        if provisional and date(exchange.get("valid_for", exchange["date"])) < when and D(r["balance"]):
            gaps.append("cash:" + r["ccy"])
        cash.append(
            dict(
                r,
                market_value=D(r["balance"]) * exchange["rate"],
                market_fx=exchange["rate"],
                fx_date=exchange["date"],
                market_movement=movement,
            )
        )
    accrual_values, accrual_dates, accrual_movements, accrual_rates = {}, {}, {}, {}
    rates = report["fx"]
    for name in ("interestAccruals", "dividendAccruals"):
        native = report["accruals"].get(name)
        if native is not None and provisional:
            observations = {ccy: market_fx(ccy, when, rates[ccy]) for ccy in native}
            accrual_values[name] = sum(D(amount) * observations[ccy]["rate"] for ccy, amount in native.items())
            accrual_dates[name] = {ccy: r["date"] for ccy, r in observations.items()}
            accrual_rates[name] = {ccy: r["rate"] for ccy, r in observations.items()}
            movements = []
            for ccy, amount in native.items():
                observation = observations[ccy]
                if D(amount) and date(observation.get("valid_for", observation["date"])) < when:
                    gaps.append(name + ":" + ccy)
                previous_fx = (
                    market_fx(ccy, prior_date, rates[ccy])
                    if prior_date is not None and prior_date >= date(report["end"])
                    else None
                )
                movements.append(
                    D(amount) * (observation["rate"] - previous_fx["rate"])
                    if paired(observation, previous_fx, "rate")
                    else None
                )
            accrual_movements[name] = sum(movements) if all(v is not None for v in movements) else None
        else:
            accrual_values[name] = D(report["nav"][name])
            accrual_dates[name] = {base_ccy: report["end"]}
            accrual_rates[name] = {ccy: D(rates[ccy]) for ccy in native} if native is not None else None
            accrual_movements[name] = None
            if provisional and native is None and D(report["nav"][name]):
                gaps.append(name + ":native_allocation_unknown")
    nav = sum(r["market_value"] for r in rows) + sum(r["market_value"] for r in cash) + sum(accrual_values.values())
    if not provisional:
        _close(nav, D(report["nav"]["total"]), "rendered account NAV")
        nav = D(report["nav"]["total"])
    amounts = [r["market_movement"] for r in rows]
    cash_amounts = [r["market_movement"] for r in cash]
    account_amounts = [*amounts, *cash_amounts, *accrual_movements.values()]
    return _plain(
        dict(
            accounting_date=report["end"],
            valuation_date=str(when),
            base_currency=base_ccy,
            basis="market_estimate" if provisional else "broker_close",
            nav=nav,
            confirmed_nav=report["nav"]["total"],
            positions=rows,
            cash=cash,
            accruals=accrual_values,
            accrual_fx_dates=accrual_dates,
            accrual_fx_rates=accrual_rates,
            price_gaps=gaps,
            market_movement=sum(amounts) if amounts and all(v is not None for v in amounts) else None,
            account_market_movement=(
                sum(account_amounts) if account_amounts and all(v is not None for v in account_amounts) else None
            ),
            known_market_movement=sum(v for v in amounts if v is not None),
            source=report["source"],
            sha256=report["sha256"],
            retained_broker_basis=sum(retained) if provisional else None,
            issues=report["issues"],
            market_issues=list({json.dumps(i, sort_keys=True): i for i in market_issues}.values()),
            broker_accruals=report["broker_accruals"],
            bond_accruals=report["bond_accruals"],
            equity_summary_base=report.get("equity_summary_base"),
        )
    )


def revision(view: dict, periods: tuple[dict, ...] = ()) -> str:
    """Economic revision, excluding raw XML formatting, retrieval time and paths."""

    def select(row, fields):
        return {key: row.get(key) for key in fields}

    payload = select(
        view,
        (
            "accounting_date",
            "valuation_date",
            "basis",
            "nav",
            "confirmed_nav",
            "accruals",
            "market_movement",
            "known_market_movement",
            "account_market_movement",
            "accrual_fx_dates",
            "accrual_fx_rates",
            "broker_accruals",
            "bond_accruals",
        ),
    )
    if view.get("base_currency") not in (None, "EUR"):
        # EUR omits the field to preserve hash stability for existing EUR publications.
        payload["base_currency"] = view["base_currency"]
    if view.get("equity_summary_base") is not None:
        payload["equity_summary_base"] = view["equity_summary_base"]
    payload["price_gaps"] = sorted(view["price_gaps"])
    payload["issues"] = sorted(
        (select(r, ("code", "detail")) for r in view["issues"]),
        key=lambda r: (r["code"], r.get("detail", "")),
    )
    payload["positions"] = sorted(
        (
            select(
                r,
                (
                    "key",
                    "qty",
                    "cost",
                    "unrealized",
                    "accrued",
                    "market_value",
                    "market_price",
                    "market_fx",
                    "price_date",
                    "fx_date",
                    "price_ccy",
                    "native_fx_date",
                    "market_movement",
                ),
            )
            for r in view["positions"]
        ),
        key=lambda r: r["key"],
    )
    payload["cash"] = sorted(
        (
            select(r, ("ccy", "balance", "settled", "collateral", "market_value", "market_fx", "fx_date"))
            for r in view["cash"]
        ),
        key=lambda r: r["ccy"],
    )
    payload["periods"] = sorted(
        (
            select(
                r,
                (
                    "start",
                    "end",
                    "opening",
                    "closing",
                    "funding",
                    "pnl",
                    "twr",
                    "funding_components",
                    "components",
                    "performance",
                ),
            )
            for r in periods
            if r
        ),
        key=lambda r: (r["start"], r["end"]),
    )

    def canonical(val):
        if isinstance(val, dict):
            return {key: canonical(v) for key, v in val.items()}
        if isinstance(val, list):
            return sorted((canonical(v) for v in val), key=lambda v: json.dumps(v, sort_keys=True))
        if isinstance(val, str):
            try:
                num = D(val)
                if num.is_finite():
                    return "0" if not num else format(num.normalize(), "f")
            except ArithmeticError:
                pass
        return val

    return hashlib.sha256(json.dumps(canonical(payload), sort_keys=True).encode()).hexdigest()
