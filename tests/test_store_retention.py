"""Synthetic original-byte retention through real bootstrap and pruning."""

import hashlib
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from ibkr_flex_accounting import store as ibkr_store
from tests.test_account import fixture

CONFIG = dict(account="TEST", query_name="Portfolio Accounting")


def payload(generation="20260909;070000", *, daily=False, complete=True):
    root = ET.fromstring(fixture())
    statement = root.find("./FlexStatements/FlexStatement")
    statement.set("whenGenerated", generation)
    if not daily:
        for element in statement.iter():
            if "fromDate" in element.attrib:
                element.set("fromDate", "20260901")
    if complete:
        ET.SubElement(statement, "CashTransactions")
    return ET.tostring(root)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write(archive, raw):
    path = archive / f"2026-09-08-ibkr-flex-{sha(raw)[:16]}.xml"
    path.write_bytes(raw)
    return path


class SupersededOriginalEvidence(unittest.TestCase):
    def prepare(self, archive, *, complete=True):
        old = payload()
        newer = payload("20260909;080000", complete=complete)
        old_path, new_path = write(archive, old), write(archive, newer)
        store, rejected = ibkr_store.bootstrap(archive, CONFIG)
        self.assertEqual(rejected, [])
        self.assertEqual(store["superseded"], [sha(old)])
        self.assertEqual([r["sha256"] for r in store["reports"]], [sha(newer)])
        return old, old_path, newer, new_path, store

    def test_same_window_missing_replacement_original_preserves_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, old_path, _, new_path, store = self.prepare(Path(tmp))
            new_path.unlink()
            for _ in range(2):
                self.assertEqual(ibkr_store.prune_superseded(tmp, store), [])
                self.assertEqual(old_path.read_bytes(), old)

    def test_same_window_corrupt_replacement_original_preserves_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, old_path, _, new_path, store = self.prepare(Path(tmp))
            new_path.write_bytes(b"<corrupt/>")
            for _ in range(2):
                self.assertEqual(ibkr_store.prune_superseded(tmp, store), [])
                self.assertEqual(old_path.read_bytes(), old)

    def test_same_window_incomplete_replacement_preserves_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, old_path, _, _, store = self.prepare(Path(tmp), complete=False)
            self.assertNotIn("CashTransactions", store["reports"][0]["sections"])
            for _ in range(2):
                self.assertEqual(ibkr_store.prune_superseded(tmp, store), [])
                self.assertEqual(old_path.read_bytes(), old)

    def test_same_window_valid_replacement_cleans_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, old_path, newer, new_path, store = self.prepare(Path(tmp))
            self.assertEqual(ibkr_store.prune_superseded(tmp, store), [old_path.name])
            self.assertFalse(old_path.exists())
            self.assertEqual(new_path.read_bytes(), newer)
            self.assertEqual(ibkr_store.prune_superseded(tmp, store), [])

    def test_unclassifiable_original_does_not_stop_valid_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, old_path, _, _, store = self.prepare(Path(tmp))
            bad = b'<?xml version="1.0" encoding="UNKNOWN"?><FlexQueryResponse/>'
            bad_path = Path(tmp) / f"2026-09-01-ibkr-flex-{sha(bad)[:16]}.xml"
            bad_path.write_bytes(bad)
            store["superseded"].append(sha(bad))
            self.assertEqual(ibkr_store.prune_superseded(tmp, store), [old_path.name])
            self.assertEqual(ibkr_store.prune_superseded(tmp, store), [])
            self.assertEqual(bad_path.read_bytes(), bad)

    def test_daily_generations_survive_real_bootstrap_and_repeated_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)
            raws = [payload("20260909;0" + str(i) + "0000", daily=True) for i in (7, 8, 9)]
            paths = [write(archive, raw) for raw in raws]
            store, rejected = ibkr_store.bootstrap(archive, CONFIG)
            self.assertEqual(rejected, [])
            self.assertEqual(len(store["superseded"]), 2)
            for _ in range(3):
                self.assertEqual(ibkr_store.prune_superseded(archive, store), [])
                self.assertEqual([p.read_bytes() for p in paths], raws)

    def test_unknown_and_ambiguous_originals_survive(self):
        samples = [
            b"<broken",
            b"<unknown/>",
            payload().replace(b'fromDate="20260901"', b'fromDate="bad"'),
            payload().replace(b"</FlexStatements>", b"<FlexStatement/></FlexStatements>"),
            b'<?xml version="1.0" encoding="UNKNOWN"?><FlexQueryResponse/>',
        ]
        for raw in samples:
            with self.subTest(sha=sha(raw)), tempfile.TemporaryDirectory() as tmp:
                path = write(Path(tmp), raw)
                for _ in range(2):
                    self.assertEqual(ibkr_store.prune_superseded(tmp, dict(reports=[], superseded=[sha(raw)])), [])
                    self.assertEqual(path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
