"""Complete reporting windows and stable posting identities survive corrections."""

import datetime as dt
import hashlib
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ibkr_flex_accounting import store as ibkr_store
from tests.test_account import DAY, fixture, parse

CONFIG = dict(account="TEST", query_name="Portfolio Accounting")


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


class Bootstrap(unittest.TestCase):
    def test_superseded_generation_is_recorded_and_skipped_unread(self):
        older = fixture()
        newer = fixture().replace(b'whenGenerated="20260909;070000"', b'whenGenerated="20260909;080000"')
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            for payload in (older, newer):  # archive names carry the first 16 hex digits of the digest
                (archive / f"2026-09-08-ibkr-flex-{sha(payload)[:16]}.xml").write_bytes(payload)
            store, rejected = ibkr_store.bootstrap(archive, CONFIG)
            self.assertEqual(rejected, [])
            self.assertEqual([r["sha256"] for r in store["reports"]], [sha(newer)])
            self.assertEqual(store["superseded"], [sha(older)])
            self.assertEqual(ibkr_store.known_shas(store), {sha(older), sha(newer)})
            with patch.object(Path, "read_bytes", side_effect=AssertionError("known archive file was read")):
                again, rejected = ibkr_store.bootstrap(archive, CONFIG, known=ibkr_store.known_shas(store))
            self.assertEqual((again["reports"], again.get("superseded", []), rejected), ([], [], []))

    def test_rejected_newer_generation_never_retires_or_prunes_the_valid_older_one(self):
        older = fixture()
        newer = fixture().replace(b'whenGenerated="20260909;070000"', b'whenGenerated="20260909;080000"')
        # The accepted store already holds a rolling window closed by the same generation as
        # `newer` but with a different NAV, so merging `newer` is rejected.
        conflict = parse(newer)
        conflict.update(start="2026-09-01", sha256="c" * 64, source="rolling.xml")
        conflict["nav"] = {k: str(float(v) + 1) for k, v in conflict["nav"].items()}
        accepted = dict(schema_version=conflict["schema_version"], reports=[conflict])
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            for payload in (older, newer):
                (archive / f"2026-09-08-ibkr-flex-{sha(payload)[:16]}.xml").write_bytes(payload)
            _, rejected = ibkr_store.bootstrap(archive, CONFIG, known=ibkr_store.known_shas(accepted), into=accepted)
            self.assertEqual([r["source"] for r in rejected], [f"2026-09-08-ibkr-flex-{sha(newer)[:16]}.xml"])
            self.assertFalse(rejected[0]["retryable"])
            self.assertIn(sha(older), {r["sha256"] for r in accepted["reports"]})
            self.assertNotIn(sha(older), accepted.get("superseded", []))
            self.assertEqual(ibkr_store.prune_superseded(archive, accepted), [])
            self.assertTrue((archive / f"2026-09-08-ibkr-flex-{sha(older)[:16]}.xml").exists())

    def test_unconventional_name_is_decided_by_its_content_digest(self):
        payload = fixture()
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            (archive / "2026-09-08-ibkr-flex-manual-export.xml").write_bytes(payload)
            reads = []
            original = Path.read_bytes
            with patch.object(Path, "read_bytes", lambda self: reads.append(self.name) or original(self)):
                store, rejected = ibkr_store.bootstrap(archive, CONFIG, known={sha(payload)})
            self.assertEqual(reads, ["2026-09-08-ibkr-flex-manual-export.xml"])
            self.assertEqual((store["reports"], rejected), ([], []))
            store, rejected = ibkr_store.bootstrap(archive, CONFIG)
            self.assertEqual([r["end"] for r in store["reports"]], [str(DAY)])

    def test_window_comes_from_the_statement_and_bad_files_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            (archive / "2026-09-08-ibkr-flex-0000000000000000.xml").write_bytes(b"<broken")
            (archive / "2026-09-08-ibkr-flex-1111111111111111.xml").write_bytes(fixture())
            store, rejected = ibkr_store.bootstrap(archive, CONFIG)
            self.assertEqual([(r["start"], r["end"]) for r in store["reports"]], [(str(DAY), str(DAY))])
            self.assertEqual(
                [(r["code"], r["source"]) for r in rejected],
                [("source_rejected", "2026-09-08-ibkr-flex-0000000000000000.xml")],
            )


