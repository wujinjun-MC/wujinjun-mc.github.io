"""Tests for backend/visits/store.py."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from store import StoreError, VisitsStore  # noqa: E402

SALT = b"test-salt-0123456789abcdef"
NOW = datetime(2026, 12, 3, 1, 2, 3, 456000, tzinfo=timezone.utc)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.stores = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for store in self.stores:
            store.close()
        self.temp_dir.cleanup()

    def open_store(self, **kwargs):
        store = VisitsStore(self.data_dir, SALT, **kwargs)
        self.stores.append(store)
        return store

    def record(self, store, origin="https://site.example", ip="203.0.113.7", ua="Browser/1.0", now=NOW):
        return store.record(origin, ip, ua, now=now)

    # ------------------------------------------------------------------ basics

    def test_first_hit_creates_totals_and_tracking_since(self):
        store = self.open_store()
        stats = self.record(store)

        self.assertTrue(stats["ok"])
        self.assertEqual(stats["schemaVersion"], 1)
        self.assertEqual(stats["origin"], "https://site.example")
        self.assertEqual(stats["trackingSince"], "2026-12-03")
        self.assertEqual(stats["generatedAt"], "2026-12-03T01:02:03.456Z")
        self.assertEqual(stats["totals"], {"views": 1, "visitors": 1})
        self.assertEqual(
            stats["today"],
            {"date": "2026-12-03", "views": 1, "visitors": 1},
        )

    def test_duplicate_hit_increments_views_only(self):
        store = self.open_store()
        self.record(store)
        stats = self.record(store)

        self.assertEqual(stats["totals"], {"views": 2, "visitors": 1})
        self.assertEqual(stats["today"]["views"], 2)
        self.assertEqual(stats["today"]["visitors"], 1)

    def test_new_day_keeps_lifetime_visitor_but_resets_today(self):
        store = self.open_store()
        self.record(store, now=NOW)
        stats = self.record(store, now=NOW + timedelta(days=1))

        self.assertEqual(stats["totals"], {"views": 2, "visitors": 1})
        self.assertEqual(stats["today"]["date"], "2026-12-04")
        self.assertEqual(stats["today"], {"date": "2026-12-04", "views": 1, "visitors": 1})
        self.assertEqual(stats["trackingSince"], "2026-12-03")

    def test_utc_day_boundary(self):
        store = self.open_store()
        late = datetime(2026, 12, 3, 23, 59, 59, tzinfo=timezone.utc)
        early = datetime(2026, 12, 4, 0, 0, 1, tzinfo=timezone.utc)

        self.record(store, now=late)
        stats = self.record(store, now=early)

        self.assertEqual(stats["totals"], {"views": 2, "visitors": 1})
        self.assertEqual(stats["today"]["date"], "2026-12-04")
        self.assertEqual(stats["today"]["views"], 1)
        self.assertEqual(stats["today"]["visitors"], 1)

    def test_different_user_agent_is_a_new_visitor(self):
        store = self.open_store()
        self.record(store, ua="Browser/1.0")
        stats = self.record(store, ua="Browser/2.0")

        self.assertEqual(stats["totals"], {"views": 2, "visitors": 2})
        self.assertEqual(stats["today"]["visitors"], 2)

    def test_origins_are_isolated(self):
        store = self.open_store()
        self.record(store, origin="https://a.example")
        self.record(store, origin="https://a.example")
        self.record(store, origin="https://b.example", ua="Other/1.0")
        b_stats = store.snapshot("https://b.example", now=NOW)
        a_stats = store.snapshot("https://a.example", now=NOW)

        self.assertEqual(a_stats["totals"], {"views": 2, "visitors": 1})
        self.assertEqual(b_stats["totals"], {"views": 1, "visitors": 1})
        self.assertEqual(b_stats["trackingSince"], "2026-12-03")

    def test_unknown_origin_returns_zero_state(self):
        store = self.open_store()
        stats = store.snapshot("https://never.example", now=NOW)

        self.assertTrue(stats["ok"])
        self.assertIsNone(stats["trackingSince"])
        self.assertEqual(stats["totals"], {"views": 0, "visitors": 0})
        self.assertEqual(stats["today"]["views"], 0)
        self.assertEqual(stats["today"]["visitors"], 0)

    # ------------------------------------------------------------- concurrency

    def test_concurrent_hits_do_not_lose_updates(self):
        store = self.open_store()
        errors = []

        def worker():
            try:
                for _ in range(10):
                    self.record(store)
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        stats = store.snapshot("https://site.example", now=NOW)
        self.assertEqual(stats["totals"], {"views": 80, "visitors": 1})
        self.assertEqual(stats["today"]["views"], 80)

    # --------------------------------------------------------- retention / cap

    def test_retention_prunes_old_days_but_keeps_totals(self):
        store = self.open_store(retention_days=2)
        old = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        recent = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
        self.record(store, now=old)
        self.record(store, now=recent)

        stats = store.snapshot("https://site.example", now=recent)
        self.assertEqual(stats["totals"], {"views": 2, "visitors": 1})
        self.assertEqual(stats["today"]["date"], "2026-01-10")

        store.close()
        connection = sqlite3.connect(str(store.db_path))
        try:
            days = [row[0] for row in connection.execute("SELECT day FROM days")]
        finally:
            connection.close()
        self.assertEqual(days, ["2026-01-10"])

    def test_unique_visitor_cap_stops_lifetime_growth(self):
        store = self.open_store(max_unique_hashes=1)
        self.record(store, ua="Browser/1.0")
        stats = self.record(store, ua="Browser/2.0")

        self.assertEqual(stats["totals"], {"views": 2, "visitors": 1})
        self.assertEqual(stats["today"], {"date": "2026-12-03", "views": 2, "visitors": 2})

    # ------------------------------------------------------- persistence/privacy

    def test_counts_survive_reopen(self):
        store = self.open_store()
        self.record(store)
        store.close()

        reopened = self.open_store()
        stats = reopened.snapshot("https://site.example", now=NOW)
        self.assertEqual(stats["totals"], {"views": 1, "visitors": 1})

    def test_raw_ip_and_user_agent_are_not_stored(self):
        store = self.open_store()
        self.record(store, ip="198.51.100.42", ua="VeryUniqueAgent/9.9")
        store.close()

        found = b""
        for path in self.data_dir.iterdir():
            if path.is_file():
                found += path.read_bytes()
        self.assertNotIn(b"198.51.100.42", found)
        self.assertNotIn(b"VeryUniqueAgent/9.9", found)

    def test_corrupt_database_fails_fast(self):
        (self.data_dir / "visits.db").write_bytes(b"this is not a sqlite database")
        with self.assertRaises(StoreError):
            VisitsStore(self.data_dir, SALT)

    def test_health(self):
        store = self.open_store()
        self.assertTrue(store.health())


if __name__ == "__main__":
    unittest.main()
