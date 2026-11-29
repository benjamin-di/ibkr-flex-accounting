"""Optional native Flex cash, NAV and FX controls; never portfolio valuation inputs."""

from __future__ import annotations

import datetime as dt
import itertools
import xml.etree.ElementTree as ET
from decimal import Decimal as D

from .reporting import TOL, ReportingError, date, matches_window_start, number


def validate(
    statement: ET.Element,
    cash: dict[str, dict],
    nav: dict,
    start: dt.date,
    end: dt.date,
    *,
    checks: tuple[str, ...] | None = None,
    base_currency: str = "EUR",
) -> list[str]:
    checked: list[str] = []
    funds = statement.find("StmtFunds")
    if funds is not None and (checks is None or "native_cash_ledger" in checks):
        grouped: dict[str, list[dict]] = {}
        for element in funds:
            r = element.attrib
            if r.get("levelOfDetail") == "Currency":
                grouped.setdefault(r.get("currency", ""), []).append(r)
        if set(grouped) != set(cash):
            raise ReportingError("Statement of Funds must include every native cash currency")
        for ccy, rows in grouped.items():
            if (
                len(rows) < 2
                or rows[0].get("activityDescription") != "Starting Balance"
                or rows[-1].get("activityDescription") != "Ending Balance"
                or not matches_window_start(rows[0].get("reportDate"), start)
                or date(rows[0].get("reportDate")) > end
                or date(rows[-1].get("reportDate")) != end
            ):
                raise ReportingError("Statement of Funds opening/closing controls missing")
            for row, field in ((rows[0], "startingCash"), (rows[-1], "endingCash")):
                if abs(number(row, "balance") - number(cash[ccy], field)) > TOL:
                    raise ReportingError(f"Statement of Funds cash boundary differs: {ccy}")
            for before, after in itertools.pairwise(rows):
                if abs(number(before, "balance") + number(after, "amount") - number(after, "balance")) > TOL:
                    raise ReportingError(f"Statement of Funds running balance differs: {ccy}")
        checked.append("native_cash_ledger")

    change = statement.find("ChangeInNAV")
    if change is not None and (checks is None or "broker_nav_bridge" in checks):
        r = change.attrib
        if (
            not matches_window_start(r.get("fromDate"), start)
            or date(r.get("fromDate")) > end
            or date(r.get("toDate")) != end
            or r.get("currency") != base_currency
        ):
            raise ReportingError("Change in NAV window/currency differs")
        components = """mtm mtmAtPaxos realized changeInUnrealized costAdjustments transferredPnlAdjustments
            depositsWithdrawals carbonCredits donations internalCashTransfers paxosTransfers excessFundSweep
            assetTransfers debitCardActivity billPay grantActivity dividends withholdingTax withholding871m
            withholdingTaxCollected changeInDividendAccruals changeInLiteSurchargeAccruals
            changeInCGTWithholdingAccruals interest changeInInterestAccruals changeInIncentiveCouponAccruals
            brokerFees changeInBrokerFeeAccruals advisorFees clientFees otherFees otherIncome feesReceivables
            commissions commissionsAtPaxos referralFee commissionCreditsRedemption commissionReceivables
            forexCommissions transactionTax taxReceivables salesTax billableSalesTax softDollars netFxTrading
            fxTranslation linkingAdjustments other corporateActionProceeds""".split()
        movement = sum((number(r, k) for k in components), D(0))
        if abs(number(r, "startingValue") + movement - number(r, "endingValue")) > D("0.05"):
            raise ReportingError("Change in NAV components do not reconcile")
        if abs(number(r, "endingValue") - number(nav, "total")) > D("0.05"):
            raise ReportingError("Change in NAV closing total differs")
        checked.append("broker_nav_bridge")

    positions = statement.find("FxPositions")
    if positions is not None and (checks is None or "broker_fx_balances" in checks):
        seen: set[str] = set()
        for element in positions:
            r = element.attrib
            ccy = r.get("fxCurrency")
            if (
                ccy in seen
                or ccy not in cash
                or r.get("levelOfDetail") != "SUMMARY"
                or r.get("functionalCurrency") != base_currency
                or date(r.get("reportDate")) != end
            ):
                raise ReportingError("Forex Balances identity/detail differs")
            seen.add(ccy)
            if abs(number(r, "quantity") - number(cash[ccy], "endingCash")) > TOL:
                raise ReportingError(f"Forex Balances differs from native cash: {ccy}")
            if abs(number(r, "value") + number(r, "costBasis") - number(r, "unrealizedPL")) > TOL:
                raise ReportingError("Forex Balances unrealized P/L does not reconcile")
        if seen != set(cash):
            raise ReportingError("Forex Balances missing a native cash currency")
        checked.append("broker_fx_balances")

    transactions = statement.find("FxTransactions")
    if transactions is not None and (checks is None or "broker_fx_realized" in checks):
        for element in transactions:
            r = element.attrib
            if r.get("levelOfDetail") != "TRANSACTION" or r.get("functionalCurrency") != base_currency:
                raise ReportingError("Forex P/L detail/currency differs")
            if abs(number(r, "proceeds") + number(r, "cost") - number(r, "realizedPL")) > TOL:
                raise ReportingError("Forex transaction realized P/L does not reconcile")
        checked.append("broker_fx_realized")
    return checked