class Collect(unittest.TestCase):
    def test_missing_token_is_a_credential_finding_and_touches_no_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ibkr_store.account.empty_store()
            same, acks, findings = ibkr_store.collect(
                store,
                dict(CONFIG, query_id="1"),
                Path(tmp),
                Path(tmp) / "raw",
                DAY,
                token="",
                transport=lambda *a, **k: self.fail("no request without a token"),
            )
            self.assertIs(same, store)
            self.assertEqual((acks, [f["code"] for f in findings]), ([], ["source_token_unavailable"]))
            self.assertEqual(list(Path(tmp).iterdir()), [])


class Prune(unittest.TestCase):
    """Superseded periods may go; daily originals remain immutable evidence."""

    def period_xml(self, start, end, generation="20260909;070000"):
        return (
            f'<FlexQueryResponse type="AF" queryName="Portfolio Accounting"><FlexStatements>'
            f'<FlexStatement accountId="TEST" fromDate="{start}" toDate="{end}" '
            f'whenGenerated="{generation}"/></FlexStatements></FlexQueryResponse>'
        ).encode()

    def period(self, start, end, generated, payload):
        report = parse()
        report.update(
            start=start,
            end=end,
            generated_at=generated,
            source=f"{end}-{generated}",
            sha256=sha(payload),
            sections=["CashTransactions", "StmtFunds"],
        )
        return report

    def test_superseded_daily_survives_while_covered_period_is_pruned_with_evidence(self):
        older, newer = (
            fixture(),
            fixture().replace(b'whenGenerated="20260909;070000"', b'whenGenerated="20260909;080000"'),
        )
        covered_payload = self.period_xml("2026-09-01", "2026-09-07")
        covering_payload = self.period_xml("2026-09-01", "2026-09-08")
        edited = b"<covered/> edited"
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            for payload in (older, newer, covered_payload, covering_payload):
                (archive / f"2026-09-08-ibkr-flex-{sha(payload)[:16]}.xml").write_bytes(payload)
            store, _ = ibkr_store.bootstrap(archive, CONFIG)  # accepts newer, records older as superseded
            covered = self.period("2026-09-01", "2026-09-07", "2026-09-08T00:00:00+00:00", covered_payload)
            covering = self.period("2026-09-01", "2026-09-08", "2026-09-09T00:00:00+00:00", covering_payload)
            store["reports"] += [covered, covering]
            # The covering window's file is absent at first: the covered file must stay as the only evidence.
            (archive / f"2026-09-08-ibkr-flex-{sha(covering_payload)[:16]}.xml").unlink()
            removed = ibkr_store.prune_superseded(archive, store)
            self.assertEqual(removed, [])
            self.assertEqual((archive / f"2026-09-08-ibkr-flex-{sha(older)[:16]}.xml").read_bytes(), older)
            self.assertTrue((archive / f"2026-09-08-ibkr-flex-{sha(covered_payload)[:16]}.xml").exists())
            (archive / f"2026-09-08-ibkr-flex-{sha(covering_payload)[:16]}.xml").write_bytes(covering_payload)
            removed = ibkr_store.prune_superseded(archive, store)
            self.assertEqual(removed, [f"2026-09-08-ibkr-flex-{sha(covered_payload)[:16]}.xml"])
            remaining = sorted(p.name for p in archive.glob("*.xml"))
            self.assertEqual(
                remaining,
                sorted(
                    [
                        f"2026-09-08-ibkr-flex-{sha(older)[:16]}.xml",
                        f"2026-09-08-ibkr-flex-{sha(newer)[:16]}.xml",
                        f"2026-09-08-ibkr-flex-{sha(covering_payload)[:16]}.xml",
                    ]
                ),
            )
            self.assertEqual(ibkr_store.prune_superseded(archive, store), [])  # idempotent
            # A file whose bytes no longer hash to the recorded content is left for review.
            (archive / f"2026-09-08-ibkr-flex-{sha(older)[:16]}.xml").write_bytes(edited)
            self.assertEqual(ibkr_store.prune_superseded(archive, store), [])
            self.assertTrue((archive / f"2026-09-08-ibkr-flex-{sha(older)[:16]}.xml").exists())

    def test_superseded_period_generation_retains_supported_cleanup(self):
        older = self.period_xml("2026-09-01", "2026-09-08")
        newer = self.period_xml("2026-09-01", "2026-09-08", "20260909;080000")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            paths = {sha(p): archive / f"2026-09-08-ibkr-flex-{sha(p)[:16]}.xml" for p in (older, newer)}
            for payload in (older, newer):
                paths[sha(payload)].write_bytes(payload)
            store = dict(
                reports=[self.period("2026-09-01", "2026-09-08", "2026-09-09T08:00:00+00:00", newer)],
                superseded=[sha(older)],
            )
            self.assertEqual(ibkr_store.prune_superseded(archive, store), [paths[sha(older)].name])
            self.assertEqual(paths[sha(newer)].read_bytes(), newer)
            self.assertEqual(ibkr_store.prune_superseded(archive, store), [])

    def test_unclassifiable_and_daily_originals_survive_hash_only_legacy_supersession(self):
        daily = self.period_xml("2026-09-08", "2026-09-08")
        period = self.period_xml("2026-09-01", "2026-09-08")
        samples = [
            daily,
            b"<broken",
            b"<covered/>",
            period.replace(b'fromDate="2026-09-01"', b'fromDate="missing"'),
            period.replace(b'fromDate="2026-09-01"', b'fromDate="2026-09-09"'),
            period.replace(b'fromDate="2026-09-01"', b""),
            period.replace(
                b"</FlexStatements>", b'<FlexStatement fromDate="2026-08-01" toDate="2026-08-31"/></FlexStatements>'
            ),
            b"<!DOCTYPE FlexQueryResponse []>" + period,
            period.replace(b'type="AF"', b'type="UNKNOWN"'),
        ]
        for payload in samples:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp)
                path = archive / f"2026-09-08-ibkr-flex-{sha(payload)[:16]}.xml"
                path.write_bytes(payload)
                store = dict(reports=[], superseded=[sha(payload)])
                self.assertEqual(ibkr_store.prune_superseded(archive, store), [])
                self.assertEqual(path.read_bytes(), payload)
                self.assertEqual(ibkr_store.prune_superseded(archive, store), [])

    def test_daily_original_survives_inconsistent_period_metadata(self):
        daily = self.period_xml("2026-09-08", "2026-09-08")
        newer = self.period_xml("2026-09-01", "2026-09-08")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            old_path = archive / f"2026-09-08-ibkr-flex-{sha(daily)[:16]}.xml"
            new_path = archive / f"2026-09-08-ibkr-flex-{sha(newer)[:16]}.xml"
            old_path.write_bytes(daily)
            new_path.write_bytes(newer)
            store = dict(
                reports=[
                    self.period("2026-09-01", "2026-09-07", "2026-09-08T00:00:00+00:00", daily),
                    self.period("2026-09-01", "2026-09-08", "2026-09-09T00:00:00+00:00", newer),
                ]
            )
            self.assertEqual(ibkr_store.prune_superseded(archive, store), [])
            self.assertEqual(old_path.read_bytes(), daily)

    def test_corrupt_covering_original_cannot_authorize_deleting_valid_period(self):
        covered = self.period_xml("2026-09-01", "2026-09-07")
        covering = self.period_xml("2026-09-01", "2026-09-08")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            path = archive / f"2026-09-08-ibkr-flex-{sha(covered)[:16]}.xml"
            path.write_bytes(covered)
            (archive / f"2026-09-08-ibkr-flex-{sha(covering)[:16]}.xml").write_bytes(b"wrong original bytes")
            store = dict(
                reports=[
                    self.period("2026-09-01", "2026-09-07", "2026-09-08T00:00:00+00:00", covered),
                    self.period("2026-09-01", "2026-09-08", "2026-09-09T00:00:00+00:00", covering),
                ]
            )
            self.assertEqual(ibkr_store.prune_superseded(archive, store), [])
            self.assertEqual(path.read_bytes(), covered)

    def test_an_incomplete_covering_file_cannot_replace_missing_complete_evidence(self):
        old = self.period_xml("2026-09-01", "2026-09-07")
        complete = self.period_xml("2026-09-01", "2026-09-08")
        partial = self.period_xml("2026-09-01", "2026-09-09")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            old_path = archive / f"2026-09-08-ibkr-flex-{sha(old)[:16]}.xml"
            old_path.write_bytes(old)
            (archive / f"2026-09-09-ibkr-flex-{sha(partial)[:16]}.xml").write_bytes(partial)
            covered = self.period("2026-09-01", "2026-09-07", "2026-09-08T00:00:00+00:00", old)
            covering = self.period("2026-09-01", "2026-09-08", "2026-09-09T00:00:00+00:00", complete)
            incomplete = self.period("2026-09-01", "2026-09-09", "2026-09-10T00:00:00+00:00", partial)
            incomplete["sections"] = ["CashTransactions"]
            self.assertEqual(ibkr_store.prune_superseded(archive, dict(reports=[covered, covering, incomplete])), [])
            self.assertEqual(old_path.read_bytes(), old)


