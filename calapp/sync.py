from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import Database
from .connectors.ics import ICSConnector
from .connectors.google import GoogleConnector
from .connectors.outlook import OutlookConnector


class SyncManager:
    def __init__(self, config: dict[str, Any], db: Database):
        self.config = config
        self.db = db
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()

    def start(self) -> None:
        sources = [s for s in self.config.get("sources", []) if s.get("enabled", True)]
        if not sources:
            print("[sync] no enabled sources configured")
            return
        # Stagger source syncs slightly to avoid bursts on low-power hardware
        stagger = 2
        for i, src in enumerate(sources):
            t = threading.Thread(target=self._run_source_loop, args=(src, i * stagger), daemon=True, name=f"sync-{src['id']}")
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()

    def sync_now(self, source_id: str | None = None) -> None:
        for src in self.config.get("sources", []):
            if not src.get("enabled", True):
                continue
            if source_id and src["id"] != source_id:
                continue
            self._sync_source_once(src)

    def _run_source_loop(self, source: dict[str, Any], initial_delay: int) -> None:
        # initial delay for staggering
        if initial_delay:
            self._stop.wait(initial_delay)
        interval = max(1, int(self.config.get("sync_interval_minutes", 10))) * 60
        backoff = 30
        while not self._stop.is_set():
            ok = self._sync_source_once(source)
            wait = interval if ok else min(backoff, interval)
            if not ok:
                backoff = min(backoff * 2, interval)
            else:
                backoff = 30
            self._stop.wait(wait)

    def _sync_source_once(self, source: dict[str, Any]) -> bool:
        sid = source["id"]
        stype = source["type"]
        self.db.set_sync_status(sid, "syncing", None)
        window_start, window_end = self._window()
        try:
            connector = self._connector_for(source)
            state = self.db.get_sync_state(sid) or {}
            cursor = state.get("cursor")
            if stype == "ics":
                result = connector.fetch_window(window_start, window_end, cursor=cursor)
                if result.not_modified:
                    # nothing changed; just record success
                    self.db.record_sync_success(sid, cursor)
                else:
                    self.db.replace_window_for_source(
                        sid, window_start.isoformat(), window_end.isoformat(), result.events, cursor=result.cursor
                    )
                print(f"[sync] {sid} (ics): ok ({len(result.events)} events)")
                return True

            if stype == "google":
                result = connector.fetch_window(window_start, window_end, cursor=cursor)
                if result.full_resync:
                    self.db.replace_window_for_source(
                        sid, window_start.isoformat(), window_end.isoformat(), result.events, cursor=result.cursor
                    )
                else:
                    # apply delta
                    self.db.apply_delta_for_source(sid, result.events, result.deleted_ids, cursor=result.cursor)
                print(f"[sync] {sid} (google): ok (+{len(result.events)} / -{len(result.deleted_ids)})")
                return True

            if stype == "outlook":
                result = connector.fetch_window(window_start, window_end, cursor=cursor)
                # Handle graph tombstones that we couldn't map to occurrence ids
                delete_ids = [d for d in result.deleted_ids if not d.startswith("graph:")]
                # graph: tombstones are rare in calendarView+delta-prime mode; safest to ignore and rely on window resync
                if result.full_resync:
                    self.db.replace_window_for_source(
                        sid, window_start.isoformat(), window_end.isoformat(), result.events, cursor=result.cursor
                    )
                else:
                    self.db.apply_delta_for_source(sid, result.events, delete_ids, cursor=result.cursor)
                # Persist rotated refresh token if connector saw one
                new_refresh = source.get("_new_refresh_token")
                if new_refresh:
                    self._persist_refresh_token(sid, new_refresh)
                    source["refresh_token"] = new_refresh
                    del source["_new_refresh_token"]
                print(f"[sync] {sid} (outlook): ok (+{len(result.events)} / -{len(delete_ids)})")
                return True

            raise RuntimeError(f"Unknown source type: {stype}")
        except Exception as e:
            msg = str(e)
            self.db.set_sync_status(sid, "error", msg)
            print(f"[sync] {sid} ({stype}): ERROR: {msg}")
            return False

    def _connector_for(self, source: dict[str, Any]):
        t = source["type"]
        if t == "ics":
            return ICSConnector(source)
        if t == "google":
            return GoogleConnector(source)
        if t == "outlook":
            return OutlookConnector(source)
        raise ValueError(f"Unsupported source type: {t}")

    def _window(self) -> tuple[datetime, datetime]:
        now = datetime.now(timezone.utc)
        back = int(self.config.get("window_days_back", 45))
        forward = int(self.config.get("window_days_forward", 185))
        start = (now - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = (now + timedelta(days=forward)).replace(hour=23, minute=59, second=59, microsecond=0)
        # make end exclusive-ish by pushing to next midnight
        end = (end + timedelta(seconds=1)).replace(microsecond=0)
        return start, end

    def _persist_refresh_token(self, source_id: str, refresh_token: str) -> None:
        # Best-effort: update config.json on disk if it exists and contains this source.
        # This avoids losing rotated Outlook refresh tokens.
        cfg_path = self.config.get("_config_path")
        if not cfg_path:
            return
        try:
            import json, os
            from pathlib import Path
            p = Path(cfg_path)
            if not p.exists():
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            changed = False
            for s in data.get("sources", []):
                if isinstance(s, dict) and s.get("id") == source_id:
                    if s.get("refresh_token") != refresh_token:
                        s["refresh_token"] = refresh_token
                        changed = True
            if changed:
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, p)
                print(f"[sync] {source_id}: persisted rotated refresh token to config")
        except Exception as e:
            print(f"[sync] {source_id}: could not persist refresh token: {e}")
