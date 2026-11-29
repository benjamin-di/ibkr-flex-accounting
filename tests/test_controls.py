"""Native Flex cash, FX and payload controls, independent of any activity interpretation."""

import datetime as dt
import unittest
import xml.etree.ElementTree as ET

from ibkr_flex_accounting import controls as ibkr_controls
from ibkr_flex_accounting import reporting as flex

DAY = dt.date(2026, 9, 8)
CASH = {"EUR": {"startingCash": "-100", "endingCash": "-101"}}


def with_funds():
    stmt = ET.Element("FlexStatement")
    funds = ET.SubElement(stmt, "StmtFunds")
    records = [
        ("Starting Balance", "", "0", "-100"),
        ("Interest", "interest", "-10", "-110"),
        ("Dividend", "div1", "5", "-105"),
        ("Dividend", "div2", "5", "-100"),
        ("Tax", "tax", "-1", "-101"),
        ("Ending Balance", "", "0", "-101"),
    ]
    for description, identity, amount, balance in records:
        ET.SubElement(
            funds,
            "StatementOfFundsLine",
            currency="EUR",
            levelOfDetail="Currency",
            reportDate="20260908",
            date="20260908",
            activityDescription=description,
            transactionID=identity,
            amount=amount,
            balance=balance,
        )
    return stmt


class Controls(unittest.TestCase):
    def test_weekend_prefix_does_not_remove_native_ledger_controls(self):
        start = dt.date(2026, 9, 6)
        stmt = with_funds()
        stmt.find("StmtFunds")[0].set("reportDate", "20260907")
        self.assertEqual(ibkr_controls.validate(stmt, CASH, {}, start, DAY), ["native_cash_ledger"])
        stmt.find("StmtFunds")[0].set("reportDate", "20260908")
        with self.assertRaisesRegex(flex.ReportingError, "opening/closing"):
            ibkr_controls.validate(stmt, CASH, {}, start, DAY)

    def test_ledger_boundaries_and_each_running_balance_are_checked(self):
        stmt = with_funds()
        self.assertEqual(
            ibkr_controls.validate(stmt, CASH, {}, DAY, DAY, checks=("native_cash_ledger",)), ["native_cash_ledger"]
        )
        stmt.find("StmtFunds")[2].set("balance", "-104")
        with self.assertRaisesRegex(flex.ReportingError, "running balance"):
            ibkr_controls.validate(stmt, CASH, {}, DAY, DAY, checks=("native_cash_ledger",))

    def test_missing_native_currency_and_cash_mismatch_are_rejected(self):
        stmt = with_funds()
        stmt.find("StmtFunds")[-1].set("balance", "-100")
        with self.assertRaisesRegex(flex.ReportingError, "cash boundary"):
            ibkr_controls.validate(stmt, CASH, {}, DAY, DAY, checks=("native_cash_ledger",))
        stmt = with_funds()
        for row in stmt.find("StmtFunds"):
            row.set("levelOfDetail", "BaseCurrency")
        with self.assertRaisesRegex(flex.ReportingError, "native cash currency"):
            ibkr_controls.validate(stmt, CASH, {}, DAY, DAY, checks=("native_cash_ledger",))

    def test_fx_checks_are_native_controls_with_separate_cost_arithmetic(self):
        stmt = ET.Element("FlexStatement")
        positions = ET.SubElement(stmt, "FxPositions")
        ET.SubElement(
            positions,
            "FxPosition",
            fxCurrency="USD",
            functionalCurrency="EUR",
            reportDate="20260908",
            levelOfDetail="SUMMARY",
            quantity="100",
            value="90",
            costBasis="-80",
            unrealizedPL="10",
        )
        transactions = ET.SubElement(stmt, "FxTransactions")
        row = ET.SubElement(
            transactions,
            "FxTransaction",
            functionalCurrency="EUR",
            levelOfDetail="TRANSACTION",
            proceeds="50",
            cost="-40",
            realizedPL="10",
        )
        self.assertEqual(
            ibkr_controls.validate(stmt, {"USD": {"endingCash": "100"}}, {}, DAY, DAY),
            ["broker_fx_balances", "broker_fx_realized"],
        )
        row.set("realizedPL", "11")
        with self.assertRaisesRegex(flex.ReportingError, "realized P/L"):
            ibkr_controls.validate(stmt, {"USD": {"endingCash": "100"}}, {}, DAY, DAY)
        row.set("realizedPL", "10")
        positions[0].set("quantity", "101")
        with self.assertRaisesRegex(flex.ReportingError, "native cash"):
            ibkr_controls.validate(stmt, {"USD": {"endingCash": "100"}}, {}, DAY, DAY)

    def test_error_payload_and_external_entities_are_not_data(self):
        with self.assertRaises(flex.ReportingError) as caught:
            flex.xml(b"<FlexStatementResponse><ErrorCode>1019</ErrorCode></FlexStatementResponse>")
        self.assertTrue(caught.exception.retryable)
        with self.assertRaises(flex.ReportingError):
            flex.xml(b'<!DOCTYPE a [<!ENTITY a "secret">]><a/>')


if __name__ == "__main__":
    unittest.main()
