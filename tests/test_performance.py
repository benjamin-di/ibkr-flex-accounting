"""Broker performance detail: per-row and total arithmetic, adjustments and the account bridge."""

import unittest
import xml.etree.ElementTree as ET
from decimal import Decimal as D

from ibkr_flex_accounting import performance as ibkr_performance

MTM = ("transactionMtm", "priorOpenMtm", "commissions", "other", "otherWithAccruals", "total", "totalWithAccruals")
FIFO = (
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
)
# Shapes follow the live Flex sections: asset rows carry an assetCategory, account-level rows leave it blank.
MTM_ROWS = [
    (("STK", "1", "ONE", "ONE INC"), ("0", "10", "-1", "0", "2", "9", "11")),
    (("CASH", "1029", "USD", "USD"), ("0", "3", "0", "0", "0", "3", "3")),
    (("", "", "", "Broker Interest"), ("0", "0", "0", "0", "0", "-4", "-4")),
    (("", "", "", "Withholding on Interest"), ("0", "0", "0", "0", "0", "-0.5", "-0.5")),
    (("", "", "", "Total P/L"), ("0", "0", "0", "0", "0", "8", "10")),
]
FIFO_ROWS = [
    (("STK", "1", "ONE", "ONE INC"), ("0", "5", "-2", "0", "0", "3", "7", "-1", "0", "0", "6", "9", "0")),
    (("CASH", "1029", "USD", "USD"), ("0", "1", "0", "0", "0", "1", "0", "0", "0", "0", "0", "1", "0")),
    (("", "", "", "Total (All Assets)"), ("0", "6", "-2", "0", "0", "4", "7", "-1", "0", "0", "6", "10", "0")),
]


def statement(mtm=MTM_ROWS, fifo=FIFO_ROWS):
    root = ET.Element("FlexStatement")
    for section, tag, fields, rows in (
        ("MTMPerformanceSummaryInBase", "MTMPerformanceSummaryUnderlying", MTM, mtm),
        ("FIFOPerformanceSummaryInBase", "FIFOPerformanceSummaryUnderlying", FIFO, fifo),
    ):
        if rows is None:
            continue
        element = ET.SubElement(root, section)
        for (asset, conid, symbol, description), values in rows:
            ET.SubElement(
                element,
                tag,
                assetCategory=asset,
                conid=conid,
                symbol=symbol,
                description=description,
                isin="",
                **dict(zip(fields, values)),
            )
    return root


def period(pnl="20"):
    return dict(pnl=D(pnl), components=dict(changeInInterestAccruals="1.5", fxTranslation="-0.25"))


def replaced(rows, description, **changes):
    return [
        (identity, tuple(changes.get(k, v) for k, v in zip(MTM if len(values) == 7 else FIFO, values)))
        if identity[3] == description
        else (identity, values)
        for identity, values in rows
    ]


