"""Multi-base-currency (USD, GBP, EUR) reconciliation, projection, and CLI tests."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import yaml

from ibkr_flex_accounting import ReportingError, account, cli, reporting, store


def _usd_fixture() -> bytes:
    return b"""<FlexQueryResponse queryName="Portfolio Accounting" type="AF"><FlexStatements>
<FlexStatement accountId="U9999999" fromDate="20260908" toDate="20260908" whenGenerated="20260909;070000">
<CashReport>
<CashReportCurrency currency="USD" fromDate="20260908" toDate="20260908" startingCash="200" endingCash="200" endingSettledCash="200"/>
<CashReportCurrency currency="EUR" fromDate="20260908" toDate="20260908" startingCash="100" endingCash="100" endingSettledCash="100"/>
</CashReport>
<OpenPositions>
<OpenPosition conid="10" isin="US0000000001" symbol="ACME" assetCategory="STK" currency="USD" reportDate="20260908" levelOfDetail="SUMMARY" position="10" markPrice="50" positionValue="500" costBasisMoney="450" costBasisPrice="45" fifoPnlUnrealized="50" fxRateToBase="1" multiplier="1"/>
<OpenPosition conid="20" isin="DE0000000002" symbol="EURO" assetCategory="STK" currency="EUR" reportDate="20260908" levelOfDetail="SUMMARY" position="4" markPrice="25" positionValue="100" costBasisMoney="90" costBasisPrice="22.5" fifoPnlUnrealized="10" fxRateToBase="1.2" multiplier="1"/>
</OpenPositions>
<InterestAccruals><InterestAccrual currency="USD" fromDate="20260908" toDate="20260908" startingAccrualBalance="5" interestAccrued="0" accrualReversal="0" endingAccrualBalance="5"/></InterestAccruals>
<OpenDividendAccruals><Accrual currency="EUR" isin="DE0000000002" netAmount="5"/></OpenDividendAccruals>
<EquitySummaryInBase><EquitySummary currency="USD" reportDate="20260908" cash="320" stock="620" bonds="0" interestAccruals="5" dividendAccruals="6" total="951" brokerInterestAccrualsComponent="5" bondInterestAccrualsComponent="0"/></EquitySummaryInBase>
<ConversionRates><ConversionRate reportDate="20260908" fromCurrency="EUR" toCurrency="USD" rate="1.2"/></ConversionRates>
<FxPositions>
<FxPosition fxCurrency="USD" functionalCurrency="USD" reportDate="20260908" levelOfDetail="SUMMARY" quantity="200" value="200" costBasis="-200" unrealizedPL="0"/>
<FxPosition fxCurrency="EUR" functionalCurrency="USD" reportDate="20260908" levelOfDetail="SUMMARY" quantity="100" value="120" costBasis="-110" unrealizedPL="10"/>
</FxPositions>
<FxTransactions>
<FxTransaction functionalCurrency="USD" levelOfDetail="TRANSACTION" proceeds="120" cost="-115" realizedPL="5"/>
</FxTransactions>
<ChangeInNAV currency="USD" fromDate="20260908" toDate="20260908" startingValue="940" endingValue="951" twr="1.17"
 mtm="11" mtmAtPaxos="0" realized="0" changeInUnrealized="0" costAdjustments="0" transferredPnlAdjustments="0"
 depositsWithdrawals="0" carbonCredits="0" donations="0" internalCashTransfers="0" paxosTransfers="0" excessFundSweep="0"
 assetTransfers="0" debitCardActivity="0" billPay="0" grantActivity="0" dividends="0" withholdingTax="0" withholding871m="0"
 withholdingTaxCollected="0" changeInDividendAccruals="0" changeInLiteSurchargeAccruals="0" changeInCGTWithholdingAccruals="0"
 interest="0" changeInInterestAccruals="0" changeInIncentiveCouponAccruals="0" brokerFees="0" changeInBrokerFeeAccruals="0"
 advisorFees="0" clientFees="0" otherFees="0" otherIncome="0" feesReceivables="0" commissions="0" commissionsAtPaxos="0"
 referralFee="0" commissionCreditsRedemption="0" commissionReceivables="0" forexCommissions="0" transactionTax="0"
 taxReceivables="0" salesTax="0" billableSalesTax="0" softDollars="0" netFxTrading="0" fxTranslation="0"
 linkingAdjustments="0" other="0" corporateActionProceeds="0"/>
