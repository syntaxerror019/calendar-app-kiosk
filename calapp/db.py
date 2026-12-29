from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    color TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,              -- stable occurrence id: source|calendar|uid|start_utc
    source_id TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    uid TEXT NOT NULL,                -- provider event id / ics UID
    title TEXT NOT NULL,
    location TEXT,
    description TEXT,
    start_utc TEXT NOT NULL,          -- ISO8601 UTC
    end_utc TEXT NOT NULL,            -- ISO8601 UTC
    all_day INTEGER NOT NULL DEFAULT 0,
    original_tz TEXT,
    status TEXT NOT NULL DEFAULT 'confirmed',
    url TEXT,
    updated_at TEXT,
    categories TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_utc);
CREATE INDEX IF NOT EXISTS idx_events_source ON events(source_id);
CREATE INDEX IF NOT EXISTS idx_events_window ON events(start_utc, end_utc);

CREATE TABLE IF NOT EXISTS sync_state (
    source_id TEXT PRIMARY KEY,
    cursor TEXT,                      -- sync token / delta link / ETag / hash
    last_sync_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    last_status TEXT                 -- 'ok' | 'error' | 'syncing' | 'never'
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # check_same_thread False because we use our own lock
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            # migrate existing databases created before categories support
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(events)")}
            if "categories" not in cols:
                self._conn.execute("ALTER TABLE events ADD COLUMN categories TEXT")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_sources(self, sources: list[dict[str, Any]]) -> None:
        with self._lock:
            for s in sources:
                self._conn.execute(
                    """
                    INSERT INTO sources (id, name, type, color, enabled)
                    VALUES (:id, :name, :type, :color, :enabled)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        type=excluded.type,
                        color=excluded.color,
                        enabled=excluded.enabled
                    """,
                    {
                        "id": s["id"],
                        "name": s.get("name", s["id"]),
                        "type": s["type"],
                        "color": s.get("color", "#4f8cff"),
                        "enabled": 1 if s.get("enabled", True) else 0,
                    },
                )
                # ensure sync_state row exists
                self._conn.execute(
                    """
                    INSERT INTO sync_state (source_id, last_status)
                    VALUES (?, 'never')
                    ON CONFLICT(source_id) DO NOTHING
                    """,
                    (s["id"],),
                )
            # remove sources no longer in config? keep them to preserve history; just mark disabled
            configured = {s["id"] for s in sources}
            rows = self._conn.execute("SELECT id FROM sources").fetchall()
            for r in rows:
                if r["id"] not in configured:
                    self._conn.execute("UPDATE sources SET enabled=0 WHERE id=?", (r["id"],))
            self._conn.commit()

    def list_sources(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.id, s.name, s.type, s.color, s.enabled,
                       ss.cursor, ss.last_sync_at, ss.last_success_at, ss.last_error, ss.last_status
                FROM sources s
                LEFT JOIN sync_state ss ON ss.source_id = s.id
                ORDER BY s.name
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_sync_state(self, source_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sync_state WHERE source_id=?", (source_id,)
            ).fetchone()
            return dict(row) if row else None

    def set_sync_status(self, source_id: str, status: str, error: str | None = None) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_state (source_id, last_sync_at, last_status, last_error)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    last_sync_at=excluded.last_sync_at,
                    last_status=excluded.last_status,
                    last_error=excluded.last_error
                """,
                (source_id, now, status, error),
            )
            self._conn.commit()

    def record_sync_success(self, source_id: str, cursor: str | None) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_state (source_id, cursor, last_sync_at, last_success_at, last_error, last_status)
                VALUES (?, ?, ?, ?, NULL, 'ok')
                ON CONFLICT(source_id) DO UPDATE SET
                    cursor=COALESCE(excluded.cursor, sync_state.cursor),
                    last_sync_at=excluded.last_sync_at,
                    last_success_at=excluded.last_success_at,
                    last_error=NULL,
                    last_status='ok'
                """,
                (source_id, cursor, now, now),
            )
            self._conn.commit()

    def replace_window_for_source(
        self,
        source_id: str,
        window_start_utc: str,
        window_end_utc: str,
        events: list[dict[str, Any]],
        cursor: str | None = None,
    ) -> None:
        """Replace all events for a source within [window_start_utc, window_end_utc).

        This is used by snapshot-style sync (ICS/full resync). Events outside the window
        are preserved. Occurrences that overlap the window boundary are included.
        """
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN")
            try:
                # delete events in window for this source (overlap-aware)
                cur.execute(
                    """
                    DELETE FROM events
                    WHERE source_id = ?
                      AND start_utc < ?
                      AND end_utc > ?
                    """,
                    (source_id, window_end_utc, window_start_utc),
                )
                self._upsert_events(cur, events)
                # record success + cursor
                now = utc_now_iso()
                cur.execute(
                    """
                    INSERT INTO sync_state (source_id, cursor, last_sync_at, last_success_at, last_error, last_status)
                    VALUES (?, ?, ?, ?, NULL, 'ok')
                    ON CONFLICT(source_id) DO UPDATE SET
                        cursor=COALESCE(excluded.cursor, sync_state.cursor),
                        last_sync_at=excluded.last_sync_at,
                        last_success_at=excluded.last_success_at,
                        last_error=NULL,
                        last_status='ok'
                    """,
                    (source_id, cursor, now, now),
                )
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def apply_delta_for_source(
        self,
        source_id: str,
        upserts: list[dict[str, Any]],
        delete_ids: list[str],
        cursor: str | None = None,
    ) -> None:
        """Apply incremental upserts/deletes for a source."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN")
            try:
                if delete_ids:
                    cur.executemany("DELETE FROM events WHERE id = ?", [(i,) for i in delete_ids])
                # Also delete by (source_id, uid) when a full cancellation comes through
                # (caller may pass synthetic delete ids; safe to ignore misses)
                self._upsert_events(cur, upserts)
                now = utc_now_iso()
                cur.execute(
                    """
                    INSERT INTO sync_state (source_id, cursor, last_sync_at, last_success_at, last_error, last_status)
                    VALUES (?, ?, ?, ?, NULL, 'ok')
                    ON CONFLICT(source_id) DO UPDATE SET
                        cursor=COALESCE(excluded.cursor, sync_state.cursor),
                        last_sync_at=excluded.last_sync_at,
                        last_success_at=excluded.last_success_at,
                        last_error=NULL,
                        last_status='ok'
                    """,
                    (source_id, cursor, now, now),
                )
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def _upsert_events(self, cur: sqlite3.Cursor, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        cur.executemany(
            """
            INSERT INTO events (
                id, source_id, calendar_id, uid, title, location, description,
                start_utc, end_utc, all_day, original_tz, status, url, updated_at, categories
            ) VALUES (
                :id, :source_id, :calendar_id, :uid, :title, :location, :description,
                :start_utc, :end_utc, :all_day, :original_tz, :status, :url, :updated_at, :categories
            )
            ON CONFLICT(id) DO UPDATE SET
                source_id=excluded.source_id,
                calendar_id=excluded.calendar_id,
                uid=excluded.uid,
                title=excluded.title,
                location=excluded.location,
                description=excluded.description,
                start_utc=excluded.start_utc,
                end_utc=excluded.end_utc,
                all_day=excluded.all_day,
                original_tz=excluded.original_tz,
                status=excluded.status,
                url=excluded.url,
                updated_at=excluded.updated_at,
                categories=excluded.categories
            """,
            [self._event_row(e) for e in events],
        )

    def _event_row(self, e: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": e["id"],
            "source_id": e["source_id"],
            "calendar_id": e.get("calendar_id", "primary"),
            "uid": e["uid"],
            "title": e.get("title") or "(No title)",
            "location": e.get("location"),
            "description": e.get("description"),
            "start_utc": e["start_utc"],
            "end_utc": e["end_utc"],
            "all_day": 1 if e.get("all_day") else 0,
            "original_tz": e.get("original_tz"),
            "status": e.get("status", "confirmed"),
            "url": e.get("url"),
            "updated_at": e.get("updated_at"),
            "categories": e.get("categories"),
        }

    def events_in_range(self, start_utc: str, end_utc: str) -> list[dict[str, Any]]:
        """Return events overlapping [start_utc, end_utc), excluding cancelled."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.*, s.name AS source_name, s.color AS source_color, s.type AS source_type
                FROM events e
                JOIN sources s ON s.id = e.source_id
                WHERE s.enabled = 1
                  AND e.status != 'cancelled'
                  AND e.start_utc < ?
                  AND e.end_utc > ?
                ORDER BY e.all_day DESC, e.start_utc ASC, e.title ASC
                """,
                (end_utc, start_utc),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_source_events(self, source_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE source_id=?", (source_id,))
            self._conn.commit()
