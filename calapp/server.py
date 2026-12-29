from __future__ import annotations

import json
import mimetypes
import os
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from .db import Database
from .util import category_color, category_from_rules, get_display_tz, month_bounds, month_grid_bounds, parse_date_ymd, range_bounds_local, local_date_str, parse_iso_dt


class CalendarHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, handler_cls, config, db: Database, static_dir: Path, sync_manager=None):
        super().__init__(server_address, handler_cls)
        self.config = config
        self.db = db
        self.static_dir = static_dir
        self.sync_manager = sync_manager


class Handler(BaseHTTPRequestHandler):
    server: CalendarHTTPServer

    def log_message(self, fmt: str, *args) -> None:
        # quieter default logging
        msg = fmt % args
        if "GET /api/status" in msg:
            return
        print(f"[http] {self.address_string()} - {msg}")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, data: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path == "/api/health":
                return self._send_json(200, {"ok": True})
            if path == "/api/status":
                return self._handle_status()
            if path == "/api/month":
                return self._handle_month(qs)
            if path == "/api/day":
                return self._handle_day(qs)
            if path == "/api/config":
                return self._handle_config()

            # static files
            return self._serve_static(path)
        except ValueError as e:
            return self._send_json(400, {"error": str(e)})
        except Exception as e:
            return self._send_json(500, {"error": str(e)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/sync":
                body = self._read_json_body()
                source_id = body.get("source_id")
                if not self.server.sync_manager:
                    return self._send_json(503, {"error": "Sync manager not running"})
                # run async so request returns quickly
                import threading
                threading.Thread(target=self.server.sync_manager.sync_now, args=(source_id,), daemon=True).start()
                return self._send_json(200, {"ok": True, "syncing": True, "source_id": source_id})
            return self._send_json(404, {"error": "Not found"})
        except Exception as e:
            return self._send_json(500, {"error": str(e)})

    # -------- API handlers --------

    def _handle_status(self) -> None:
        tz = get_display_tz(self.server.config)
        sources = self.server.db.list_sources()
        # hide cursor internals a bit
        for s in sources:
            cur = s.get("cursor")
            if cur and len(cur) > 80:
                s["cursor"] = cur[:77] + "..."
        self._send_json(200, {
            "now": datetime.now(timezone.utc).isoformat(),
            "today": local_date_str(None, tz),
            "display_timezone": str(tz),
            "display_mode": self.server.config.get("display_mode", "auto"),
            "oled_shift_minutes": int(self.server.config.get("oled_shift_minutes", 15)),
            "dark": self._is_dark(tz),
            "sources": sources,
        })

    def _is_dark(self, tz: ZoneInfo) -> bool:
        mode = str(self.server.config.get("display_mode", "auto")).lower().strip()
        if mode == "dark":
            return True
        if mode == "light":
            return False
        hour = datetime.now(tz).hour
        return hour >= 19 or hour < 7

    def _handle_config(self) -> None:
        # Redact secrets
        cfg = json.loads(json.dumps(self.server.config))
        for s in cfg.get("sources", []):
            for k in ("refresh_token", "client_secret", "access_token"):
                if s.get(k):
                    s[k] = "***"
        cfg.pop("_config_path", None)
        self._send_json(200, cfg)

    def _handle_month(self, qs: dict[str, list[str]]) -> None:
        tz = get_display_tz(self.server.config)
        today = local_date_str(None, tz)
        now = datetime.now(tz)
        year = int((qs.get("year") or [now.year])[0])
        month = int((qs.get("month") or [now.month])[0])
        if month < 1 or month > 12:
            raise ValueError("month must be 1-12")

        grid_start, grid_end = month_grid_bounds(year, month, week_start=6)  # Sunday start
        month_start, month_end = month_bounds(year, month)
        range_start_utc, range_end_utc = range_bounds_local(grid_start, grid_end, tz)

        rows = self._dedupe_events(self.server.db.events_in_range(range_start_utc.isoformat(), range_end_utc.isoformat()))

        # build days map
        days: dict[str, list[dict]] = {}
        cur = grid_start
        while cur < grid_end:
            days[cur.isoformat()] = []
            cur += timedelta(days=1)

        for e in rows:
            event_obj = self._event_to_api(e, tz)
            # An event can span multiple days; place a reference on each day it overlaps (local)
            for day_key in self._event_days(e, tz, grid_start, grid_end):
                if day_key in days:
                    # compact summary for grid
                    days[day_key].append({
                        "id": event_obj["id"],
                        "title": event_obj["title"],
                        "start": event_obj["start"],
                        "end": event_obj["end"],
                        "all_day": event_obj["all_day"],
                        "source_id": event_obj["source_id"],
                        "source_name": event_obj["source_name"],
                        "color": event_obj["color"],
                        "categories": event_obj["categories"],
                        "category_color": event_obj["category_color"],
                        "location": event_obj.get("location"),
                        "status": event_obj.get("status"),
                    })

        # sort events within each day
        for k in days:
            days[k].sort(key=lambda x: (0 if x["all_day"] else 1, x["start"], x["title"].lower()))

        # also return today's agenda for convenience
        today_events = self._dedupe_events(self._events_for_day(today, tz))

        self._send_json(200, {
            "year": year,
            "month": month,
            "month_start": month_start.isoformat(),
            "month_end_exclusive": month_end.isoformat(),
            "grid_start": grid_start.isoformat(),
            "grid_end_exclusive": grid_end.isoformat(),
            "today": today,
            "display_timezone": str(tz),
            "display_mode": self.server.config.get("display_mode", "auto"),
            "oled_shift_minutes": int(self.server.config.get("oled_shift_minutes", 15)),
            "dark": self._is_dark(tz),
            "days": days,
            "today_events": today_events,
            "sources": self.server.db.list_sources(),
        })

    def _handle_day(self, qs: dict[str, list[str]]) -> None:
        tz = get_display_tz(self.server.config)
        today = local_date_str(None, tz)
        day_str = (qs.get("date") or [today])[0]
        d = parse_date_ymd(day_str)
        events = self._events_for_day(d.isoformat(), tz)
        self._send_json(200, {
            "date": d.isoformat(),
            "today": today,
            "display_timezone": str(tz),
            "events": events,
        })

    def _events_for_day(self, day_iso: str, tz: ZoneInfo) -> list[dict]:
        d = parse_date_ymd(day_iso)
        start_utc, end_utc = range_bounds_local(d, d + timedelta(days=1), tz)
        rows = self.server.db.events_in_range(start_utc.isoformat(), end_utc.isoformat())
        events = self._dedupe_events([self._event_to_api(e, tz) for e in rows])
        # For all-day/multi-day, only include if it actually overlaps this local day (it will)
        events.sort(key=lambda x: (0 if x["all_day"] else 1, x["start"], x["title"].lower()))
        return events

    @staticmethod
    def _dedupe_events(events: list[dict]) -> list[dict]:
        """Collapse identical events published by more than one calendar source."""
        seen: set[tuple] = set()
        out: list[dict] = []
        for ev in events:
            key = (
                (ev.get("title") or "").strip().casefold(),
                ev.get("start_utc"),
                ev.get("end_utc"),
                bool(ev.get("all_day")),
            )
            if key in seen:
                continue
            seen.add(key)
            out.append(ev)
        return out

    def _event_to_api(self, row: dict, tz: ZoneInfo) -> dict:
        start_utc = parse_iso_dt(row["start_utc"])
        end_utc = parse_iso_dt(row["end_utc"])
        all_day = bool(row.get("all_day"))
        if all_day:
            # show as date (no tz shift). Keep as ISO date/time marker in UTC date terms.
            start_local = start_utc.isoformat()
            end_local = end_utc.isoformat()
        else:
            start_local = start_utc.astimezone(tz).isoformat()
            end_local = end_utc.astimezone(tz).isoformat()
        return {
            "id": row["id"],
            "source_id": row["source_id"],
            "source_name": row.get("source_name"),
            "color": row.get("source_color"),
            "calendar_id": row.get("calendar_id"),
            "title": row.get("title") or "(No title)",
            "location": row.get("location"),
            "description": row.get("description"),
            "start": start_local,
            "end": end_local,
            "start_utc": row["start_utc"],
            "end_utc": row["end_utc"],
            "all_day": all_day,
            "original_tz": row.get("original_tz"),
            "status": row.get("status"),
            "url": row.get("url"),
            "categories": [c.strip() for c in (row.get("categories") or "").split(",") if c.strip()],
            "category_color": category_color(
                row.get("categories"), self.server.config.get("category_colors")
            ) or category_from_rules(
                row.get("title"), row.get("description"), self.server.config.get("category_rules")
            ),
        }

    def _event_days(self, row: dict, tz: ZoneInfo, grid_start: date, grid_end: date) -> list[str]:
        start_utc = parse_iso_dt(row["start_utc"])
        end_utc = parse_iso_dt(row["end_utc"])
        all_day = bool(row.get("all_day"))

        if all_day:
            # All-day events are stored as UTC midnight dates. end is exclusive.
            s = start_utc.date()
            e = (end_utc - timedelta(seconds=1)).date()
        else:
            s = start_utc.astimezone(tz).date()
            # subtract a second so an event ending exactly at midnight doesn't show on next day
            e = (end_utc - timedelta(seconds=1)).astimezone(tz).date()
            if e < s:
                e = s

        # clamp to grid
        if s < grid_start:
            s = grid_start
        if e >= grid_end:
            e = grid_end - timedelta(days=1)

        out = []
        cur = s
        while cur <= e:
            out.append(cur.isoformat())
            cur += timedelta(days=1)
        return out

    # -------- static files --------

    def _serve_static(self, path: str) -> None:
        if path == "/":
            path = "/index.html"
        # prevent traversal
        static_dir = self.server.static_dir.resolve()
        target = (static_dir / path.lstrip("/")).resolve()
        if not str(target).startswith(str(static_dir)):
            return self._send_json(403, {"error": "Forbidden"})
        if not target.exists() or not target.is_file():
            # SPA-ish fallback to index
            index = static_dir / "index.html"
            if index.exists():
                data = index.read_bytes()
                return self._send_bytes(200, data, "text/html; charset=utf-8")
            return self._send_json(404, {"error": "Not found"})
        ctype, _ = mimetypes.guess_type(str(target))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype == "application/javascript":
            ctype += "; charset=utf-8"
        self._send_bytes(200, target.read_bytes(), ctype)


def run_server(config: dict, db: Database, static_dir: Path, sync_manager=None) -> None:
    host = config.get("host", "0.0.0.0")
    port = int(config.get("port", 8080))
    server = CalendarHTTPServer((host, port), Handler, config, db, static_dir, sync_manager=sync_manager)
    print(f"[http] serving on http://{host}:{port} (static: {static_dir})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
