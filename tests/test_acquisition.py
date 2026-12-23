"""Persistent source requests recover without blocking independent reports."""

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ibkr_flex_accounting import account as ibkr_account
from ibkr_flex_accounting import reporting
from ibkr_flex_accounting import store as ibkr_store
from tests.test_account import DAY, fixture, parse

NOW = dt.datetime(2026, 9, 11, 2, 0, tzinfo=dt.UTC)
CONFIG = dict(account="TEST", query_id="123", query_name="Portfolio Accounting", anchor="2025-12-31")
ACK = b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>ref</ReferenceCode></FlexStatementResponse>"


class Acquisition(unittest.TestCase):
    def test_collect_attributes_pending_reference_failure_to_its_original_window(self):
        later = DAY + dt.timedelta(days=1)
        for archive_unavailable in (False, True):
            with self.subTest(archive_unavailable=archive_unavailable), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive = root / "raw"
                with self.assertRaisesRegex(reporting.ReportingError, "requested"):
                    reporting.acquisition(
                        CONFIG,
                        root / "daily.json",
                        archive,
                        DAY,
                        (DAY, DAY),
                        now=NOW,
                        token="test",
                        transport=lambda *args, **kwargs: ACK,
                        parser=ibkr_account.parse,
                    )
                if archive_unavailable:
                    archive.write_bytes(b"not a directory")

                def transport(action, *args, _unavailable=archive_unavailable, **kwargs):
                    if action == "GetStatement":
                        if _unavailable:
                            return fixture()
                        return b"<FlexStatementResponse><Status>Fail</Status><ErrorCode>1003</ErrorCode></FlexStatementResponse>"
                    return ACK

                _, _, findings = ibkr_store.collect(
                    ibkr_account.empty_store(),
                    CONFIG,
                    root,
                    archive,
                    later,
                    token="test",
                    now=NOW + dt.timedelta(minutes=5),
                    transport=transport,
                )
                daily = next(finding for finding in findings if finding["lane"] == "daily")
                self.assertEqual((daily["code"], daily["window"]), ("source_pending", [str(DAY), str(DAY)]))
                self.assertIn("archive" if archive_unavailable else "1003", daily["message"])

    def test_live_transport_spaces_lanes_even_after_a_failed_request(self):
        clock, starts = [0.0], []
        response = Mock()
        response.read.return_value = ACK
        context = Mock()
        context.__enter__ = Mock(return_value=response)
        context.__exit__ = Mock(return_value=False)

        def open_request(*args, **kwargs):
            if starts:
                self.assertGreaterEqual(clock[0] - starts[-1], 1.0)
            starts.append(clock[0])
            if len(starts) == 2:
                raise OSError("temporary provider outage")
            return context

        opener = Mock()
        opener.open.side_effect = open_request
        with (
            patch.object(reporting.urllib.request, "build_opener", return_value=opener),
            patch.object(reporting.time, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)),
        ):
            reporting.request("SendRequest", "fixture", "1")
            with self.assertRaises(reporting.ReportingError):
                reporting.request("GetStatement", "fixture", "reference")
            reporting.request("SendRequest", "fixture", "1")
        self.assertEqual(len(starts), 3)

    def test_damaged_history_journal_does_not_block_daily_requests(self):
        for broken in ("[]", "{", '{"pending":[]}', '{"last_acquired_at":"bad"}'):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "history.json").write_text(broken)
                transport = Mock(return_value=ACK)
                _store, acks, findings = ibkr_store.collect(
                    ibkr_account.empty_store(),
                    CONFIG,
                    root,
                    root / "raw",
                    DAY,
                    token="fixture",
                    now=NOW,
                    transport=transport,
                )
                self.assertEqual(transport.call_count, 3)
                self.assertTrue((root / "daily.json").exists())
                self.assertFalse((root / "history.json").exists())
                self.assertEqual(len(list(root.glob("history.invalid-*"))), 1)
                self.assertEqual(len(findings), 4)
                self.assertEqual(acks, [])

    def test_rejected_report_keeps_archive_and_requests_new_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            bad = fixture().replace(b'endingCash="100"', b'endingCash="101"')
            transport = Mock(side_effect=[ACK, bad, ACK])
            kwargs = dict(token="fixture", transport=transport, parser=ibkr_account.parse)
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW, **kwargs)
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(
                    CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW + dt.timedelta(seconds=61), **kwargs
                )
            self.assertNotIn("pending", json.loads(state.read_text()))
            self.assertEqual(len(list((root / "raw").glob("*.xml"))), 1)
            tomorrow = DAY + dt.timedelta(days=1)
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    tomorrow,
                    (tomorrow, tomorrow),
                    now=NOW + dt.timedelta(minutes=5),
                    **kwargs,
                )
            self.assertEqual(transport.call_count, 3)
            self.assertEqual(json.loads(state.read_text())["pending"]["start"], str(tomorrow))

    def test_period_cooldowns_are_per_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "period.json"
            state.write_text(
                json.dumps(
                    dict(
                        acquired_windows={
                            "2026-01-01/2026-09-08": NOW.isoformat(),
                            "2026-09-01/2026-09-08": NOW.isoformat(),
                        }
                    )
                )
            )
            transport = Mock(side_effect=AssertionError("Unnecessary provider request"))
            for start in ("2026-01-01", "2026-09-01", "2026-01-01"):
                parsed, _ = reporting.acquisition(
                    CONFIG,
                    state,
                    Path(tmp) / "raw",
                    DAY,
                    (start, DAY),
                    token="fixture",
                    now=NOW + dt.timedelta(hours=1),
                    transport=transport,
                    parser=ibkr_account.parse,
                )
                self.assertIsNone(parsed)
            transport.assert_not_called()

    def test_ambiguous_optional_receipt_preserves_other_receipts_and_nav(self):
        report = parse()
        report["sections"] += ["CashTransactions", "StmtFunds"]
        good = dict(
            transactionID="good", currency="EUR", dateTime="20260908;120000", amount="10", type="Dividends", isin="ONE"
        )
        bad = dict(good, transactionID="bad", isin="TWO")
        report["activity"]["CashTransactions"] = [good, bad]
        report["activity"]["StmtFunds"] = [
            dict(transactionID="bad", currency="EUR", reportDate="20260908", amount="999", levelOfDetail="Currency")
        ]
        issues = []
        result = ibkr_store.activity(dict(reports=[report]), "CashTransactions", DAY, issues=issues)
        self.assertEqual([r["transactionID"] for r in result], ["good"])
        self.assertEqual(issues[0]["isin"], "TWO")
        self.assertEqual(ibkr_account.value(report, DAY)["nav"], "1292")


