from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from ..util import stable_event_id, clamp_title, safe_str

TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://www.googleapis.com/calendar/v3"


@dataclass
class FetchResult:
    events: list[dict[str, Any]]
    deleted_ids: list[str]
    cursor: str | None = None
    full_resync: bool = False  # when True caller should replace window


class GoogleConnector:
    def __init__(self, source: dict[str, Any]):
        self.source = source

    def _get_access_token(self) -> str:
        refresh_token = self.source.get("refresh_token")
        client_id = self.source.get("client_id")
        client_secret = self.source.get("client_secret")
        if not refresh_token:
            raise RuntimeError(
                "Google source is missing refresh_token. Run: python -m calapp.auth google --config config.json --source <id>"
            )
        if not client_id or not client_secret:
            raise RuntimeError("Google source requires client_id and client_secret")
        data = urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        req = Request(TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Google token refresh failed ({e.code}): {body[:300]}") from e
        token = payload.get("access_token")
        if not token:
            raise RuntimeError(f"Google token refresh response missing access_token: {payload}")
        return token

    def _api_get(self, url: str, token: str) -> dict[str, Any]:
        req = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            # 410 Gone means sync token expired -> full resync needed
            if e.code == 410:
                raise SyncTokenExpired("Google sync token expired (410 Gone); full resync required")
            raise RuntimeError(f"Google API error ({e.code}): {body[:400]}") from e

    def fetch_window(self, window_start: datetime, window_end: datetime, cursor: str | None = None) -> FetchResult:
        token = self._get_access_token()
        calendar_id = self.source.get("calendar_id", "primary")
        cal_enc = _url_quote(calendar_id)

        params: dict[str, str] = {
            "singleEvents": "true",  # expand recurring into instances
            "showDeleted": "true",
            "maxResults": "2500",
            "timeMin": _rfc3339(window_start),
            "timeMax": _rfc3339(window_end),
        }
        use_sync_token = False
        if cursor and cursor.startswith("synctoken="):
            params = {"syncToken": cursor[len("synctoken="):], "showDeleted": "true", "maxResults": "2500"}
            use_sync_token = True

        events: list[dict[str, Any]] = []
        deleted: list[str] = []
        next_page = None
        next_sync_token = None

        while True:
            p = dict(params)
            if next_page:
                p["pageToken"] = next_page
            url = f"{API_BASE}/calendars/{cal_enc}/events?{urlencode(p)}"
            try:
                payload = self._api_get(url, token)
            except SyncTokenExpired:
                # full resync: fall back to window query
                if not use_sync_token:
                    raise
                return self._full_window_fetch(token, calendar_id, window_start, window_end)

            for item in payload.get("items", []):
                if item.get("status") == "cancelled":
                    # Need the occurrence id; cancelled instances may include originalStartTime
                    del_id = self._event_id_from_item(item, calendar_id)
                    if del_id:
                        deleted.append(del_id)
                    continue
                ev = self._normalize_event(item, calendar_id)
                if ev:
                    # only keep if overlaps window (syncToken mode returns changes outside window too)
                    ev_start = _parse_google_dt(ev["start_utc"])  # stored as iso
                    ev_end = _parse_google_dt(ev["end_utc"])
                    if ev_start < window_end and ev_end > window_start:
                        events.append(ev)
                    elif not use_sync_token:
                        pass
                    # if using syncToken and outside window, ignore (it may be moved out)
                    if use_sync_token and not (ev_start < window_end and ev_end > window_start):
                        # event moved outside our window: delete local copy if present
                        deleted.append(ev["id"])

            next_page = payload.get("nextPageToken")
            if not next_page:
                next_sync_token = payload.get("nextSyncToken")
                break

        cursor_out = f"synctoken={next_sync_token}" if next_sync_token else cursor
        # For sync-token incremental updates, full_resync is False (delta). For initial window fetch also False
        # because we queried only the window; but we should replace window to capture deletions not seen.
        # Simpler: treat non-syncToken fetch as full window replacement.
        full_resync = not use_sync_token
        return FetchResult(events=events, deleted_ids=deleted, cursor=cursor_out, full_resync=full_resync)

    def _full_window_fetch(self, token: str, calendar_id: str, window_start: datetime, window_end: datetime) -> FetchResult:
        # used when sync token expired
        cal_enc = _url_quote(calendar_id)
        params: dict[str, str] = {
            "singleEvents": "true",
            "showDeleted": "false",
            "maxResults": "2500",
            "timeMin": _rfc3339(window_start),
            "timeMax": _rfc3339(window_end),
        }
        events: list[dict[str, Any]] = []
        next_page = None
        next_sync_token = None
        while True:
            p = dict(params)
            if next_page:
                p["pageToken"] = next_page
            url = f"{API_BASE}/calendars/{cal_enc}/events?{urlencode(p)}"
            payload = self._api_get(url, token)
            for item in payload.get("items", []):
                if item.get("status") == "cancelled":
                    continue
                ev = self._normalize_event(item, calendar_id)
                if ev:
                    events.append(ev)
            next_page = payload.get("nextPageToken")
            if not next_page:
                next_sync_token = payload.get("nextSyncToken")
                break
        cursor_out = f"synctoken={next_sync_token}" if next_sync_token else None
        return FetchResult(events=events, deleted_ids=[], cursor=cursor_out, full_resync=True)

    def _normalize_event(self, item: dict[str, Any], calendar_id: str) -> dict[str, Any] | None:
        uid = item.get("iCalUID") or item.get("id")
        if not uid:
            return None
        start = item.get("start", {})
        end = item.get("end", {})
        all_day = "date" in start
        if all_day:
            start_utc = _date_to_utc_iso(start["date"])
            # Google all-day end is exclusive date
            end_utc = _date_to_utc_iso(end.get("date", start["date"]))
        else:
            start_dt = _parse_google_dt(start.get("dateTime"))
            end_dt = _parse_google_dt(end.get("dateTime"))
            if not start_dt or not end_dt:
                return None
            start_utc = start_dt.isoformat()
            end_utc = end_dt.isoformat()
        # occurrence identity: for recurring instances, originalStartTime is stable
        occ_start = start.get("dateTime") or start.get("date")
        if item.get("originalStartTime"):
            occ_start = item["originalStartTime"].get("dateTime") or item["originalStartTime"].get("date") or occ_start
        # normalize occ_start to utc iso for id stability
        if all_day:
            occ_start_id = _date_to_utc_iso(occ_start)
        else:
            occ_dt = _parse_google_dt(occ_start)
            occ_start_id = occ_dt.isoformat() if occ_dt else start_utc

        source_id = self.source["id"]
        eid = stable_event_id(source_id, calendar_id, uid, occ_start_id)
        status = item.get("status", "confirmed")
        return {
            "id": eid,
            "source_id": source_id,
            "calendar_id": calendar_id,
            "uid": uid,
            "title": clamp_title(item.get("summary")),
            "location": safe_str(item.get("location")),
            "description": safe_str(item.get("description")),
            "start_utc": start_utc,
            "end_utc": end_utc,
            "all_day": all_day,
            "original_tz": start.get("timeZone") or end.get("timeZone"),
            "status": status,
            "url": safe_str(item.get("htmlLink")),
            "updated_at": item.get("updated"),
        }

    def _event_id_from_item(self, item: dict[str, Any], calendar_id: str) -> str | None:
        uid = item.get("iCalUID") or item.get("id")
        if not uid:
            return None
        # try to reconstruct occurrence start
        ost = item.get("originalStartTime") or item.get("start") or {}
        if "date" in ost:
            occ_start_id = _date_to_utc_iso(ost["date"])
        elif "dateTime" in ost:
            dt = _parse_google_dt(ost["dateTime"])
            occ_start_id = dt.isoformat() if dt else None
        else:
            return None
        if not occ_start_id:
            return None
        return stable_event_id(self.source["id"], calendar_id, uid, occ_start_id)


class SyncTokenExpired(Exception):
    pass


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _date_to_utc_iso(d: str) -> str:
    # YYYY-MM-DD -> UTC midnight
    return f"{d}T00:00:00+00:00"


def _parse_google_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    v = value.strip()
    if len(v) == 10:
        # date only
        return datetime.fromisoformat(v).replace(tzinfo=timezone.utc)
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _url_quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="@!$'()*+,;=:-._~")