</FlexStatement>
</FlexStatements></FlexQueryResponse>"""


def _gbp_fixture() -> bytes:
    return (
        _usd_fixture()
        .replace(b'currency="USD"', b'currency="GBP"')
        .replace(b'toCurrency="USD"', b'toCurrency="GBP"')
        .replace(b'fxCurrency="USD"', b'fxCurrency="GBP"')
        .replace(b'functionalCurrency="USD"', b'functionalCurrency="GBP"')
    )


class MultiCurrency(unittest.TestCase):
    def test_usd_base_currency_inferred_and_provisional_projection(self):
        parsed = account.parse(
            _usd_fixture(),
            account="U9999999",
            query_name="Portfolio Accounting",
            source="usd.xml",
        )
        self.assertEqual(parsed["base_currency"], "USD")
        self.assertEqual(D(parsed["nav"]["total"]), D("951"))
        self.assertIn("broker_fx_balances", parsed["controls"])
        self.assertIn("broker_nav_bridge", parsed["controls"])
        self.assertIn("broker_fx_realized", parsed["controls"])

        close_view = account.value(parsed, dt.date(2026, 9, 8))
        self.assertEqual(close_view["base_currency"], "USD")
        self.assertEqual(D(close_view["nav"]), D("951"))
        self.assertEqual(close_view["accrual_fx_dates"]["interestAccruals"], {"USD": "2026-09-08"})

        # Provisional D+1 projection exercises non-EUR base_ccy fast path and foreign FX movement.
        day1 = dt.date(2026, 9, 8)
        day2 = dt.date(2026, 9, 9)

        def quote(pos, on):
            prices = {
                ("10", day1): "50",
                ("10", day2): "52",  # +20 USD on 10 shares
                ("20", day1): "25",
                ("20", day2): "26",  # 4 * 26 * 1.25 = 130 USD (was 120)
            }
            return dict(price=prices[(pos["conid"], on)], date=str(on), basis="venue")

        def fx(ccy, on):
            rates = {("EUR", day1): "1.2", ("EUR", day2): "1.25"}
            return dict(rate=rates[(ccy, on)], date=str(on), basis="eod-fx")

        prov = account.value(parsed, day2, quote=quote, fx=fx, prior=day1)
        self.assertEqual(prov["basis"], "market_estimate")
        self.assertEqual(prov["base_currency"], "USD")
        # Positions: 520 + 130 = 650; Cash: 200 + 125 = 325; Accruals: 5 + 6.25 = 11.25 -> 986.25
        self.assertEqual(D(prov["nav"]), D("986.25"))
        self.assertEqual(D(prov["account_market_movement"]), D("35.25"))
        self.assertEqual(prov["accrual_fx_dates"]["interestAccruals"], {"USD": "2026-09-09"})
        self.assertEqual(prov["accrual_fx_dates"]["dividendAccruals"], {"EUR": "2026-09-09"})
        self.assertEqual(prov["price_gaps"], [])

    def test_gbp_base_currency_inferred_and_revision_differs_from_usd(self):
        usd = account.parse(_usd_fixture(), account="U9999999", query_name="Portfolio Accounting", source="usd.xml")
        gbp = account.parse(_gbp_fixture(), account="U9999999", query_name="Portfolio Accounting", source="gbp.xml")
        self.assertEqual(gbp["base_currency"], "GBP")
        self.assertEqual(D(gbp["nav"]["total"]), D("951"))
        self.assertNotEqual(
            account.revision(account.value(usd, dt.date(2026, 9, 8))),
            account.revision(account.value(gbp, dt.date(2026, 9, 8))),
        )

    def test_merge_rejects_mixed_base_currencies(self):
        usd = account.parse(_usd_fixture(), account="U9999999", query_name="Portfolio Accounting", source="usd.xml")
        gbp = account.parse(_gbp_fixture(), account="U9999999", query_name="Portfolio Accounting", source="gbp.xml")
        s = account.merge(account.empty_store(), usd)
        with self.assertRaisesRegex(ReportingError, "mix base currencies"):
            account.merge(s, gbp)

    def test_derived_fx_table_works_for_non_eur_base(self):
        derived_xml = _usd_fixture().replace(
            b'<ConversionRate reportDate="20260908" fromCurrency="EUR" toCurrency="USD" rate="1.2"/>',
            b'<ConversionRate reportDate="20260908" fromCurrency="EUR" toCurrency="USD" rate="-1"/>',
        )
        parsed = account.parse(
            derived_xml, account="U9999999", query_name="Portfolio Accounting", source="usd-derived.xml"
        )
        self.assertEqual(parsed["base_currency"], "USD")
        self.assertEqual(parsed["fx_basis"]["EUR"], "position")
        self.assertTrue(any(i["code"] == "fx_rates_derived" and "USD NAV" in i["message"] for i in parsed["issues"]))

    def test_explicit_base_currency_rejects_mismatch(self):
        # Mutant proof: enforcing EUR on a USD statement must fail closed.
        with self.assertRaisesRegex(ReportingError, "non-EUR NAV row"):
            account.parse(
                _usd_fixture(),
                account="U9999999",
                query_name="Portfolio Accounting",
                source="usd.xml",
                base_currency="EUR",
            )

    def test_mismatched_fx_functional_currency_fails_closed(self):
        broken = _usd_fixture().replace(b'functionalCurrency="USD"', b'functionalCurrency="EUR"', 1)
        with self.assertRaisesRegex(ReportingError, "Forex Balances identity/detail differs"):
            account.parse(
                broken,
                account="U9999999",
                query_name="Portfolio Accounting",
                source="broken.xml",
            )

    def test_request_rejects_half_specified_window(self):
        with self.assertRaisesRegex(ReportingError, "Both start and end dates"):
            reporting.request("SendRequest", "test", "123", start=dt.date(2026, 9, 8))


class ConfigAndCLI(unittest.TestCase):
    def test_configuration_env_overrides_and_bootstrap_forwarding(self):
        raw = _usd_fixture()
        digest = hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive"
            archive.mkdir()
            (archive / f"2026-09-08-ibkr-flex-{digest[:16]}.xml").write_bytes(raw)
            cfg_path = root / "ibkr-flex.yaml"
            cfg_path.write_text(
                yaml.safe_dump({"account": "WRONG", "query_id": "1", "query_name": "Portfolio Accounting"})
            )
            with patch.dict(
                os.environ,
                {"IBKR_FLEX_ACCOUNT": "U9999999", "IBKR_FLEX_BASE_CURRENCY": "EUR"},
                clear=False,
            ):
                cfg = store.configuration(cfg_path)
            self.assertEqual(cfg["account"], "U9999999")
            self.assertEqual(cfg["base_currency"], "EUR")
            # Enforcing EUR via config rejects the USD XML during bootstrap.
            loaded, rejected = store.bootstrap(archive, cfg)
            self.assertEqual(loaded["reports"], [])
            self.assertEqual(len(rejected), 1)
            self.assertIn("non-EUR", rejected[0]["message"])

    def test_bootstrap_collect_inspect_and_prune_roundtrip(self):
        raw = _usd_fixture()
        digest = hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive"
            state_dir = root / "state"
            archive.mkdir()
            (archive / f"2026-09-08-ibkr-flex-{digest[:16]}.xml").write_bytes(raw)
            cfg_path = root / "ibkr-flex.yaml"
            cfg_path.write_text(
                yaml.safe_dump(
                    {
                        "account": "U9999999",
                        "query_id": "123456",
                        "query_name": "Portfolio Accounting",
                        "anchor": "2025-12-31",
                    }
                )
            )
            store_path = root / "store.json"
            self.assertEqual(
                cli.main(
                    [
                        "bootstrap",
                        "--archive",
                        str(archive),
                        "--config",
                        str(cfg_path),
                        "--output",
                        str(store_path),
                        "--compact",
                    ]
                ),
                0,
            )
            loaded = account.load(store_path)
            self.assertEqual(len(loaded["reports"]), 1)
            self.assertEqual(loaded["reports"][0]["base_currency"], "USD")

            # Collect with unset token reports source_token_unavailable cleanly without touching reports.
            buf = io.StringIO()
            with (
                patch.dict(os.environ, {"IBKR_FLEX_TOKEN": ""}, clear=False),
                patch("sys.stdout", buf),
            ):
                rc = cli.main(
                    [
                        "collect",
                        "--archive",
                        str(archive),
                        "--config",
                        str(cfg_path),
                        "--state-dir",
                        str(state_dir),
                        "--store",
                        str(store_path),
                        "--as-of",
                        "2026-09-08",
                    ]
                )
            self.assertEqual(rc, 0)
            col_out = json.loads(buf.getvalue())
            self.assertEqual(col_out["reports"], 1)
            self.assertEqual(col_out["findings"][0]["code"], "source_token_unavailable")

            self.assertEqual(cli.main(["inspect", "--store", str(store_path), "--as-of", "2026-09-08"]), 0)
            self.assertEqual(cli.main(["prune", "--archive", str(archive), "--store", str(store_path)]), 0)
            self.assertTrue((archive / f"2026-09-08-ibkr-flex-{digest[:16]}.xml").exists())
            self.assertEqual(json.loads(store_path.read_text())["schema_version"], 1)
