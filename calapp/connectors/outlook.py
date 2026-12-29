from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from ..util import stable_event_id, clamp_title, safe_str

GRAPH = "https://graph.microsoft.com/v1.0"
TOKEN_BASE = "https://login.microsoftonline.com"


@dataclass
class FetchResult:
    events: list[dict[str, Any]]
    deleted_ids: list[str]
    cursor: str | None = None
    full_resync: bool = False


class OutlookConnector:
    def __init__(self, source: dict[str, Any]):
        self.source = source

    def _token_url(self) -> str:
        tenant = self.source.get("tenant", "common")
        return f"{TOKEN_BASE}/{tenant}/oauth2/v2.0/token"

    def _get_access_token(self) -> str:
        refresh_token = self.source.get("refresh_token")
        client_id = self.source.get("client_id")
        if not refresh_token:
            raise RuntimeError(
                "Outlook source is missing refresh_token. Run: python -m calapp.auth outlook --config config.json --source <id>"
            )
        if not client_id:
            raise RuntimeError("Outlook source requires client_id")
        data = {
            "client_id": client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            # scopes are optional on refresh; keep broad enough
            "scope": "offline_access Calendars.Read User.Read",
        }
        # client_secret is optional for public device-code apps; include if present
        if self.source.get("client_secret"):
            data["client_secret"] = self.source["client_secret"]
        body = urlencode(data).encode("utf-8")
        req = Request(self._token_url(), data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Outlook token refresh failed ({e.code}): {err[:300]}") from e
        token = payload.get("access_token")
        if not token:
            raise RuntimeError(f"Outlook token refresh response missing access_token: {payload}")
        # Some providers rotate refresh tokens; caller can't persist here, but we surface it in logs by returning via exception detail
        new_refresh = payload.get("refresh_token")
        if new_refresh and new_refresh != refresh_token:
            # Store on object so sync can persist it
            self.source["_new_refresh_token"] = new_refresh
        return token

    def _api_get(self, url: str, token: str) -> dict[str, Any]:
        req = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            # delta token not valid
            if e.code == 410:
                raise DeltaTokenExpired("Outlook delta token expired (410); full resync required")
            raise RuntimeError(f"Outlook Graph API error ({e.code}): {err[:400]}") from e

    def fetch_window(self, window_start: datetime, window_end: datetime, cursor: str | None = None) -> FetchResult:
        token = self._get_access_token()
        calendar_id = self.source.get("calendar_id", "primary")
        cal_path = self._calendar_path(calendar_id)

        # Prefer delta for incremental sync. If no cursor, do a windowed calendarView fetch
        # (returns expanded instances) and also try to establish a delta link for future runs.
        if cursor and cursor.startswith("delta="):
            return self._fetch_delta(token, cal_path, cursor[len("delta="):], window_start, window_end)

        # Full window fetch using calendarView (expanded instances)
        events, delta_link = self._fetch_calendar_view(token, cal_path, window_start, window_end)
        cursor_out = f"delta={delta_link}" if delta_link else cursor
        # calendarView is a full window snapshot
        return FetchResult(events=events, deleted_ids=[], cursor=cursor_out, full_resync=True)

    def _calendar_path(self, calendar_id: str) -> str:
        if calendar_id in (None, "", "primary"):
            return "/me/calendar"
        # calendar id may contain characters that must be URL-escaped
        return f"/me/calendars/{quote(calendar_id, safe='')}"

    def _fetch_calendar_view(self, token: str, cal_path: str, window_start: datetime, window_end: datetime) -> tuple[list[dict[str, Any]], str | None]:
        # calendarView returns instances within window (recurrence expanded)
        params = {
            "startDateTime": _rfc3339(window_start),
            "endDateTime": _rfc3339(window_end),
            "$select": "id,iCalUId,subject,bodyPreview,location,start,end,isAllDay,showAs,type,seriesMasterId,webLink,lastModifiedDateTime,originalStart",
            "$top": "200",
        }
        url = f"{GRAPH}{cal_path}/calendarView?{urlencode(params)}"
        events: list[dict[str, Any]] = []
        while url:
            payload = self._api_get(url, token)
            for item in payload.get("value", []):
                ev = self._normalize_event(item)
                if ev:
                    events.append(ev)
            url = payload.get("@odata.nextLink")

        # Establish a delta link for incremental changes going forward.
        # We do a delta query pass and store its final deltaLink (no items needed beyond paging).
        delta_link = self._prime_delta_link(token, cal_path)
        return events, delta_link

    def _prime_delta_link(self, token: str, cal_path: str) -> str | None:
        # GET /me/calendars/{id}/events/delta to obtain deltaLink
        url = f"{GRAPH}{cal_path}/events/delta?$select=id"
        delta_link = None
        try:
            while url:
                payload = self._api_get(url, token)
                url = payload.get("@odata.nextLink")
                if not url:
                    delta_link = payload.get("@odata.deltaLink")
                    break
        except Exception:
            # Non-fatal: we can still operate with window resyncs
            return None
        return delta_link

    def _fetch_delta(self, token: str, cal_path: str, delta_link: str, window_start: datetime, window_end: datetime) -> FetchResult:
        url = delta_link
        events: list[dict[str, Any]] = []
        deleted: list[str] = []
        new_delta_link = delta_link
        try:
            while url:
                payload = self._api_get(url, token)
                for item in payload.get("value", []):
                    if "@removed" in item or item.get("reason") == "deleted":
                        # deleted - need to map to our ids; we may not have full item, so delete by provider id match
                        # We'll use a special prefix delete marker handled by caller via raw uid when possible.
                        ev_id = item.get("id")
                        if ev_id:
                            # Can't reconstruct full occurrence id reliably; store a tombstone marker
                            deleted.append(f"graph:{ev_id}")
                        continue
                    ev = self._normalize_event(item)
                    if ev:
                        # keep only events overlapping window
                        s = _parse_graph_dt(ev["start_utc"])  # iso utc
                        e = _parse_graph_dt(ev["end_utc"])
                        if s and e and s < window_end and e > window_start:
                            events.append(ev)
                        else:
                            # moved out of window
                            deleted.append(ev["id"])
                url = payload.get("@odata.nextLink")
                if not url:
                    new_delta_link = payload.get("@odata.deltaLink") or new_delta_link
                    break
        except DeltaTokenExpired:
            # signal full resync
            fresh = self.fetch_window(window_start, window_end, cursor=None)
            fresh.full_resync = True
            return fresh

        # Delta gives changes but not a guaranteed full window; we apply as delta.
        # Also clean up graph: tombstones by querying DB is not possible here; caller will handle prefix.
        return FetchResult(events=events, deleted_ids=deleted, cursor=f"delta={new_delta_link}", full_resync=False)

    def _normalize_event(self, item: dict[str, Any]) -> dict[str, Any] | None:
        # Skip cancelled
        if item.get("isCancelled"):
            return None
        uid = item.get("iCalUId") or item.get("id")
        if not uid:
            return None
        start = item.get("start") or {}
        end = item.get("end") or {}
        if not start.get("dateTime") or not end.get("dateTime"):
            return None
        all_day = bool(item.get("isAllDay"))
        start_utc = _graph_dt_to_utc_iso(start["dateTime"], start.get("timeZone"), all_day)
        end_utc = _graph_dt_to_utc_iso(end["dateTime"], end.get("timeZone"), all_day)
        if not start_utc or not end_utc:
            return None

        # Occurrence identity: prefer originalStart (for instances/occurrences) else start
        occ_start_src = item.get("originalStart") or {}
        if occ_start_src.get("dateTime"):
            occ_id_start = _graph_dt_to_utc_iso(occ_start_src["dateTime"], occ_start_src.get("timeZone") or start.get("timeZone"), all_day)
        else:
            occ_id_start = start_utc
        if not occ_id_start:
            occ_id_start = start_utc

        calendar_id = self.source.get("calendar_id", "primary")
        source_id = self.source["id"]
        eid = stable_event_id(source_id, calendar_id, uid, occ_id_start)
        status = "confirmed"
        if item.get("showAs") == "free" and item.get("isCancelled"):
            status = "cancelled"
        return {
            "id": eid,
            "source_id": source_id,
            "calendar_id": calendar_id,
            "uid": uid,
            "title": clamp_title(item.get("subject")),
            "location": safe_str((item.get("location") or {}).get("displayName")),
            "description": safe_str(item.get("bodyPreview")),
            "start_utc": start_utc,
            "end_utc": end_utc,
            "all_day": all_day,
            "original_tz": start.get("timeZone") or end.get("timeZone"),
            "status": status,
            "url": safe_str(item.get("webLink")),
            "updated_at": item.get("lastModifiedDateTime"),
        }


class DeltaTokenExpired(Exception):
    pass


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_graph_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    if len(v) == 10:
        return datetime.fromisoformat(v).replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _graph_dt_to_utc_iso(dt_str: str, tz_name: str | None, all_day: bool) -> str | None:
    # Graph returns local dateTime + timeZone (Windows or IANA names). For all-day, treat as date.
    try:
        if all_day:
            # dateTime like "2025-12-10T00:00:00.0000000"
            d = dt_str[:10]
            return f"{d}T00:00:00+00:00"
        # Parse naive/local then attach tz
        v = dt_str.strip()
        # trim fractional seconds beyond microseconds
        if "." in v:
            head, frac = v.split(".", 1)
            # strip any trailing Z/offset in frac part (rare)
            frac_digits = "".join(ch for ch in frac if ch.isdigit())[:6].ljust(6, "0")
            v = f"{head}.{frac_digits}"
            dt = datetime.strptime(v, "%Y-%m-%dT%H:%M:%S.%f")
        else:
            dt = datetime.strptime(v, "%Y-%m-%dT%H:%M:%S")
        tz = None
        if tz_name:
            tz = _tz_from_graph_name(tz_name)
        if tz is None:
            # Fallback: treat as UTC (better than crash)
            tz = timezone.utc
        local = dt.replace(tzinfo=tz)
        return local.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except Exception:
        # last attempt: parse as-is
        dt = _parse_graph_dt(dt_str)
        return dt.replace(microsecond=0).isoformat() if dt else None


def _tz_from_graph_name(name: str):
    # Graph may return Windows tz names or IANA. Try IANA first.
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name)
    except Exception:
        pass
    # Minimal Windows->IANA map for common zones; extend as needed.
    win_to_iana = {
        "UTC": "UTC",
        "Coordinated Universal Time": "UTC",
        "Pacific Standard Time": "America/Los_Angeles",
        "Mountain Standard Time": "America/Denver",
        "US Mountain Standard Time": "America/Phoenix",
        "Central Standard Time": "America/Chicago",
        "Eastern Standard Time": "America/New_York",
        "GMT Standard Time": "Europe/London",
        "W. Europe Standard Time": "Europe/Berlin",
        "Central Europe Standard Time": "Europe/Warsaw",
        "India Standard Time": "Asia/Kolkata",
        "China Standard Time": "Asia/Shanghai",
        "Tokyo Standard Time": "Asia/Tokyo",
        "AUS Eastern Standard Time": "Australia/Sydney",
    }
    iana = win_to_iana.get(name)
    if iana:
        try:
            return ZoneInfo(iana)
        except Exception:
            return None
    return None