class Performance(unittest.TestCase):
    def test_classification_does_not_compare_every_pair_of_contracts(self):
        # Count identity comparisons instead of setting a machine-dependent time limit.
        class Contract(str):
            comparisons = 0
            __hash__ = str.__hash__

            def __eq__(self, other):
                Contract.comparisons += 1
                return super().__eq__(other)

        count = 64
        rows = [(("STK", Contract(i), "S", "Stock"), ("0",) * len(MTM)) for i in range(count)]
        rows.append((("", "", "", "Total P/L"), ("0",) * len(MTM)))
        issues = []
        mtm = ibkr_performance.parse(statement(mtm=rows), None, issues)["mtm"]
        self.assertEqual(issues, [])
        self.assertEqual(len(mtm["rows"]), count)
        self.assertLessEqual(Contract.comparisons, count)

    def test_interleaved_rows_keep_section_order_and_distinguish_translation_by_contract(self):
        label = "P/L on FX Translation"
        asset = (("STK", "7", "SEVEN", label), MTM_ROWS[0][1])
        translation = (("STK", "", "", label), ("0",) * len(MTM))
        mtm = [MTM_ROWS[3], MTM_ROWS[1], MTM_ROWS[-1], translation, asset, MTM_ROWS[2]]
        fifo = [FIFO_ROWS[1], FIFO_ROWS[-1], (("STK", "", "", label), FIFO_ROWS[0][1])]
        issues = []
        result = ibkr_performance.parse(statement(mtm=mtm, fifo=fifo), period(), issues)
        self.assertEqual(issues, [])
        self.assertEqual([r["conid"] for r in result["mtm"]["rows"]], ["1029", "7"])
        self.assertEqual(
            [r["description"] for r in result["mtm"]["adjustments"]],
            ["Withholding on Interest", label, "Broker Interest"],
        )
        self.assertEqual([r["description"] for r in result["realized_unrealized"]["rows"]], ["USD", label])

    def test_rows_adjustments_totals_and_account_bridge(self):
        issues = []
        result = ibkr_performance.parse(statement(), period(), issues)
        self.assertEqual(issues, [])
        mtm = result["mtm"]
        self.assertEqual([r["symbol"] for r in mtm["rows"]], ["ONE", "USD"])
        self.assertEqual([r["description"] for r in mtm["adjustments"]], ["Broker Interest", "Withholding on Interest"])
        self.assertEqual((mtm["total"]["total"], mtm["total"]["totalWithAccruals"]), (D("8"), D("10")))
        self.assertEqual(mtm["rows"][0]["isin"], "")
        fifo = result["realized_unrealized"]
        self.assertEqual([r["conid"] for r in fifo["rows"]], ["1", "1029"])
        self.assertEqual(fifo["adjustments"], [])
        self.assertEqual(
            (fifo["total"]["totalRealizedPnl"], fifo["total"]["totalUnrealizedPnl"], fifo["total"]["totalFifoPnl"]),
            (D("4"), D("6"), D("10")),
        )
        # Withholding on interest is outside the broker's displayed MTM total; the bridge adds it back
        # with the accrual change and FX translation, and exposes what is still unexplained.
        self.assertEqual(
            result["account_bridge"],
            dict(
                mtm_with_dividend_accruals=D("10"),
                withholding_on_interest=D("-0.5"),
                interest_accrual_change=D("1.5"),
                fx_translation=D("-0.25"),
                other_account_adjustments=D("9.25"),
            ),
        )

    def test_without_period_there_is_no_bridge(self):
        result = ibkr_performance.parse(statement(), None, [])
        self.assertNotIn("account_bridge", result)
        self.assertIsNotNone(result["mtm"])

    def test_missing_or_ambiguous_total_qualifies_only_that_section(self):
        second_total = [(("", "second", "", "Total P/L"), MTM_ROWS[-1][1])]  # distinct identity, same label
        for rows in (MTM_ROWS[:-1], MTM_ROWS + second_total):
            with self.subTest(totals=len(rows) - 4):
                issues = []
                result = ibkr_performance.parse(statement(mtm=rows), period(), issues)
                self.assertIsNone(result["mtm"])
                self.assertIsNotNone(result["realized_unrealized"])
                self.assertNotIn("account_bridge", result)
                self.assertEqual(
                    [(i["code"], i["detail"], i["message"]) for i in issues],
                    [("detail_unavailable", "mtm", "Missing or ambiguous broker performance total")],
                )

    def test_missing_section_is_reported_by_name(self):
        issues = []
        result = ibkr_performance.parse(statement(fifo=None), period(), issues)
        self.assertIsNone(result["realized_unrealized"])
        self.assertEqual(issues[0]["message"], "Missing FIFOPerformanceSummaryInBase")
        self.assertIn("account_bridge", result, "the MTM side still bridges")

    def test_row_and_total_arithmetic_must_reconcile(self):
        cases = [
            (
                "mtm",
                statement(mtm=replaced(MTM_ROWS, "ONE INC", total="9.5")),
                "Broker performance detail does not reconcile",
            ),
            (
                "mtm",
                statement(mtm=replaced(MTM_ROWS, "Total P/L", total="8.5")),
                "Broker performance detail does not reconcile",
            ),
            (
                "realized_unrealized",
                statement(fifo=replaced(FIFO_ROWS, "ONE INC", totalRealizedPnl="2")),
                "Broker performance detail does not reconcile",
            ),
            (
                "realized_unrealized",
                statement(fifo=replaced(FIFO_ROWS, "Total (All Assets)", totalFifoPnl="11")),
                "Broker performance detail does not reconcile",
            ),
        ]
        for name, stmt, message in cases:
            with self.subTest(name=name):
                issues = []
                result = ibkr_performance.parse(stmt, period(), issues)
                self.assertIsNone(result[name])
                self.assertEqual([(i["detail"], i["message"]) for i in issues], [(name, message)])

    def test_fx_translation_line_is_an_account_adjustment_not_a_security(self):
        # IBKR 2026-09-24: a contract-less STK row carrying only a total, included in Total P/L.
        translation = [(("STK", "", "", "P/L on FX Translation"), ("0", "0", "0", "0", "0", "2", "2"))]
        rows = (
            MTM_ROWS[:2]
            + translation
            + MTM_ROWS[2:-1]
            + replaced(MTM_ROWS[-1:], "Total P/L", total="10", totalWithAccruals="12")
        )
        issues = []
        mtm = ibkr_performance.parse(statement(mtm=rows), period(), issues)["mtm"]
        self.assertEqual(issues, [])
        self.assertEqual([r["symbol"] for r in mtm["rows"]], ["ONE", "USD"])
        self.assertIn("P/L on FX Translation", [r["description"] for r in mtm["adjustments"]])

    def test_unknown_adjustment_rows_are_rejected(self):
        advisor = [(("", "", "", "Advisor Fees"), ("0", "0", "0", "0", "0", "-1", "-1"))]
        issues = []
        self.assertIsNone(
            ibkr_performance.parse(statement(mtm=MTM_ROWS[:-1] + advisor + MTM_ROWS[-1:]), period(), issues)["mtm"]
        )
        self.assertEqual(issues[0]["message"], "Unknown MTM adjustment")
        transferred = [(("", "", "", "Transferred"), ("0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0"))]
        issues = []
        self.assertIsNone(
            ibkr_performance.parse(statement(fifo=FIFO_ROWS[:-1] + transferred + FIFO_ROWS[-1:]), period(), issues)[
                "realized_unrealized"
            ]
        )
        self.assertEqual(issues[0]["message"], "Unknown realized/unrealized adjustment")

    def test_duplicate_identity_and_invalid_numbers_are_rejected(self):
        issues = []
        ibkr_performance.parse(statement(mtm=MTM_ROWS[:1] + MTM_ROWS), period(), issues)
        self.assertEqual(issues[0]["message"], "Duplicate broker performance row")
        issues = []
        ibkr_performance.parse(statement(fifo=replaced(FIFO_ROWS, "USD", totalFifoPnl="NaN")), period(), issues)
        self.assertEqual(issues[0]["message"], "Missing or invalid Flex numeric field: totalFifoPnl")


if __name__ == "__main__":
    unittest.main()
