"""Closing-account and provisional valuation contracts, independent of lot history."""

import datetime as dt
import unittest
import xml.etree.ElementTree as ET
from copy import deepcopy
from decimal import Decimal as D

from ibkr_flex_accounting import account

DAY = dt.date(2026, 9, 8)


def fixture():
    return b"""<FlexQueryResponse queryName="Portfolio Accounting" type="AF"><FlexStatements>
<FlexStatement accountId="TEST" fromDate="20260908" toDate="20260908" whenGenerated="20260909;070000">
<CashReport>
<CashReportCurrency currency="EUR" fromDate="20260908" toDate="20260908" startingCash="100" endingCash="100" endingSettledCash="100"/>
<CashReportCurrency currency="USD" fromDate="20260908" toDate="20260908" startingCash="-10" endingCash="-10" endingSettledCash="-5" slbEndingCashCollateral="100"/>
</CashReport>
<OpenPositions>
<OpenPosition conid="1" isin="STOCK1" symbol="ONE" assetCategory="STK" currency="EUR" reportDate="20260908" levelOfDetail="SUMMARY" position="5" markPrice="20" positionValue="100" costBasisMoney="90" costBasisPrice="18" fifoPnlUnrealized="10" fxRateToBase="1" multiplier="1"/>
<OpenPosition conid="2" isin="STOCK2" symbol="TWO" assetCategory="STK" currency="USD" reportDate="20260908" levelOfDetail="SUMMARY" position="2" markPrice="50" positionValue="100" costBasisMoney="80" costBasisPrice="40" fifoPnlUnrealized="20" fxRateToBase="0.8" multiplier="1"/>
<OpenPosition conid="3" isin="BOND3" symbol="THREE" assetCategory="BOND" currency="EUR" reportDate="20260908" levelOfDetail="SUMMARY" position="1000" markPrice="101" positionValue="1010" costBasisMoney="1000" costBasisPrice="100" fifoPnlUnrealized="10" accruedInt="10" fxRateToBase="1" multiplier="1"/>
</OpenPositions>
<InterestAccruals><InterestAccrual currency="EUR" fromDate="20260908" toDate="20260908" startingAccrualBalance="8" interestAccrued="0" accrualReversal="0" endingAccrualBalance="8"/></InterestAccruals>
<OpenDividendAccruals><Accrual currency="USD" isin="STOCK2" netAmount="2.5"/></OpenDividendAccruals>
<EquitySummaryInBase><EquitySummary currency="EUR" reportDate="20260908" cash="92" stock="180" bonds="1010" interestAccruals="8" dividendAccruals="2" total="1292" brokerInterestAccrualsComponent="0" bondInterestAccrualsComponent="0"/></EquitySummaryInBase>
<ConversionRates><ConversionRate fromCurrency="USD" toCurrency="EUR" reportDate="20260908" rate="0.8"/></ConversionRates>
<Trades/><CorporateActions/><Transfers/>
</FlexStatement></FlexStatements></FlexQueryResponse>"""


def parse(payload=None):
    return account.parse(
        payload or fixture(),
        account="TEST",
        query_name="Portfolio Accounting",
        start=DAY,
        end=DAY,
        source="fixture.xml",
    )