def window(day, generation, rows):
    report = parse()
    report.update(
        start=day, end=day, generated_at=generation, source=generation, sections=["CashTransactions", "StmtFunds"]
    )
    report["activity"]["CashTransactions"] = deepcopy(rows)
    return report


class ActivityCorrections(unittest.TestCase):
    def test_date_move_then_cancellation_does_not_resurrect_older_posting(self):
        first = dict(
            transactionID="posting-A", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10"
        )
        moved = dict(first, dateTime="20260909;120000")
        reports = [
            window("2026-09-08", "1", [first]),
            window("2026-09-09", "2", [moved]),
            window("2026-09-09", "3", []),
        ]
        self.assertEqual(ibkr_store.activity(dict(reports=reports), "CashTransactions", "2026-09-09"), [])
        self.assertEqual(len(ibkr_store.activity(dict(reports=reports[:2]), "CashTransactions", "2026-09-09")), 1)

    def test_identical_posting_is_idempotent_and_conflict_is_visible(self):
        row = dict(transactionID="A", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        report = window("2026-09-08", "1", [row, dict(row)])
        self.assertEqual(len(ibkr_store.activity(dict(reports=[report]), "CashTransactions", DAY)), 1)
        report["activity"]["CashTransactions"][1]["amount"] = "20"
        with self.assertRaisesRegex(ValueError, "Conflicting activity"):
            ibkr_store.activity(dict(reports=[report]), "CashTransactions", DAY)

    def test_interest_lines_sharing_one_transaction_id_are_distinct_postings(self):
        lines = [
            dict(transactionID="B", dateTime="20260908", currency="USD", type=kind, description=text, amount=amount)
            for kind, text, amount in (
                ("Broker Interest Paid", "USD BORROW FEES FOR AUG-2026", "-2.5"),
                ("Broker Interest Received", "USD SYEP INTEREST FOR AUG-2026", "0.2"),
                ("Broker Interest Received", "USD SHORT CREDIT INTEREST FOR AUG-2026", "22"),
            )
        ]
        report = window("2026-09-08", "1", lines)
        report["activity"]["StmtFunds"] = [
            dict(
                transactionID="B",
                currency="USD",
                amount=line["amount"],
                reportDate="20260908",
                levelOfDetail="Currency",
            )
            for line in lines
        ]
        result = ibkr_store.activity(dict(reports=[report]), "CashTransactions", DAY)
        self.assertEqual(sorted(r["amount"] for r in result), ["-2.5", "0.2", "22"])
        corrected = window("2026-09-08", "2", [lines[0], lines[1], dict(lines[2], amount="23")])
        result = ibkr_store.activity(dict(reports=[report, corrected]), "CashTransactions", DAY)
        self.assertEqual(sorted(r["amount"] for r in result), ["-2.5", "0.2", "23"])

    def test_value_date_before_window_uses_statement_of_funds_posting_date(self):
        row = dict(transactionID="A", dateTime="20260907;120000", currency="USD", type="Withholding Tax", amount="-2")
        report = window("2026-09-08", "1", [row])
        report["activity"]["StmtFunds"] = [
            dict(transactionID="A", currency="USD", amount="-2", reportDate="20260908", levelOfDetail="Currency")
        ]
        result = ibkr_store.activity(dict(reports=[report]), "CashTransactions", DAY)
        self.assertEqual(result[0]["posting_date"], "2026-09-08")
        self.assertEqual(result[0]["dateTime"], "20260907;120000")

    def test_restated_nav_invalidates_old_period_result(self):
        report = parse()
        report["period"] = dict(
            start=str(DAY), end=str(DAY), opening="1000", closing="1292", pnl="292", twr=".292", funding="0"
        )
        later = deepcopy(report)
        later.update(start="2026-09-01", generated_at="9999", period=None)
        later["nav_history"][str(DAY)]["total"] = "1312"
        self.assertEqual(ibkr_store.periods(dict(reports=[report, later]), DAY), [])
        self.assertEqual(
            ibkr_store.missing_performance_day(
                dict(reports=[report, later]), dict(anchor=str(DAY)), DAY + dt.timedelta(days=1)
            ),
            str(DAY),
        )

    def test_performance_backfill_stops_after_the_required_closes_are_present(self):
        report = parse()
        report["period"] = dict(start=str(DAY), end=str(DAY), opening="1000", closing="1292")
        report["performance"] = {"mtm": {"rows": []}}
        self.assertIsNone(
            ibkr_store.missing_performance_day(
                dict(reports=[report]), dict(anchor=str(DAY)), DAY + dt.timedelta(days=1)
            )
        )

    def test_optional_bad_income_does_not_block_valid_account_or_other_receipts(self):
        report = parse()
        report["sections"].extend(["CashTransactions", "ChangeInDividendAccruals", "StmtFunds"])
        entitlement = dict(
            isin="STOCK1",
            currency="EUR",
            exDate="20260901",
            payDate="20260908",
            grossRate="2",
            grossAmount="10",
            netAmount="10",
            date="20260908",
        )
        report["activity"]["ChangeInDividendAccruals"] = [
            entitlement,
            dict(entitlement, isin="BAD", grossRate="invalid"),
        ]
        report["activity"]["CashTransactions"] = [
            dict(
                transactionID="A",
                isin="STOCK1",
                currency="EUR",
                dateTime="20260908;120000",
                type="Dividends",
                amount="10",
            ),
            dict(transactionID="B", currency="EUR", dateTime="invalid", type="Broker Interest Paid", amount="bad"),
        ]
        facts = ibkr_store.income_facts(dict(reports=[report]), DAY)
        self.assertEqual(len(facts["income_receipts"]), 1)
        self.assertEqual(facts["income_receipts"][0]["amount_local"], 10)
        self.assertEqual([i["isin"] for i in facts["issues"]], ["BAD"])

    def test_accrual_reversal_at_payment_is_not_an_entitlement(self):
        # IBKR 2026 archive: "Po" posts the accrual, "Re" reverses it on the pay date.
        report = parse()
        report["sections"].extend(["ChangeInDividendAccruals"])
        posted = dict(
            isin="STOCK1",
            currency="EUR",
            exDate="20260901",
            payDate="20260908",
            code="Po",
            grossRate="2",
            grossAmount="10",
            netAmount="7",
            date="20260908",
        )
        reversed_ = dict(posted, code="ADR;Re", grossAmount="-10", netAmount="-7", date="20260908")
        report["activity"]["ChangeInDividendAccruals"] = [posted, reversed_]
        facts = ibkr_store.income_facts(dict(reports=[report]), DAY)
        self.assertEqual([(e["gross_local"], e["net_local"]) for e in facts["income_entitlements"]], [(10.0, 7.0)])

    def test_valid_posting_date_does_not_hide_invalid_income_value_date(self):
        row = dict(transactionID="A", isin="STOCK1", currency="EUR", dateTime="invalid", type="Dividends", amount="10")
        report = window(str(DAY), "1", [row])
        report["activity"]["StmtFunds"] = [
            dict(transactionID="A", currency="EUR", amount="10", reportDate="20260908", levelOfDetail="Currency")
        ]
        facts = ibkr_store.income_facts(dict(reports=[report]), DAY)
        self.assertEqual(facts["income_receipts"], [])
        self.assertEqual(len(facts["issues"]), 1)
        self.assertEqual(facts["issues"][0]["isin"], "STOCK1")


class ResolvedCache(unittest.TestCase):
    def test_same_identity_store_with_different_rows_is_not_served_stale(self):
        row = dict(transactionID="p", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        first = dict(reports=[window("2026-09-08", "1", [row])])
        self.assertEqual(len(ibkr_store.activity(first, "CashTransactions", "2026-09-08")), 1)
        del first  # a transient store may hand its address to the next one
        second = dict(reports=[window("2026-09-08", "1", [])])  # same sha/generation/window, no rows
        self.assertEqual(ibkr_store.activity(second, "CashTransactions", "2026-09-08"), [])

    def test_in_place_merge_invalidates_resolved_activity(self):
        from ibkr_flex_accounting import account as ibkr_account

        row = dict(transactionID="p", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        store = ibkr_account.empty_store()
        ibkr_account.merge(store, window("2026-09-08", "1", []), in_place=True)
        self.assertEqual(ibkr_store.activity(store, "CashTransactions", "2026-09-08"), [])
        corrected = window("2026-09-08", "2", [row])
        corrected["sha256"] = "corrected"
        ibkr_account.merge(store, corrected, in_place=True)
        self.assertEqual(len(ibkr_store.activity(store, "CashTransactions", "2026-09-08")), 1)


class Compaction(unittest.TestCase):
    def test_superseded_period_windows_lose_payload_but_not_postings(self):
        row = dict(transactionID="p", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        older = window("2026-09-08", "1", [row])
        older.update(start="2026-09-01", performance={"mtm": {"rows": []}})
        newer = window("2026-09-09", "2", [row])
        newer.update(start="2026-09-01", performance={"mtm": {"rows": []}})
        daily = window("2026-09-09", "3", [])
        daily.update(performance={"mtm": {"rows": []}})
        store = dict(reports=[older, newer, daily])
        before = ibkr_store.activity(store, "CashTransactions", "2026-09-09")
        ibkr_store.compact(store)
        self.assertTrue(older.get("compacted"))
        self.assertEqual(older["activity"], {})
        self.assertFalse(newer.get("compacted"))
        self.assertFalse(daily.get("compacted"))
        self.assertEqual(ibkr_store.activity(store, "CashTransactions", "2026-09-09"), before)

    def test_newest_generation_keeps_its_payload_even_without_performance_detail(self):
        """Ownership follows the newest generation; stripping it would lose every posting in its range."""
        row = dict(transactionID="p", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        complete = window("2026-09-09", "1", [row])
        complete.update(start="2026-09-01", performance={"mtm": {"rows": []}})
        later = window("2026-09-10", "2", [row])
        later.update(start="2026-09-01", performance={})  # closing NAV arrived before MTM detail
        later["dividend_inventory"] = [dict(isin="STOCK1")]
        store = dict(reports=[complete, later])
        before = ibkr_store.activity(store, "CashTransactions", "2026-09-10")
        self.assertEqual(len(before), 1)
        ibkr_store.compact(store)
        self.assertFalse(later.get("compacted"))
        self.assertEqual(len(later["activity"]["CashTransactions"]), 1)
        self.assertTrue(complete.get("compacted"))
        self.assertEqual(complete["activity"], {})
        self.assertEqual(later["dividend_inventory"], [dict(isin="STOCK1")], "inventory is never stripped")
        self.assertEqual(ibkr_store.activity(store, "CashTransactions", "2026-09-10"), before)

    def test_newer_generation_with_a_shorter_window_does_not_supersede_the_longer_one(self):
        row = dict(transactionID="p", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        longer = window("2026-09-10", "1", [row])
        longer.update(start="2026-09-01", performance={"mtm": {"rows": []}})
        shorter = window("2026-09-09", "2", [])
        shorter.update(start="2026-09-01", performance={"mtm": {"rows": []}})
        store = dict(reports=[longer, shorter])
        before = ibkr_store.activity(
            store, "CashTransactions", "2026-09-10"
        )  # the newer generation owns the 8th and reports nothing there
        ibkr_store.compact(store)
        self.assertFalse(longer.get("compacted"), "the 10th is covered by no newer generation")
        self.assertFalse(shorter.get("compacted"), "the newest generation is never stripped")
        self.assertEqual(ibkr_store.activity(store, "CashTransactions", "2026-09-10"), before)

    def test_newer_generation_missing_a_section_does_not_supersede_the_section_owner(self):
        """Ownership is per section: a sparse newer window leaves the older one owning what it lacks."""
        row = dict(transactionID="p", dateTime="20260908;120000", currency="USD", type="Dividends", amount="10")
        older = window("2026-09-09", "1", [row])
        older.update(start="2026-09-01", performance={"mtm": {"rows": []}})
        sparse = window("2026-09-10", "2", [])
        sparse.update(start="2026-09-01", performance={"mtm": {"rows": []}}, sections=["Trades"])
        store = dict(reports=[older, sparse])
        before = ibkr_store.activity(store, "CashTransactions", "2026-09-10")
        self.assertEqual(len(before), 1)
        ibkr_store.compact(store)
        self.assertFalse(older.get("compacted"))
        self.assertEqual(ibkr_store.activity(store, "CashTransactions", "2026-09-10"), before)

    def test_settled_unmatched_pil_income_is_marked_non_retryable(self):
        from datetime import date

        pil_old = dict(
            transactionID="pil-1",
            isin="US0000000002",
            currency="USD",
            dateTime="20261001;120000",
            reportDate="20261002",
            type="Payment In Lieu Of Dividends",
            amount="25.00",
        )
        pil_recent = dict(
            transactionID="pil-2",
            isin="US0000000001",
            currency="USD",
            dateTime="20261119;202000",
            reportDate="20261119",
            type="Payment In Lieu Of Dividends",
            amount="10.00",
        )
        rep = window("2026-11-20", "1", [pil_old, pil_recent])
        rep.update(start="2026-01-01", sections=["CashTransactions", "ChangeInDividendAccruals"])
        rep["activity"]["ChangeInDividendAccruals"] = []
        facts = ibkr_store.income_facts(dict(reports=[rep]), date(2026, 11, 20))
        by_isin = {i["isin"]: i for i in facts["issues"]}
        self.assertFalse(by_isin["US0000000002"]["retryable"])
        self.assertTrue(by_isin["US0000000001"]["retryable"])


if __name__ == "__main__":
    unittest.main()