if __name__ == "__main__":
    unittest.main()


class JournalLifecycle(unittest.TestCase):
    def kwargs(self, transport):
        return dict(token="fixture", transport=transport, parser=ibkr_account.parse)

    def test_dead_reference_is_abandoned_not_retried_forever(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            transport = Mock(side_effect=[ACK, b"503 <maintenance", ACK])  # the retrieval body is not XML at all
            with self.assertRaises(reporting.ReportingError):  # request placed
                reporting.acquisition(CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW, **self.kwargs(transport))
            with self.assertRaisesRegex(reporting.ReportingError, "no report yet"):  # transient: reference kept
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=2),
                    **self.kwargs(transport),
                )
            journal = json.loads(state.read_text())
            self.assertIn("pending", journal)
            journal["pending"]["attempts"] = reporting.MAX_RETRIEVAL_ATTEMPTS
            journal["pending"]["next_attempt"] = NOW.isoformat()
            state.write_text(json.dumps(journal))
            with self.assertRaisesRegex(reporting.ReportingError, "abandoned"):  # cap reached: dead reference dropped
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=40),
                    **self.kwargs(transport),
                )
            journal = json.loads(state.read_text())
            self.assertNotIn("pending", journal)
            self.assertEqual(journal["rejected"]["window"], [str(DAY), str(DAY)])
            with self.assertRaisesRegex(reporting.ReportingError, "awaits a fresh"):  # cooldown before a new request
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=41),
                    **self.kwargs(transport),
                )
            with self.assertRaisesRegex(reporting.ReportingError, "requested"):  # fresh request after the cooldown
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(hours=3),
                    **self.kwargs(transport),
                )
            self.assertEqual(transport.call_count, 3)

    def test_statement_is_polled_where_ibkr_says_and_only_there_when_safe(self):
        def ack(url):
            if url == b"lowercase":  # the other documented spelling
                return ACK.replace(
                    b"</ReferenceCode>",
                    b"</ReferenceCode><url>https://ndcdyn.interactivebrokers.com"
                    b"/AccountManagement/FlexWebService/GetStatement</url>",
                )
            return ACK.replace(b"</ReferenceCode>", b"</ReferenceCode><Url>" + url + b"</Url>")

        cases = [
            (
                b"https://gdcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement",
                "https://gdcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement",
            ),
            (b"lowercase", "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement"),
            (b"https://evil.example.com/AccountManagement/FlexWebService/GetStatement", None),
            (b"http://gdcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement", None),
            (b"https://x.interactivebrokers.com.evil.test/GetStatement", None),
        ]
        for url, expected in cases:
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = root / "daily.json"
                transport = Mock(side_effect=[ack(url), fixture()])
                with self.assertRaises(reporting.ReportingError):
                    reporting.acquisition(
                        CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW, **self.kwargs(transport)
                    )
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=2),
                    **self.kwargs(transport),
                )
                self.assertEqual(transport.call_args_list[1].kwargs.get("url"), expected)
        with patch.object(reporting.urllib.request, "build_opener") as opener, patch.object(reporting.time, "sleep"):
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = ACK
            reporting.request(
                "GetStatement", "fixture", "ref", url="https://gdcdyn.interactivebrokers.com/A/GetStatement?x=1"
            )
            sent = opener.return_value.open.call_args.args[0].full_url
            self.assertTrue(sent.startswith("https://gdcdyn.interactivebrokers.com/A/GetStatement?t=fixture"))
            reporting.request("SendRequest", "fixture", "1", url="https://gdcdyn.interactivebrokers.com/A/GetStatement")
            self.assertTrue(
                opener.return_value.open.call_args.args[0].full_url.startswith(reporting.BASE + "SendRequest?")
            )

    def test_acknowledged_window_is_not_requested_again_within_the_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            transport = Mock(side_effect=[ACK, fixture()])
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW, **self.kwargs(transport))
            parsed, journal = reporting.acquisition(
                CONFIG,
                state,
                root / "raw",
                DAY,
                (DAY, DAY),
                now=NOW + dt.timedelta(minutes=2),
                **self.kwargs(transport),
            )
            self.assertEqual(parsed["end"], str(DAY))
            reporting.acknowledge(state, journal, now=NOW + dt.timedelta(minutes=3))
            again = Mock(side_effect=AssertionError("unnecessary request"))
            parsed, _ = reporting.acquisition(
                CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW + dt.timedelta(hours=5), **self.kwargs(again)
            )
            self.assertIsNone(parsed)
            self.assertEqual(
                json.loads(state.read_text())["last_acquired_at"], (NOW + dt.timedelta(minutes=3)).isoformat()
            )

    def test_window_generated_after_its_close_is_final(self):
        accepted = parse()
        accepted["generated_at"] = (dt.datetime.combine(DAY, dt.time()) + dt.timedelta(days=1, hours=3)).isoformat()
        accepted["period"] = dict(start=str(DAY), end=str(DAY), opening="1292", closing="1292")  # complete and valid
        accepted["performance"] = {"mtm": {"rows": [], "adjustments": [], "total": {}}}
        store = ibkr_account.merge(ibkr_account.empty_store(), accepted)
        with tempfile.TemporaryDirectory() as tmp:
            transport = Mock(return_value=ACK)
            _, _acks, _findings = ibkr_store.collect(
                store, CONFIG, Path(tmp), Path(tmp) / "raw", DAY, token="fixture", now=NOW, transport=transport
            )
            requested = {c.kwargs.get("start") for c in transport.call_args_list}
            self.assertNotIn(DAY, requested)  # the daily window is final; other lanes may still request

    def test_journal_stores_the_archive_file_name_and_resolves_a_foreign_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            transport = Mock(side_effect=[ACK, fixture()])
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW, **self.kwargs(transport))
            parsed, _ = reporting.acquisition(
                CONFIG,
                state,
                root / "raw",
                DAY,
                (DAY, DAY),
                now=NOW + dt.timedelta(minutes=2),
                **self.kwargs(transport),
            )
            pending = json.loads(state.read_text())["pending"]
            self.assertNotIn("report_path", pending)
            self.assertRegex(pending["report_file"], r"^2026-09-08-ibkr-flex-[0-9a-f]{16}\.xml$")
            self.assertEqual(Path(parsed["source"]), root / "raw" / pending["report_file"])
            # The same journal written by the host that retrieved the file names it by that host's absolute path.
            journal = json.loads(state.read_text())
            journal["pending"]["report_path"] = "/srv/other-host/raw/accounts/ibkr/" + journal["pending"].pop(
                "report_file"
            )
            state.write_text(json.dumps(journal))
            silent = Mock(side_effect=AssertionError("the archived file is present; no retrieval is needed"))
            parsed, _ = reporting.acquisition(
                CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW + dt.timedelta(minutes=5), **self.kwargs(silent)
            )
            self.assertEqual(parsed["end"], str(DAY))
            pending = json.loads(state.read_text())["pending"]
            self.assertEqual(pending["report_file"], pending_name := Path(journal["pending"]["report_path"]).name)
            self.assertNotIn("report_path", pending)
            self.assertEqual(Path(parsed["source"]), root / "raw" / pending_name)

    def test_missing_archive_file_is_retrieved_again_instead_of_stalling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            transport = Mock(side_effect=[ACK, fixture()])
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW, **self.kwargs(transport))
            reporting.acquisition(
                CONFIG,
                state,
                root / "raw",
                DAY,
                (DAY, DAY),
                now=NOW + dt.timedelta(minutes=2),
                **self.kwargs(transport),
            )
            name = json.loads(state.read_text())["pending"]["report_file"]
            (root / "raw" / name).unlink()  # this host never received the file (journal synced, archive not yet)
            again = Mock(return_value=fixture())
            parsed, journal = reporting.acquisition(
                CONFIG, state, root / "raw", DAY, (DAY, DAY), now=NOW + dt.timedelta(minutes=5), **self.kwargs(again)
            )
            self.assertEqual(again.call_args_list[0].args[0], "GetStatement")
            self.assertEqual(parsed["end"], str(DAY))
            self.assertTrue((root / "raw" / name).exists())
            self.assertEqual(journal["pending"]["report_file"], name)
            self.assertLess(journal["pending"]["attempts"], reporting.MAX_RETRIEVAL_ATTEMPTS)
            reporting.acknowledge(state, journal, now=NOW + dt.timedelta(minutes=6))
            self.assertNotIn("pending", json.loads(state.read_text()))

    def test_token_error_cooldown_is_truthful_and_cleared_on_token_rotation(self):
        expired = (
            b"<FlexStatementResponse><Status>Fail</Status>"
            b"<ErrorCode>1012</ErrorCode><ErrorMessage>Token has expired.</ErrorMessage></FlexStatementResponse>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            transport = Mock(side_effect=[expired, ACK])
            with self.assertRaises(reporting.ReportingError) as first:
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW,
                    token="old-token-secret",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            self.assertFalse(first.exception.retryable)
            self.assertEqual(first.exception.code, 1012)
            journal_text = state.read_text()
            self.assertNotIn("old-token-secret", journal_text)
            self.assertIn("token_sha256", json.loads(journal_text)["rejected"])

            # Same dead token inside cooldown: no transport call and no misleading "awaits a fresh scheduled request".
            with self.assertRaises(reporting.ReportingError) as cooled:
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=15),
                    token="old-token-secret",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            self.assertFalse(cooled.exception.retryable)
            self.assertEqual(cooled.exception.code, 1012)
            self.assertNotIn("awaits a fresh", str(cooled.exception))
            self.assertEqual(transport.call_count, 1)

            # Rotated token bypasses the cooldown immediately and clears rejected once accepted.
            with self.assertRaises(reporting.ReportingError) as rotated:
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=16),
                    token="new-token-secret",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            self.assertTrue(rotated.exception.retryable)
            self.assertEqual(transport.call_count, 2)
            self.assertEqual(transport.call_args_list[1].args[1], "new-token-secret")
            journal = json.loads(state.read_text())
            self.assertIn("pending", journal)
            self.assertNotIn("rejected", journal)

    def test_refused_token_is_probed_daily_keeps_its_cause_through_a_lockout_and_recovers_on_rotation(self):
        def refusal(code, text):
            return (
                "<FlexStatementResponse><Status>Fail</Status>"
                f"<ErrorCode>{code}</ErrorCode><ErrorMessage>{text}</ErrorMessage></FlexStatementResponse>"
            ).encode()

        expired = refusal(1012, "Token has expired.")
        locked = refusal(1025, "Too many failed attempts.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transport = Mock(side_effect=[expired, locked, ACK])

            def attempt(hours, *, token="old", window=(DAY, DAY)):
                with self.assertRaises(reporting.ReportingError) as raised:
                    reporting.acquisition(
                        CONFIG,
                        root / "daily.json",
                        root / "raw",
                        DAY,
                        window,
                        now=NOW + dt.timedelta(hours=hours),
                        token=token,
                        transport=transport,
                        parser=ibkr_account.parse,
                    )
                return raised.exception

            attempt(0)
            # No hourly hammering, and a new day's window does not reopen a refused token.
            earlier = DAY - dt.timedelta(days=1)
            for error in (attempt(2), attempt(23), attempt(3, window=(earlier, earlier))):
                self.assertEqual((error.code, error.retryable), (1012, False))
            self.assertEqual(transport.call_count, 1)
            # The daily probe meets the lockout: the expiry is still the reported cause.
            error = attempt(25)
            self.assertEqual((transport.call_count, error.code), (2, 1012))
            self.assertIn("expired", str(error))
            self.assertEqual(attempt(30).code, 1012)
            self.assertTrue(attempt(31, token="new").retryable)
            self.assertEqual(transport.call_count, 3)

    def test_store_is_saved_compactly_and_reads_back_unchanged(self):
        content = dict(ibkr_account.empty_store(), superseded=[dict(b=[1, 2], a="x y")])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.json"
            ibkr_store.save(path, content)
            text = path.read_text()
        self.assertEqual(json.loads(text), content)
        self.assertEqual(text.count("\n"), 1)

    @staticmethod
    def refusal(code, text="Refused."):
        return (
            "<FlexStatementResponse><Status>Fail</Status>"
            f"<ErrorCode>{code}</ErrorCode><ErrorMessage>{text}</ErrorMessage></FlexStatementResponse>"
        ).encode()

    def collect(self, root, transport, *, hours=0, token="old"):
        config = dict(CONFIG, anchor="2025-12-31")
        return ibkr_store.collect(
            ibkr_account.empty_store(),
            config,
            root / "state",
            root / "raw",
            DAY,
            token=token,
            now=NOW + dt.timedelta(hours=hours),
            transport=transport,
        )

    def pend(self, root, *lanes, **extra):
        (root / "state").mkdir(exist_ok=True)
        (root / "raw").mkdir(exist_ok=True)
        for lane in lanes:
            pending = dict(
                scope=dict(account=CONFIG["account"], query_id=CONFIG["query_id"], query_name=CONFIG["query_name"]),
                start=str(DAY),
                end=str(DAY),
                reference="77",
                attempts=0,
                next_attempt=(NOW - dt.timedelta(minutes=1)).isoformat(),
                **extra,
            )
            (root / "state" / f"{lane}.json").write_text(json.dumps(dict(pending=pending)))

    def test_one_refusal_answers_for_every_lane(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transport = Mock(return_value=self.refusal(1012, "Token has expired."))
            _, acquired, findings = self.collect(root, transport)
            self.assertEqual((acquired, transport.call_count), ([], 1))
            self.assertGreaterEqual(len(findings), 2)
            self.assertEqual(
                {(f["code"], f["provider_code"], f["retryable"]) for f in findings}, {("source_rejected", 1012, False)}
            )
            self.assertEqual(len({f["lane"] for f in findings}), len(findings))

    def test_a_refusal_met_by_a_later_lane_stops_the_earlier_ones_next_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.pend(root, "daily", "period")
            transport = Mock(side_effect=[self.refusal(1017), self.refusal(1012, "Token has expired.")])
            self.collect(root, transport)
            self.assertEqual(transport.call_count, 2)
            _, _, findings = self.collect(root, transport, hours=1)
            self.assertEqual(transport.call_count, 2)
            self.assertEqual({f["provider_code"] for f in findings}, {1012})

    def test_lockout_of_a_replaced_token_is_short_shared_and_keeps_the_pending_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.collect(root, Mock(return_value=self.refusal(1012)))
            locked = Mock(return_value=self.refusal(1025, "Too many failed attempts."))
            _, _, findings = self.collect(root, locked, hours=1, token="new")
            self.assertEqual(locked.call_count, 1)
            self.assertEqual({(f["provider_code"], f["retryable"]) for f in findings}, {(1025, True)})
            accepted = Mock(return_value=ACK)
            self.collect(root, accepted, hours=2, token="new")
            self.assertEqual(accepted.call_count, 0)
            self.collect(root, accepted, hours=3.1, token="new")
            self.assertGreater(accepted.call_count, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.pend(root, "daily", "period")
            self.collect(root, locked)
            self.assertEqual(locked.call_count, 2)  # one retrieval, not one per lane
            journal = json.loads((root / "state" / "daily.json").read_text())
            self.assertEqual((journal["pending"]["reference"], journal["rejected"]["code"]), ("77", 1025))

    def test_an_archived_report_is_still_read_while_the_token_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.pend(root, "period", report_file="saved.xml")
            (root / "raw" / "saved.xml").write_bytes(fixture())
            transport = Mock(return_value=self.refusal(1012))
            store, acquired, _ = self.collect(root, transport)
            self.assertEqual(transport.call_count, 1)
            self.assertEqual((len(acquired), len(store["reports"])), (1, 1))

    def test_token_error_during_retrieval_rejects_immediately_and_recovers_on_rotation(self):
        expired = (
            b"<FlexStatementResponse><Status>Fail</Status>"
            b"<ErrorCode>1012</ErrorCode><ErrorMessage>Token has expired.</ErrorMessage></FlexStatementResponse>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "daily.json"
            transport = Mock(side_effect=[ACK, expired, ACK])
            with self.assertRaises(reporting.ReportingError):
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW,
                    token="old-token-secret",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            with self.assertRaises(reporting.ReportingError) as failed:
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=2),
                    token="old-token-secret",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            self.assertFalse(failed.exception.retryable)
            self.assertEqual(failed.exception.code, 1012)
            journal = json.loads(state.read_text())
            self.assertNotIn("pending", journal)
            self.assertEqual(journal["rejected"]["code"], 1012)

            with self.assertRaises(reporting.ReportingError) as rotated:
                reporting.acquisition(
                    CONFIG,
                    state,
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW + dt.timedelta(minutes=5),
                    token="new-token-secret",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            self.assertTrue(rotated.exception.retryable)
            self.assertEqual(transport.call_count, 3)
            self.assertEqual(transport.call_args_list[2].args[:2], ("SendRequest", "new-token-secret"))

    def test_unwritable_state_dir_stops_before_sending_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transport = Mock(return_value=self.refusal(1012, "Token has expired."))
            with patch.object(reporting, "atomic_write", side_effect=PermissionError("read-only state dir")):
                _, acquired, findings = self.collect(root, transport)
            self.assertEqual((acquired, transport.call_count), ([], 0))
            self.assertGreaterEqual(len(findings), 2)
            self.assertEqual({(f["code"], f["retryable"]) for f in findings}, {("source_pending", True)})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocked_dir = root / "state"
            blocked_dir.write_text("not a directory")
            transport = Mock(return_value=self.refusal(1012, "Token has expired."))
            with self.assertRaises(reporting.ReportingError) as failed:
                reporting.acquisition(
                    CONFIG,
                    blocked_dir / "daily.json",
                    root / "raw",
                    DAY,
                    (DAY, DAY),
                    now=NOW,
                    token="old",
                    transport=transport,
                    parser=ibkr_account.parse,
                )
            self.assertTrue(failed.exception.retryable)
            self.assertEqual(transport.call_count, 0)


class Backfill(unittest.TestCase):
    def accepted(self, generated, *, broker_gap=True):
        report = parse()
        report["generated_at"] = generated.isoformat()
        report["period"] = dict(
            start=str(DAY), end=str(DAY), opening="1292", closing="1292"
        )  # valid, but no MTM detail
        self.assertIsNone(report["performance"]["mtm"])
        if broker_gap:  # the section arrived but IBKR omitted its total row (the live May shape)
            for issue in report["issues"]:
                if issue.get("detail") == "mtm":
                    issue["message"] = "Missing or ambiguous broker performance total"
        return ibkr_account.merge(ibkr_account.empty_store(), report)

    def requests(self, store):
        with tempfile.TemporaryDirectory() as tmp:
            transport = Mock(return_value=ACK)
            _, _, findings = ibkr_store.collect(
                store,
                CONFIG,
                Path(tmp),
                Path(tmp) / "raw",
                DAY + dt.timedelta(days=1),
                token="fixture",
                now=NOW,
                transport=transport,
            )
        return {(c.kwargs.get("start"), c.kwargs.get("end")) for c in transport.call_args_list}, findings

    def test_detail_absent_from_a_post_close_generation_is_not_requested_again(self):
        store = self.accepted(dt.datetime.combine(DAY, dt.time()) + dt.timedelta(days=1, hours=3))
        requested, findings = self.requests(store)
        self.assertNotIn((DAY, DAY), requested)
        self.assertIn((DAY - dt.timedelta(days=1), DAY - dt.timedelta(days=1)), requested)  # the next gap, a Monday
        unavailable = [f for f in findings if f["code"] == "source_detail_unavailable"]
        self.assertEqual(len(unavailable), 1)
        self.assertFalse(unavailable[0]["retryable"])
        self.assertIn(f"{DAY}/{DAY}", unavailable[0]["message"])

    def test_section_absent_from_the_query_stays_requestable(self):
        # "Missing <Section>" means the query did not carry it, not that IBKR has no detail for the day.
        store = self.accepted(dt.datetime.combine(DAY, dt.time()) + dt.timedelta(days=1, hours=3), broker_gap=False)
        requested, findings = self.requests(store)
        self.assertIn((DAY, DAY), requested)
        self.assertEqual([f for f in findings if f["code"] == "source_detail_unavailable"], [])

    def test_detail_absent_from_an_intraday_generation_is_requested_after_the_close(self):
        store = self.accepted(dt.datetime.combine(DAY, dt.time(hour=12)))
        requested, findings = self.requests(store)
        self.assertIn((DAY, DAY), requested)
        self.assertEqual([f for f in findings if f["code"] == "source_detail_unavailable"], [])