class AccountCloses(unittest.TestCase):
    def test_owned_assembly_preserves_snapshot_isolation_and_rejected_generations(self):
        report = parse()
        initial = account.empty_store()
        copied = account.merge(initial, report)
        self.assertEqual(initial["reports"], [])
        owned = account.empty_store()
        self.assertIs(account.merge(owned, report, in_place=True), owned)
        self.assertEqual(owned, copied)
        report["positions"][0]["qty"] = "999"
        self.assertEqual(owned["reports"][0]["positions"][0]["qty"], "5")
        snapshot = deepcopy(owned)
        conflict = parse()
        conflict["sha256"] = "conflicting-generation"
        with self.assertRaises(account.ReportingError):
            account.merge(owned, conflict, in_place=True)
        self.assertEqual(owned, snapshot)
        mixed = parse()
        mixed["account"] = "OTHER"
        with self.assertRaises(account.ReportingError):
            account.merge(owned, mixed, in_place=True)
        self.assertEqual(owned, snapshot)
        corrected = parse()
        corrected["generated_at"] = "2026-09-09T09:00:00"
        corrected["sha256"] = "correction"
        expected = account.merge(snapshot, corrected)
        account.merge(owned, corrected, in_place=True)
        self.assertEqual(owned, expected)
        expected["reports"][0]["positions"][0]["qty"] = "1"
        self.assertEqual(owned["reports"][0]["positions"][0]["qty"], "5")

    def test_reported_positions_nav_and_native_balances(self):
        result = parse()
        view = account.value(result, DAY)
        self.assertEqual(view["nav"], "1292")
        self.assertEqual(view["basis"], "broker_close")
        self.assertEqual([r["qty"] for r in view["positions"]], ["5", "2", "1000"])
        self.assertEqual(result["broker_accruals"], {"EUR": "-2"})
        self.assertEqual(result["cash"][1]["settled"], "-5")
        self.assertEqual(result["cash"][1]["collateral"], "100")
        self.assertEqual(view["market_movement"], None)
        self.assertIsNone(result["equity_summary_base"])
        self.assertIsNone(view["equity_summary_base"])

    def test_equity_summary_base_gross_balances_validated_and_exposed(self):
        raw = fixture().replace(
            b'cash="92" ',
            b'cash="92" cashLong="100" cashShort="-8" interestAccrualsLong="11" interestAccrualsShort="-3" ',
        )
        result = parse(raw)
        expected = {
            "cash_long": "100",
            "cash_short": "-8",
            "interest_accruals_long": "11",
            "interest_accruals_short": "-3",
            "dividend_accruals": "2",
        }
        self.assertEqual(result["equity_summary_base"], expected)
        view = account.value(result, DAY)
        self.assertEqual(view["equity_summary_base"], expected)
        self.assertNotEqual(account.revision(view), account.revision(account.value(parse(), DAY)))

        bad_sum = fixture().replace(
            b'cash="92" ',
            b'cash="92" cashLong="100" cashShort="-5" interestAccrualsLong="11" interestAccrualsShort="-3" ',
        )
        with self.assertRaises(account.ReportingError):
            parse(bad_sum)

        bad_sign = fixture().replace(
            b'cash="92" ',
            b'cash="92" cashLong="100" cashShort="-8" interestAccrualsLong="5" interestAccrualsShort="3" ',
        )
        with self.assertRaises(account.ReportingError):
            parse(bad_sign)

    def test_complete_snapshot_owns_positions_despite_uninterpreted_events(self):
        root = ET.fromstring(fixture())
        ET.SubElement(root.find(".//Trades"), "Trade", transactionID="SOLD", quantity="-999")
        ET.SubElement(root.find(".//CorporateActions"), "Action", type="MERGER", quantity="500")
        ET.SubElement(root.find(".//Transfers"), "Transfer", type="IN", quantity="100")
        result = parse(ET.tostring(root))
        self.assertEqual(result["positions"][0]["qty"], "5")
        self.assertEqual(len(result["activity"]["CorporateActions"]), 1)

    def test_missing_interest_breakdown_preserves_known_nav(self):
        root = ET.fromstring(fixture())
        s = root.find(".//FlexStatement")
        s.remove(s.find("InterestAccruals"))
        result = parse(ET.tostring(root))
        self.assertEqual(account.value(result, DAY)["nav"], "1292")
        self.assertIsNone(result["broker_accruals"])
        self.assertEqual(result["issues"][0]["detail"], "interestAccruals")

    def test_conflicting_interest_split_is_qualified_without_losing_nav(self):
        raw = fixture().replace(b'brokerInterestAccrualsComponent="0"', b'brokerInterestAccrualsComponent="-2"')
        raw = raw.replace(b'bondInterestAccrualsComponent="0"', b'bondInterestAccrualsComponent="10"')
        raw = raw.replace(b'accruedInt="10"', b'accruedInt="100"')
        result = parse(raw)
        self.assertIsNone(result["broker_accruals"])
        self.assertEqual(result["issues"][0]["detail"], "interest_split")
        self.assertEqual(account.value(result, DAY)["nav"], "1292")

    def test_optional_fx_realized_error_does_not_remove_valid_close(self):
        root = ET.fromstring(fixture())
        rows = ET.SubElement(root.find(".//FlexStatement"), "FxTransactions")
        ET.SubElement(
            rows,
            "FxTransaction",
            levelOfDetail="TRANSACTION",
            functionalCurrency="EUR",
            proceeds="10",
            cost="-9",
            realizedPL="50",
        )
        result = parse(ET.tostring(root))
        self.assertEqual(account.value(result, DAY)["nav"], "1292")
        self.assertEqual(result["issues"][0]["detail"], "broker_fx_realized")

    def test_duplicate_nav_and_positions_are_rejected(self):
        for section in ["OpenPositions", "EquitySummaryInBase"]:
            with self.subTest(section=section):
                root = ET.fromstring(fixture())
                rows = root.find(".//" + section)
                rows.append(deepcopy(rows[0]))
                with self.assertRaisesRegex(account.ReportingError, "[Dd]uplicate"):
                    parse(ET.tostring(root))

    def test_missing_position_rejected_even_if_nav_itself_balances(self):
        root = ET.fromstring(fixture())
        positions = root.find(".//OpenPositions")
        positions.remove(positions[0])
        with self.assertRaisesRegex(account.ReportingError, "stock positions/NAV"):
            parse(ET.tostring(root))

    def test_alternate_lot_detail_is_not_an_extra_holding(self):
        root = ET.fromstring(fixture())
        rows = root.find(".//OpenPositions")
        extra = deepcopy(rows[0])
        extra.set("levelOfDetail", "LOT")
        rows.append(extra)
        self.assertEqual(len(parse(ET.tostring(root))["positions"]), 3)

    def test_nonfinite_or_conflicting_price_rejected(self):
        for price in ["NaN", "Infinity", "30"]:
            with self.subTest(price=price), self.assertRaises(account.ReportingError):
                parse(fixture().replace(b'markPrice="20"', ('markPrice="' + price + '"').encode()))

    def test_broker_correction_replaces_window_and_disposal(self):
        old = parse()
        root = ET.fromstring(fixture())
        s = root.find(".//FlexStatement")
        s.set("whenGenerated", "20260909;080000")
        positions = s.find("OpenPositions")
        positions.remove(positions[0])
        cash = s.find("CashReport")[0]
        cash.set("endingCash", "200")
        cash.set("endingSettledCash", "200")
        nav = s.find("EquitySummaryInBase")[0]
        nav.set("cash", "192")
        nav.set("stock", "80")
        updated = parse(ET.tostring(root))
        store = account.merge(account.merge(account.empty_store(), old), updated)
        self.assertEqual(len(store["reports"]), 1)
        self.assertEqual(len(account.latest(store, DAY)["positions"]), 2)
        self.assertEqual(store["superseded"], [old["sha256"]], "the replaced generation is recorded")
        self.assertEqual(account.merge(store, old), store)
        self.assertEqual(account.merge(store, updated), store)
        # Arrival order does not matter: an older generation discarded on arrival is recorded too.
        reversed_order = account.merge(account.merge(account.empty_store(), updated), old)
        self.assertEqual([r["sha256"] for r in reversed_order["reports"]], [updated["sha256"]])
        self.assertEqual(reversed_order["superseded"], [old["sha256"]])
        self.assertNotIn("superseded", account.merge(account.empty_store(), old), "nothing set aside")

    def test_parser_accepts_the_statement_window_when_none_is_requested(self):
        result = account.parse(fixture(), account="TEST", query_name="Portfolio Accounting", source="fixture.xml")
        self.assertEqual((result["start"], result["end"]), (str(DAY), str(DAY)))
        with self.assertRaisesRegex(account.ReportingError, "window mismatch"):
            account.parse(
                fixture(),
                account="TEST",
                query_name="Portfolio Accounting",
                source="fixture.xml",
                start=DAY - dt.timedelta(days=1),
                end=DAY,
            )

    def test_weekend_statement_opening_keeps_native_cash_and_interest_controls(self):
        for opening in ("20260905", "20260906"):
            with self.subTest(opening=opening):
                root = ET.fromstring(fixture())
                statement = root.find(".//FlexStatement")
                statement.set("fromDate", opening)
                for section in ("CashReport", "InterestAccruals"):
                    for row in statement.find(section):
                        row.set("fromDate", "20260907")
                result = account.parse(
                    ET.tostring(root), account="TEST", query_name="Portfolio Accounting", source="weekend.xml"
                )
                self.assertEqual(result["start"], str(account.date(opening)))
                self.assertEqual(account.value(result, DAY)["nav"], "1292")
                self.assertEqual(result["broker_accruals"], {"EUR": "-2"})

    def test_cash_window_cannot_skip_a_weekday_or_change_its_close(self):
        for opening, cash_opening, cash_closing in (
            ("20260906", "20260908", "20260908"),
            ("20260904", "20260907", "20260908"),
            ("20260906", "20260904", "20260908"),
            ("20260906", "20260907", "20260907"),
        ):
            with self.subTest(window=(opening, cash_opening, cash_closing)):
                root = ET.fromstring(fixture())
                root.find(".//FlexStatement").set("fromDate", opening)
                for row in root.findall(".//CashReport/*"):
                    row.set("fromDate", cash_opening)
                    row.set("toDate", cash_closing)
                with self.assertRaisesRegex(account.ReportingError, "Cash Report identity/window"):
                    account.parse(
                        ET.tostring(root),
                        account="TEST",
                        query_name="Portfolio Accounting",
                        source="invalid-window.xml",
                    )

    def test_broker_close_reports_the_reconciled_position_value(self):
        # The mark reproduces the value within tolerance; the close shows the broker's value itself.
        report = parse(
            fixture().replace(
                b'positionValue="100" costBasisMoney="90"', b'positionValue="100.04" costBasisMoney="90.04"'
            )
        )
        view = account.value(report, DAY)
        self.assertEqual(view["positions"][0]["market_value"], "100.04")
        self.assertEqual(view["basis"], "broker_close")
        estimate = account.value(report, DAY + dt.timedelta(days=1))
        self.assertEqual(D(estimate["positions"][0]["market_value"]), D("100"), "estimates keep quantity x mark")


