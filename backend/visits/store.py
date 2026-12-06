"""SQLite-backed visitor counter storage.

One SQLite database per deployment holds counters grouped by the site origin.
The schema keeps:

* cumulative views and all-time unique visitors,
* daily views/unique visitors plus the daily fingerprint set used for dedupe,
* the all-time fingerprint set.

Fingerprints are HMAC-SHA256 values derived from the client IP, User-Agent,
origin, and (for daily hashes) the UTC date. Raw IPs and User-Agents are never
stored. The database is intentionally single-process: the HTTP layer serializes
all access through one lock.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

LOGGER = logging.getLogger("wujinjunmc-ghio-visits.store")

SCHEMA_VERSION = 1
HASH_LENGTH = 32
MAX_USER_AGENT_LENGTH = 512

_SCHEMA = """
CREATE TABLE IF NOT EXISTS origins (
    origin TEXT PRIMARY KEY,
    tracking_since TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS totals (
    origin TEXT PRIMARY KEY,
    views INTEGER NOT NULL DEFAULT 0,
    visitors INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (origin) REFERENCES origins(origin) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS days (
    origin TEXT NOT NULL,
    day TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0,
    visitors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (origin, day),
    FOREIGN KEY (origin) REFERENCES origins(origin) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS visitor_hashes (
    origin TEXT NOT NULL,
    hash TEXT NOT NULL,
    PRIMARY KEY (origin, hash),
    FOREIGN KEY (origin) REFERENCES origins(origin) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS day_hashes (
    origin TEXT NOT NULL,
    day TEXT NOT NULL,
    hash TEXT NOT NULL,
    PRIMARY KEY (origin, day, hash),
    FOREIGN KEY (origin) REFERENCES origins(origin) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_days_day ON days(day);
CREATE INDEX IF NOT EXISTS idx_day_hashes_day ON day_hashes(day);
"""


class StoreError(RuntimeError):
    """Raised when the database cannot be opened or has an unsupported schema."""


def _coerce_now(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _utc_day(now: datetime) -> str:
    return _coerce_now(now).astimezone(timezone.utc).date().isoformat()


def _iso_timestamp(now: datetime) -> str:
    stamp = _coerce_now(now).astimezone(timezone.utc)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class VisitsStore:
    """Small thread-safe counter store backed by SQLite."""

    def __init__(
        self,
        data_dir: Path,
        salt: bytes,
        retention_days: int = 90,
        max_unique_hashes: int = 200000,
        db_name: str = "visits.db",
    ) -> None:
        if not isinstance(salt, (bytes, bytearray)) or len(salt) < 16:
            raise StoreError("the HMAC salt must be at least 16 bytes")
        if retention_days < 1:
            raise StoreError("retention_days must be at least 1")
        if max_unique_hashes < 1:
            raise StoreError("max_unique_hashes must be at least 1")

        self._salt = bytes(salt)
        self._retention_days = int(retention_days)
        self._max_unique_hashes = int(max_unique_hashes)
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db_path = self._data_dir / db_name
        self._lock = threading.Lock()
        self._last_prune_day: Optional[str] = None

        try:
            self._conn = sqlite3.connect(
                str(self._db_path),
                timeout=5.0,
                check_same_thread=False,
                isolation_level=None,
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            self._ensure_schema()
        except StoreError:
            try:
                self._conn.close()
            except (AttributeError, sqlite3.Error):
                pass
            raise
        except sqlite3.DatabaseError as exc:
            try:
                self._conn.close()
            except (AttributeError, sqlite3.Error):
                pass
            raise StoreError(
                "cannot open {}: {}. Inspect or move the file aside before "
                "starting again; it was not modified automatically.".format(
                    self._db_path, exc
                )
            ) from exc

        try:
            self._prune_locked(_utc_day(datetime.now(timezone.utc)))
        except sqlite3.Error as exc:
            self.close()
            raise StoreError(
                "cannot prune {}: {}".format(self._db_path, exc)
            ) from exc

    # ------------------------------------------------------------------ setup

    def _ensure_schema(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            self._conn.executescript(_SCHEMA)
            self._conn.execute("PRAGMA user_version = {}".format(SCHEMA_VERSION))
            return
        if version != SCHEMA_VERSION:
            raise StoreError(
                "{} uses schema version {}, but this build supports version {}. "
                "Back up the database and upgrade the service together.".format(
                    self._db_path, version, SCHEMA_VERSION
                )
            )

    # --------------------------------------------------------------- recording

    def _fingerprint(
        self,
        origin: str,
        day: Optional[str],
        client_ip: str,
        user_agent: str,
    ) -> str:
        parts = [origin, client_ip, user_agent]
        if day is not None:
            parts.insert(1, day)
        message = "\n".join(parts).encode("utf-8", "replace")
        return hmac.new(self._salt, message, hashlib.sha256).hexdigest()[:HASH_LENGTH]

    def record(
        self,
        origin: str,
        client_ip: str,
        user_agent: str,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Count one page load and return the updated snapshot."""

        current = _coerce_now(now)
        day = _utc_day(current)
        user_agent = (user_agent or "")[:MAX_USER_AGENT_LENGTH]

        with self._lock:
            self._prune_locked(day)
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "INSERT OR IGNORE INTO origins(origin, tracking_since) VALUES (?, ?)",
                    (origin, day),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO totals(origin, views, visitors) VALUES (?, 0, 0)",
                    (origin,),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO days(origin, day, views, visitors) "
                    "VALUES (?, ?, 0, 0)",
                    (origin, day),
                )

                day_hash = self._fingerprint(origin, day, client_ip, user_agent)
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO day_hashes(origin, day, hash) VALUES (?, ?, ?)",
                    (origin, day, day_hash),
                )
                new_day_visitor = cursor.rowcount == 1

                totals_row = self._conn.execute(
                    "SELECT visitors FROM totals WHERE origin = ?", (origin,)
                ).fetchone()
                current_visitors = int(totals_row["visitors"]) if totals_row else 0
                new_lifetime_visitor = False
                if current_visitors < self._max_unique_hashes:
                    lifetime_hash = self._fingerprint(
                        origin, None, client_ip, user_agent
                    )
                    cursor = self._conn.execute(
                        "INSERT OR IGNORE INTO visitor_hashes(origin, hash) VALUES (?, ?)",
                        (origin, lifetime_hash),
                    )
                    new_lifetime_visitor = cursor.rowcount == 1

                self._conn.execute(
                    "UPDATE days SET views = views + 1, visitors = visitors + ? "
                    "WHERE origin = ? AND day = ?",
                    (1 if new_day_visitor else 0, origin, day),
                )
                self._conn.execute(
                    "UPDATE totals SET views = views + 1, visitors = visitors + ? "
                    "WHERE origin = ?",
                    (1 if new_lifetime_visitor else 0, origin),
                )
                self._conn.execute("COMMIT")
            except sqlite3.Error:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            return self._snapshot_locked(origin, day, current)

    # ---------------------------------------------------------------- snapshots

    def snapshot(
        self, origin: str, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Return the public counter document for one origin."""

        current = _coerce_now(now)
        day = _utc_day(current)
        with self._lock:
            return self._snapshot_locked(origin, day, current)

    def _snapshot_locked(
        self, origin: str, day: str, now: datetime
    ) -> Dict[str, Any]:
        totals_row = self._conn.execute(
            "SELECT o.tracking_since AS tracking_since, "
            "       COALESCE(t.views, 0) AS views, "
            "       COALESCE(t.visitors, 0) AS visitors "
            "FROM origins o LEFT JOIN totals t ON t.origin = o.origin "
            "WHERE o.origin = ?",
            (origin,),
        ).fetchone()
        tracking_since = totals_row["tracking_since"] if totals_row else None
        total_views = int(totals_row["views"]) if totals_row else 0
        total_visitors = int(totals_row["visitors"]) if totals_row else 0

        day_row = self._conn.execute(
            "SELECT views, visitors FROM days WHERE origin = ? AND day = ?",
            (origin, day),
        ).fetchone()
        day_views = int(day_row["views"]) if day_row else 0
        day_visitors = int(day_row["visitors"]) if day_row else 0

        return {
            "ok": True,
            "schemaVersion": SCHEMA_VERSION,
            "origin": origin,
            "trackingSince": tracking_since,
            "generatedAt": _iso_timestamp(now),
            "totals": {"views": total_views, "visitors": total_visitors},
            "today": {
                "date": day,
                "views": day_views,
                "visitors": day_visitors,
            },
        }

    # ---------------------------------------------------------------- retention

    def _prune_locked(self, day: str) -> None:
        if self._last_prune_day == day:
            return
        cutoff = (date.fromisoformat(day) - timedelta(days=self._retention_days - 1)).isoformat()
        try:
            self._conn.execute("DELETE FROM day_hashes WHERE day < ?", (cutoff,))
            self._conn.execute("DELETE FROM days WHERE day < ?", (cutoff,))
        except sqlite3.Error:
            LOGGER.exception("retention pruning failed")
            raise
        self._last_prune_day = day

    # ------------------------------------------------------------------ health

    def health(self) -> bool:
        with self._lock:
            try:
                self._conn.execute("SELECT 1").fetchone()
                return True
            except sqlite3.Error:
                LOGGER.exception("database health check failed")
                return False

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                LOGGER.exception("closing the database failed")

    @property
    def db_path(self) -> Path:
        return self._db_path
