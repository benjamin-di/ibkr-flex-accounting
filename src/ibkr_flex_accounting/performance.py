"""Broker-reported performance detail, separate from authoritative account returns.

Amounts are already in the account's base currency. FIFO realized results cover
the statement period; unrealized results are an ending stock, never period P&L.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from decimal import Decimal as D

from .reporting import ReportingError, number

SECTIONS = {
    "mtm": (
        "MTMPerformanceSummaryInBase",
        (
            "transactionMtm",
            "priorOpenMtm",
            "commissions",
            "other",
            "otherWithAccruals",
            "total",
            "totalWithAccruals",
        ),
    ),
    "realized_unrealized": (
        "FIFOPerformanceSummaryInBase",
        (
            "costAdj",
            "realizedSTProfit",
            "realizedSTLoss",
            "realizedLTProfit",
            "realizedLTLoss",
            "totalRealizedPnl",
            "unrealizedSTProfit",
            "unrealizedSTLoss",
            "unrealizedLTProfit",
            "unrealizedLTLoss",
            "totalUnrealizedPnl",
            "totalFifoPnl",
            "transferredPnl",
        ),
    ),
}
IDENTITY = ("conid", "isin", "symbol", "description", "assetCategory")
# A contract-less, total-only MTM line IBKR adds under an asset class. Securities FX is
# derived from positions and closing rates, so it is an account adjustment, never a security.
FX_TRANSLATION = "P/L on FX Translation"


def translation(row: dict) -> bool:
    return bool(row["assetCategory"] and not row["conid"] and row["description"] == FX_TRANSLATION)


def close(a: D, b: D) -> None:
    if abs(a - b) > D("0.05"):
        raise ReportingError("Broker performance detail does not reconcile")


def parse(statement: ET.Element, period: dict | None, issues: list[dict]) -> dict:
    result: dict = {}
    for name, (section, fields) in SECTIONS.items():
        try:
            element = statement.find(section)
            if element is None:
                raise ReportingError("Missing " + section)
            rows, identities = [], set()
            for child in element:
                raw = child.attrib
                row: dict = {key: raw.get(key, "") for key in IDENTITY}
                row.update({key: number(raw, key) for key in fields})
                key = (row["assetCategory"], row["conid"], row["symbol"], row["description"])
                if key in identities:
                    raise ReportingError("Duplicate broker performance row")
                identities.add(key)
                if name == "mtm" and row["assetCategory"] and not translation(row):
                    for other, total in (("other", "total"), ("otherWithAccruals", "totalWithAccruals")):
                        close(row["transactionMtm"] + row["priorOpenMtm"] + row["commissions"] + row[other], row[total])
                elif name == "realized_unrealized":
                    close(
                        sum(
                            row[k] for k in ("realizedSTProfit", "realizedSTLoss", "realizedLTProfit", "realizedLTLoss")
                        ),
                        row["totalRealizedPnl"],
                    )
                    close(
                        sum(
                            row[k]
                            for k in (
                                "unrealizedSTProfit",
                                "unrealizedSTLoss",
                                "unrealizedLTProfit",
                                "unrealizedLTLoss",
                            )
                        ),
                        row["totalUnrealizedPnl"],
                    )
                    close(row["totalRealizedPnl"] + row["totalUnrealizedPnl"], row["totalFifoPnl"])
                rows.append(row)
            total_name = "Total P/L" if name == "mtm" else "Total (All Assets)"
            totals = [r for r in rows if not r["assetCategory"] and r["description"] == total_name]
            if len(totals) != 1:
                raise ReportingError("Missing or ambiguous broker performance total")
            total = totals[0]
            assets, adjustments = [], []
            for row in rows:
                if row["assetCategory"] and not (name == "mtm" and translation(row)):
                    assets.append(row)
                elif row is not total:
                    adjustments.append(row)
            if name == "realized_unrealized":
                if adjustments:
                    raise ReportingError("Unknown realized/unrealized adjustment")
                for key in fields:
                    close(sum(r[key] for r in assets), total[key])
            else:
                # IBKR excludes withholding on interest from its displayed MTM
                # total. Commission rows already include transaction taxes.
                if any(
                    r["description"] not in ("Broker Interest", "Withholding on Interest", "Other Fees", FX_TRANSLATION)
                    for r in adjustments
                ):
                    raise ReportingError("Unknown MTM adjustment")
                for key in ("total", "totalWithAccruals"):
                    close(
                        sum(r[key] for r in assets)
                        + sum(
                            r[key]
                            for r in adjustments
                            if r["description"] in ("Broker Interest", "Other Fees", FX_TRANSLATION)
                        ),
                        total[key],
                    )
                fees = [r for r in adjustments if r["description"] == "Other Fees"]
                if fees:
                    if period is None:
                        raise ReportingError("Other Fees requires a supported NAV bridge")
                    for key in ("total", "totalWithAccruals"):
                        close(sum(r[key] for r in fees), number(period["components"], "otherFees"))
            result[name] = dict(rows=assets, adjustments=adjustments, total=total)
        except ReportingError as exc:
            result[name] = None
            issues.append(dict(code="detail_unavailable", detail=name, message=str(exc)))
    mtm = result.get("mtm")
    if mtm and period:
        components = period["components"]
        bridge = dict(
            mtm_with_dividend_accruals=mtm["total"]["totalWithAccruals"],
            withholding_on_interest=sum(
                r["total"] for r in mtm["adjustments"] if r["description"] == "Withholding on Interest"
            ),
            interest_accrual_change=number(components, "changeInInterestAccruals"),
            fx_translation=number(components, "fxTranslation"),
        )
        # Other account adjustments can exist. Expose their difference; never
        # invent a security allocation or overwrite the broker's account P&L.
        bridge["other_account_adjustments"] = period["pnl"] - sum(bridge.values())
        result["account_bridge"] = bridge
    return result