class MarketValuations(unittest.TestCase):
    @staticmethod
    def quotes(p, day):
        prices = {"1": ("22", "21"), "2": ("55", "50"), "3": ("102", "101")}
        return dict(price=prices[p["conid"]][day == DAY], date=str(day), basis="market")

    @staticmethod
    def fx(ccy, day):
        return dict(rate="0.9" if day > DAY else "0.8", date=str(day), basis="FX")

    def test_pending_flex_updates_market_values_without_changing_quantities(self):
        report = parse()
        before = deepcopy(report)
        view = account.value(report, DAY + dt.timedelta(days=1), quote=self.quotes, fx=self.fx, prior=DAY)
        # 105 + 99 + 1020 securities, 100 - 9 cash, 8 interest + 2.25 dividends: the broker's
        # 20 mark on security 1 is retained and moved by the venue's 21 -> 22, not replaced by 22.
        self.assertEqual(D(view["nav"]), D("1325.25"))
        self.assertEqual(view["accounting_date"], str(DAY))
        self.assertEqual(view["valuation_date"], "2026-09-09")
        self.assertEqual(view["basis"], "market_estimate")
        self.assertEqual(D(view["market_movement"]), D("34"))  # market basis 21, not broker 20
        self.assertEqual(D(view["account_market_movement"]), D("33.25"))
        self.assertEqual(
            D(view["nav"]) - D(view["confirmed_nav"]),
            D(view["account_market_movement"]),
            "a projected NAV moves exactly by its attributed movements",
        )
        self.assertEqual(D(view["retained_broker_basis"]), D("-5"), "broker mark 20 less venue close 21 on 5 shares")
        self.assertEqual(D(view["positions"][0]["market_basis"]), D("-5"))
        self.assertEqual(
            D(view["positions"][0]["market_price"]), D("21"), "broker mark 20 carried by the venue move 21 -> 22"
        )
        self.assertEqual(view["positions"][0]["venue_price"], "22", "the venue close is retained as evidence")
        self.assertTrue(view["positions"][0]["price_basis"].endswith("(Flex mark carried)"))
        self.assertEqual(report, before)
        self.assertEqual(view["confirmed_nav"], "1292")

    def test_projection_retains_broker_bond_marks_against_venue_closes(self):
        # A bond marked 101 by the broker but printing 100.5 then 100.4 on the venue lost 1,
        # not 6: the persistent 0.5-point level difference is retained basis, never P&L.
        def quote(p, d):
            if p["conid"] == "3":
                return dict(price="100.4" if d > DAY else "100.5", date=str(d), basis="market")
            return self.quotes(p, d)

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=self.fx, prior=DAY)
        bond = view["positions"][2]
        self.assertEqual(D(bond["market_movement"]), D("-1"))
        self.assertEqual(D(bond["market_value"]), D("1009"))
        self.assertEqual(D(bond["market_basis"]), D("5"), "broker 101 less venue 100.5 on 1,000 nominal")
        self.assertEqual(D(bond["market_price"]), D("100.9"), "carried mark: 101 moved by the venue -0.1")
        self.assertEqual(D(bond["venue_price"]), D("100.4"))
        self.assertEqual(D(view["retained_broker_basis"]), D("0"), "security 1's -5 and the bond's +5 net to zero")
        self.assertEqual(D(view["nav"]) - D(view["confirmed_nav"]), D(view["account_market_movement"]))

        # Without a matched venue quote at the accounting date the level projection remains.
        def unmatched(p, d):
            return None if (p["conid"] == "3" and d == DAY) else quote(p, d)

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=unmatched, fx=self.fx, prior=DAY)
        self.assertEqual(D(view["positions"][2]["market_value"]), D("1004"))
        self.assertIsNone(view["positions"][2]["market_basis"])
        self.assertIsNone(view["positions"][2]["venue_price"])
        self.assertEqual(D(view["positions"][2]["market_price"]), D("100.4"))

    def test_missing_quote_keeps_dated_value_and_partial_movement(self):
        def quote(p, d):
            return None if p["conid"] == "1" else self.quotes(p, d)

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=self.fx, prior=DAY)
        self.assertEqual(D(view["nav"]), D("1320.25"))
        self.assertIsNone(view["market_movement"])
        self.assertEqual(view["price_gaps"], ["1:EUR"])
        self.assertEqual(D(view["known_market_movement"]), D("29"))

    def test_no_market_feed_retains_values_and_never_claims_zero_daily_pnl(self):
        view = account.value(parse(), DAY + dt.timedelta(days=1), prior=DAY)
        self.assertEqual(D(view["nav"]), D("1292"))
        self.assertIsNone(view["market_movement"])
        self.assertEqual(set(view["price_gaps"]), {"1:EUR", "2:USD", "3:EUR", "cash:USD", "dividendAccruals:USD"})

    def test_stale_external_values_never_replace_newer_confirmed_values(self):
        def quote(p, d):
            return dict(price="1", date="2026-09-07", basis="old")

        def fx(c, d):
            return dict(rate="0.1", date="2026-09-07", basis="old")

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=fx, prior=DAY)
        self.assertEqual(D(view["nav"]), D("1292"))
        self.assertIsNone(view["market_movement"])

    def test_same_day_carried_venue_quotes_retain_confirmed_flex_values(self):
        # When feeds fail on DAY+1 and return carried DAY closes whose levels differ from
        # Flex marks/FX (e.g. venue bond 100.5 vs Flex 101), provisional valuation must retain
        # the confirmed Flex baseline rather than booking the venue-vs-Flex level gap as P&L.
        stale_prices = {"1": "21", "2": "49", "3": "100.5"}

        def quote(p, d):
            return dict(price=stale_prices[p["conid"]], date=str(DAY), basis="market")

        def fx(c, d):
            return dict(rate="0.85", date=str(DAY), basis="FX")

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=fx, prior=DAY)
        self.assertEqual(D(view["nav"]), D("1292"))
        self.assertEqual(D(view["nav"]) - D(view["confirmed_nav"]), D("0"))
        self.assertIsNone(view["market_movement"])
        self.assertEqual(view["market_issues"], [])
        self.assertEqual(set(view["price_gaps"]), {"1:EUR", "2:USD", "3:EUR", "cash:USD", "dividendAccruals:USD"})

    def test_one_invalid_quote_falls_back_without_blocking_others(self):
        def quote(p, d):
            return dict(price="NaN", date=str(d), basis="bad") if p["conid"] == "1" else self.quotes(p, d)

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=self.fx, prior=DAY)
        self.assertEqual(D(view["nav"]), D("1320.25"))
        self.assertIsNone(view["market_movement"])
        self.assertEqual(D(view["known_market_movement"]), D("29"))
        self.assertTrue(view["market_issues"])

    def test_accrual_only_currency_retains_its_closing_fx(self):
        root = ET.fromstring(fixture())
        r = root.find(".//InterestAccrual")
        r.set("currency", "AUD")
        r.set("startingAccrualBalance", "10")
        r.set("endingAccrualBalance", "10")
        ET.SubElement(
            root.find(".//ConversionRates"),
            "ConversionRate",
            fromCurrency="AUD",
            toCurrency="EUR",
            reportDate="20260908",
            rate="0.8",
        )
        report = parse(ET.tostring(root))
        view = account.value(report, DAY + dt.timedelta(days=1), fx=self.fx)
        self.assertEqual(D(view["nav"]), D("1302.25"))
        self.assertEqual(view["accrual_fx_dates"]["interestAccruals"]["AUD"], "2026-09-09")
        without_fx = account.value(report, DAY + dt.timedelta(days=1))
        self.assertIn("interestAccruals:AUD", without_fx["price_gaps"])

    def test_blank_closing_fx_table_uses_position_rates_proven_by_nav(self):
        # IBKR 2026-09-24: every ConversionRate was the -1 placeholder in an otherwise complete close.
        blank = fixture().replace(b'rate="0.8"', b'rate="-1"')
        report = parse(blank)
        self.assertEqual((D(report["fx"]["USD"]), report["fx_basis"]["USD"]), (D("0.8"), "position"))
        self.assertEqual(report["nav"]["total"], parse()["nav"]["total"])
        [issue] = [i for i in report["issues"] if i["code"] == "fx_rates_derived"]
        self.assertIs(issue["retryable"], False)
        self.assertIn("USD 0.8", issue["message"])
        # The adopted rates must still reconcile the reported EUR NAV.
        with self.assertRaises(account.ReportingError):
            parse(blank.replace(b'fxRateToBase="0.8"', b'fxRateToBase="0.9"'))
        # A material balance without a closing position rate stays unaccepted.
        with self.assertRaises(account.ReportingError):
            parse(blank.replace(b' fxRateToBase="0.8"', b""))

    def test_partly_invalid_closing_fx_table_is_still_rejected(self):
        root = ET.fromstring(fixture())
        ET.SubElement(
            root.find(".//ConversionRates"),
            "ConversionRate",
            fromCurrency="GBP",
            toCurrency="EUR",
            reportDate="20260908",
            rate="-1",
        )
        with self.assertRaisesRegex(account.ReportingError, "Invalid or conflicting Flex FX"):
            parse(ET.tostring(root))

    def test_venue_closed_quote_can_support_fx_movement_when_adapter_confirms_session(self):
        def quote(p, d):
            prices = {"1": "20", "2": "50", "3": "101"}
            return dict(price=prices[p["conid"]], date=str(DAY), valid_for=str(d), basis="market")

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=self.fx, prior=DAY)
        self.assertEqual(D(view["market_movement"]), D("10"))
        self.assertEqual(view["price_gaps"], [])
        self.assertEqual(view["positions"][1]["price_date"], str(DAY))

    def test_incompatible_split_quote_does_not_create_artificial_loss(self):
        def quote(p, d):
            return dict(price="1", date=str(d), basis="split", compatible=False)

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, prior=DAY)
        self.assertEqual(D(view["nav"]), D("1292"))
        self.assertIsNone(view["market_movement"])

    def test_different_endpoint_sources_do_not_become_daily_profit(self):
        def quote(p, d):
            return dict(self.quotes(p, d), basis="first" if d == DAY else "second")

        view = account.value(parse(), DAY + dt.timedelta(days=1), quote=quote, fx=self.fx, prior=DAY)
        self.assertIsNone(view["market_movement"])

    def test_revision_ignores_fetch_evidence_but_detects_economic_change(self):
        view = account.value(parse(), DAY)
        revision = account.revision(view)
        copy = deepcopy(view)
        copy.update(source="new-path.xml", sha256="new-xml-format")
        self.assertEqual(account.revision(copy), revision)
        copy["cash"][0]["settled"] = "101"
        self.assertNotEqual(account.revision(copy), revision)

    def test_revision_normalizes_numeric_format_and_coverage_order(self):
        original = account.value(parse(), DAY + dt.timedelta(days=1))
        changed = account.value(
            parse(fixture().replace(b'position="5"', b'position="5.0"')), DAY + dt.timedelta(days=1)
        )
        changed["price_gaps"].reverse()
        self.assertEqual(account.revision(original), account.revision(changed))

    def test_detail_recovery_is_visible_to_semantic_revision(self):
        root = ET.fromstring(fixture())
        s = root.find(".//FlexStatement")
        s.remove(s.find("InterestAccruals"))
        incomplete = account.value(parse(ET.tostring(root)), DAY)
        complete = account.value(parse(), DAY)
        self.assertTrue(incomplete["issues"])
        self.assertNotEqual(account.revision(incomplete), account.revision(complete))


if __name__ == "__main__":
    unittest.main()
