from __future__ import annotations

import socket
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, date, tzinfo as TZInfo
from typing import Any
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from ..util import stable_event_id, clamp_title, safe_str, tz_from_name

# Optional recurrence support
try:
    from dateutil.rrule import rrulestr as _rrulestr  # type: ignore
except Exception:  # pragma: no cover
    _rrulestr = None


@dataclass
class FetchResult:
    events: list[dict[str, Any]]
    cursor: str | None = None  # etag or last-modified/hash marker
    not_modified: bool = False


class ICSConnector:
    def __init__(self, source: dict[str, Any]):
        self.source = source

    def fetch_window(self, window_start: datetime, window_end: datetime, cursor: str | None = None) -> FetchResult:
        url = self.source["url"]
        headers = {
            "User-Agent": "calendar-app/0.1 (+https://localhost)",
            "Accept": "text/calendar, */*",
        }
        # Cursor may store JSON-ish string "etag=...|lm=..."
        etag = None
        last_modified = None
        if cursor:
            for part in cursor.split("||"):
                if part.startswith("etag="):
                    etag = part[5:]
                elif part.startswith("lm="):
                    last_modified = part[3:]
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        req = Request(url, headers=headers)
        timeout = float(self.source.get("timeout_seconds", 45))
        body = None
        resp_etag = None
        resp_lm = None
        last_err: Exception | None = None
        # Transient read timeouts are common on slow links / small hardware; retry before failing.
        for attempt in range(3):
            try:
                with urlopen(req, timeout=timeout) as resp:
                    body = resp.read()
                    resp_etag = resp.headers.get("ETag")
                    resp_lm = resp.headers.get("Last-Modified")
                break
            except HTTPError as e:
                if e.code == 304:
                    return FetchResult(events=[], cursor=cursor, not_modified=True)
                if e.code >= 500 and attempt < 2:
                    last_err = e
                    _time.sleep(1 + attempt)
                    continue
                raise RuntimeError(f"ICS fetch failed ({e.code} {e.reason}) for {url}") from e
            except (URLError, socket.timeout, TimeoutError, OSError) as e:
                last_err = e
                if attempt < 2:
                    _time.sleep(1 + attempt)
                    continue
        if body is None:
            raise RuntimeError(f"ICS fetch failed for {url}: {last_err}")

        text = body.decode("utf-8", errors="replace")
        cal = parse_ics(text)
        vevents = cal.get("VEVENT", [])
        default_tz = None
        vtimezones: dict[str, dict[str, Any]] = {}
        for vcal in cal.get("VCALENDAR", []):
            vevents.extend(vcal.get("VEVENT", []))
            for vtz in vcal.get("VTIMEZONE", []):
                tzid = get_prop_value(vtz, "TZID")
                if tzid:
                    vtimezones[tzid] = vtz
            x_tz = get_prop_value(vcal, "X-WR-TIMEZONE")
            if x_tz:
                default_tz = tz_from_name(x_tz)
        x_tz = get_prop_value(cal, "X-WR-TIMEZONE")
        if x_tz:
            default_tz = tz_from_name(x_tz)
        events = expand_vevents(vevents, self.source, window_start, window_end, default_tz=default_tz, vtimezones=vtimezones)

        new_cursor_parts = []
        if resp_etag:
            new_cursor_parts.append(f"etag={resp_etag}")
        if resp_lm:
            new_cursor_parts.append(f"lm={resp_lm}")
        # fallback cursor: hash of body so we can skip reprocessing when headers absent
        if not new_cursor_parts:
            import hashlib
            new_cursor_parts.append("sha1=" + hashlib.sha1(body).hexdigest())
        new_cursor = "||".join(new_cursor_parts)
        return FetchResult(events=events, cursor=new_cursor, not_modified=False)


# ---------------- ICS parsing (minimal, RFC5545-friendly enough for common feeds) ----------------

def unfold_ics(text: str) -> list[str]:
    # Normalize line endings and unfold continuation lines (space/tab)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in text.split("\n"):
        if not line:
            continue
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    return lines


def parse_ics(text: str) -> dict[str, list[dict[str, Any]]]:
    lines = unfold_ics(text)
    stack: list[tuple[str, dict[str, Any]]] = []
    root: dict[str, list[dict[str, Any]]] = {}

    for line in lines:
        if line.upper().startswith("BEGIN:"):
            name = line.split(":", 1)[1].strip().upper()
            obj: dict[str, Any] = {"__name__": name}
            stack.append((name, obj))
            continue
        if line.upper().startswith("END:"):
            name = line.split(":", 1)[1].strip().upper()
            if not stack:
                continue
            popped_name, obj = stack.pop()
            # Some feeds misnest; pop until matching if needed
            while popped_name != name and stack:
                # attach misplaced object to parent to avoid loss
                parent_name, parent_obj = stack[-1]
                parent_obj.setdefault(popped_name, []).append(obj)
                popped_name, obj = stack.pop()
            if stack:
                parent_name, parent_obj = stack[-1]
                parent_obj.setdefault(popped_name, []).append(obj)
            else:
                root.setdefault(popped_name, []).append(obj)
            continue
        if not stack:
            continue
        name, obj = stack[-1]
        k, params, value = parse_prop_line(line)
        # store properties; allow multiples
        prop = {"params": params, "value": value}
        obj.setdefault(k, []).append(prop)
    return root


def parse_prop_line(line: str) -> tuple[str, dict[str, str], str]:
    # NAME;PARAM=VALUE:actual value
    # The value separator is the first ':' that is not inside quotes.
    sep = -1
    in_quotes = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ':' and not in_quotes:
            sep = i
            break
    if sep < 0:
        return line.upper(), {}, ""
    left = line[:sep]
    value = line[sep + 1:]
    parts = left.split(";")
    name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for p in parts[1:]:
        if "=" in p:
            pk, pv = p.split("=", 1)
            pv = pv.strip().strip('"')
            params[pk.strip().upper()] = pv
        else:
            params[p.strip().upper()] = ""
    return name, params, value


def get_prop(obj: dict[str, Any], name: str) -> dict[str, Any] | None:
    vals = obj.get(name)
    if not vals:
        return None
    return vals[0]


def get_prop_value(obj: dict[str, Any], name: str) -> str | None:
    p = get_prop(obj, name)
    return p["value"] if p else None


def resolve_tzid(
    tzid: str | None,
    default_tz: TZInfo | None = None,
    vtimezones: dict[str, dict[str, Any]] | None = None,
) -> TZInfo:
    """Resolve an ICS TZID to a timezone (IANA, Windows alias, or feed VTIMEZONE)."""
    tz = tz_from_name(tzid)
    if tz is not None:
        return tz
    if tzid and vtimezones:
        vtz = vtimezones.get(tzid)
        if vtz:
            return _tz_from_vtimezone(vtz)
    return default_tz or timezone.utc


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _tz_from_vtimezone(vtz: dict[str, Any]) -> TZInfo:
    """Build a simple fixed-offset tzinfo honoring STANDARD/DAYLIGHT VTIMEZONE rules."""
    import re

    rules: list[tuple[str, timedelta, timedelta, int, int, int]] = []
    for comp in vtz.get("STANDARD", []) + vtz.get("DAYLIGHT", []):
        offset_to = get_prop_value(comp, "TZOFFSETTO")
        offset_from = get_prop_value(comp, "TZOFFSETFROM")
        dtstart = get_prop_value(comp, "DTSTART")
        rrule = get_prop_value(comp, "RRULE") or ""
        if not offset_to or not dtstart:
            continue
        m = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", offset_to.strip())
        if not m:
            continue
        sign = -1 if m.group(1) == "-" else 1
        off = sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3)), seconds=int(m.group(4) or 0))
        off_from = timedelta(0)
        mo = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", (offset_from or "").strip())
        if mo:
            s2 = -1 if mo.group(1) == "-" else 1
            off_from = s2 * timedelta(hours=int(mo.group(2)), minutes=int(mo.group(3)), seconds=int(mo.group(4) or 0))
        month = int(dtstart[4:6]) if len(dtstart) >= 6 else 1
        nth = 1
        wd = 6  # Sunday default
        bm = re.search(r"BYMONTH=(\d+)", rrule)
        if bm:
            month = int(bm.group(1))
        bd = re.search(r"BYDAY=([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", rrule)
        if bd:
            days = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
            wd = days[bd.group(2)]
            if bd.group(1):
                nth = int(bd.group(1))
        rules.append((dtstart, off, off_from, month, nth, wd))
    if not rules:
        return timezone.utc

    class _VTimezone(TZInfo):
        def utcoffset(self, dt: datetime | None) -> timedelta:
            if dt is None:
                return rules[0][1]
            transitions = []
            for _ds, off, _off_from, month, nth, wd in rules:
                try:
                    t = datetime.combine(_nth_weekday(dt.year, month, wd, nth), datetime.min.time(), tzinfo=self)
                except ValueError:
                    continue
                transitions.append((t, off))
            transitions.sort(key=lambda x: x[0])
            chosen = rules[0][1]
            for t, off in transitions:
                if dt >= t:
                    chosen = off
            return chosen

        def dst(self, dt: datetime | None) -> timedelta:
            return timedelta(0)

        def tzname(self, dt: datetime | None) -> str | None:
            return None

    return _VTimezone()


def parse_ics_dt(
    prop: dict[str, Any],
    default_tz: TZInfo | None = None,
    vtimezones: dict[str, dict[str, Any]] | None = None,
) -> tuple[datetime | date, bool]:
    """Return (dt_or_date, is_all_day)."""
    value = prop["value"].strip()
    params = prop.get("params", {})
    # All-day date
    if params.get("VALUE", "").upper() == "DATE" or (len(value) == 8 and value.isdigit()):
        d = date(int(value[0:4]), int(value[4:6]), int(value[6:8]))
        return d, True
    # Date-time
    tzid = params.get("TZID")
    # Formats: YYYYMMDDTHHMMSSZ or YYYYMMDDTHHMMSS
    if value.endswith("Z"):
        dt = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return dt, False
    if len(value) == 15 and "T" in value:
        naive = datetime.strptime(value, "%Y%m%dT%H%M%S")
        return naive.replace(tzinfo=resolve_tzid(tzid, default_tz, vtimezones)), False
    # Fallback: try ISO-like
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt, False
    except Exception:
        # last resort: treat as date
        d = date(int(value[0:4]), int(value[4:6]), int(value[6:8]))
        return d, True


def to_utc(dt_or_date: datetime | date, is_all_day: bool) -> datetime:
    if is_all_day:
        if isinstance(dt_or_date, datetime):
            d = dt_or_date.date()
        else:
            d = dt_or_date
        return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    if isinstance(dt_or_date, date) and not isinstance(dt_or_date, datetime):
        return datetime(dt_or_date.year, dt_or_date.month, dt_or_date.day, tzinfo=timezone.utc)
    return dt_or_date.astimezone(timezone.utc)


def normalize_ics_text(s: str | None) -> str | None:
    if s is None:
        return None
    # Unescape ICS text escapes
    out = s.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    out = out.strip()
    return out or None


def parse_categories(ve: dict[str, Any]) -> list[str]:
    """Read ICS CATEGORIES (comma-separated, may appear multiple times)."""
    out: list[str] = []
    for prop in ve.get("CATEGORIES") or []:
        raw = prop.get("value") or ""
        # split on unescaped commas
        parts, cur, escaped = [], [], False
        for ch in raw:
            if escaped:
                cur.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == ",":
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        parts.append("".join(cur))
        for p in parts:
            name = normalize_ics_text(p)
            if name and name not in out:
                out.append(name)
    # RFC 7986 COLOR (CSS color name or #hex), used by some ICS producers
    color = get_prop_value(ve, "COLOR")
    if color:
        name = normalize_ics_text(color)
        if name and name not in out:
            out.append(name)
    return out


# ---------------- Event expansion ----------------

def expand_vevents(
    vevents: list[dict[str, Any]],
    source: dict[str, Any],
    window_start: datetime,
    window_end: datetime,
    default_tz: TZInfo | None = None,
    vtimezones: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    # Collect overrides (RECURRENCE-ID) so we can suppress base instances
    overrides: dict[tuple[str, str], dict[str, Any]] = {}
    masters: list[dict[str, Any]] = []
    for ve in vevents:
        uid = get_prop_value(ve, "UID")
        if not uid:
            continue
        rid = get_prop(ve, "RECURRENCE-ID")
        if rid:
            rid_dt, rid_all_day = parse_ics_dt(rid, default_tz, vtimezones)
            rid_key = to_utc(rid_dt, rid_all_day).isoformat()
            overrides[(uid, rid_key)] = ve
        else:
            masters.append(ve)

    for ve in masters:
        out.extend(expand_one_vevent(ve, source, window_start, window_end, overrides, default_tz=default_tz, vtimezones=vtimezones))
    # Add orphan overrides (rare but possible)
    for (uid, _rid_key), ve in overrides.items():
        out.extend(expand_one_vevent(ve, source, window_start, window_end, {}, default_tz=default_tz, vtimezones=vtimezones, force_instance=True))
    # Dedupe by id (overrides may be added twice)
    seen = set()
    deduped = []
    for e in out:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        deduped.append(e)
    return deduped


def expand_one_vevent(
    ve: dict[str, Any],
    source: dict[str, Any],
    window_start: datetime,
    window_end: datetime,
    overrides: dict[tuple[str, str], dict[str, Any]],
    default_tz: TZInfo | None = None,
    vtimezones: dict[str, dict[str, Any]] | None = None,
    force_instance: bool = False,
) -> list[dict[str, Any]]:
    uid = get_prop_value(ve, "UID")
    if not uid:
        return []
    dtstart_prop = get_prop(ve, "DTSTART")
    if not dtstart_prop:
        return []
    dtstart_raw, all_day = parse_ics_dt(dtstart_prop, default_tz, vtimezones)
    dtend_prop = get_prop(ve, "DTEND")
    duration_prop = get_prop_value(ve, "DURATION")

    if isinstance(dtstart_raw, datetime):
        dtstart = dtstart_raw
    else:
        # all-day date
        dtstart = datetime(dtstart_raw.year, dtstart_raw.month, dtstart_raw.day, tzinfo=timezone.utc)

    if dtend_prop:
        dtend_raw, _ = parse_ics_dt(dtend_prop, default_tz, vtimezones)
        if isinstance(dtend_raw, datetime):
            dtend = dtend_raw
        else:
            dtend = datetime(dtend_raw.year, dtend_raw.month, dtend_raw.day, tzinfo=timezone.utc)
    elif duration_prop:
        dtend = dtstart + parse_ics_duration(duration_prop)
    else:
        # RFC default: 1 day for DATE, same/zero for datetime; use 1h for timed
        dtend = dtstart + (timedelta(days=1) if all_day else timedelta(hours=1))

    duration = dtend - dtstart
    if duration <= timedelta(0):
        duration = timedelta(days=1) if all_day else timedelta(hours=1)
        dtend = dtstart + duration

    summary = clamp_title(normalize_ics_text(get_prop_value(ve, "SUMMARY")))
    location = normalize_ics_text(get_prop_value(ve, "LOCATION"))
    description = normalize_ics_text(get_prop_value(ve, "DESCRIPTION"))
    status = (get_prop_value(ve, "STATUS") or "CONFIRMED").strip().lower()
    url = get_prop_value(ve, "URL")
    last_modified = get_prop_value(ve, "LAST-MODIFIED")

    rrule_prop = get_prop_value(ve, "RRULE")
    exdates = parse_exdates(ve, default_tz, vtimezones)

    instances: list[datetime] = []
    if rrule_prop and not force_instance and _rrulestr is not None:
        try:
            # Build RRULE with DTSTART
            rule = _rrulestr(f"RRULE:{rrule_prop}", dtstart=dtstart)
            # Expand within window (include instances that start before window but overlap)
            # Use a small lookback of duration
            search_start = window_start - duration
            instances = list(rule.between(search_start, window_end, inc=True))
        except Exception:
            instances = [dtstart]
    elif rrule_prop and not force_instance and _rrulestr is None:
        # Fallback: basic RRULE support (FREQ=DAILY/WEEKLY/MONTHLY/YEARLY, INTERVAL, COUNT/UNTIL)
        instances = expand_rrule_basic(dtstart, rrule_prop, window_start - duration, window_end)
    else:
        instances = [dtstart]

    results: list[dict[str, Any]] = []
    for inst_start in instances:
        inst_start_utc = to_utc(inst_start, all_day)
        # skip exdates
        if inst_start_utc in exdates or inst_start in exdates:
            continue
        inst_end = (inst_start + duration)
        inst_end_utc = to_utc(inst_end, all_day)

        # window overlap check
        if not (inst_start_utc < window_end and inst_end_utc > window_start):
            continue

        # override?
        override = overrides.get((uid, inst_start_utc.isoformat()))
        if override is not None:
            # use override event instead
            ov = expand_override_instance(override, source, inst_start_utc, duration, window_start, window_end, default_tz=default_tz, vtimezones=vtimezones)
            if ov:
                results.extend(ov)
            continue

        results.append(
            make_event(
                source=source,
                uid=uid,
                title=summary,
                location=location,
                description=description,
                start_utc=inst_start_utc,
                end_utc=inst_end_utc,
                all_day=all_day,
                original_tz=extract_tzid(dtstart_prop),
                status=status,
                url=url,
                updated_at=last_modified,
            )
        )
    return results


def expand_override_instance(
    ve: dict[str, Any],
    source: dict[str, Any],
    original_start_utc: datetime,
    default_duration: timedelta,
    window_start: datetime,
    window_end: datetime,
    default_tz: TZInfo | None = None,
    vtimezones: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    # For an override, DTSTART is the new start; RECURRENCE-ID was the original
    dtstart_prop = get_prop(ve, "DTSTART")
    if not dtstart_prop:
        return []
    dtstart_raw, all_day = parse_ics_dt(dtstart_prop, default_tz, vtimezones)
    if isinstance(dtstart_raw, datetime):
        dtstart = dtstart_raw
    else:
        dtstart = datetime(dtstart_raw.year, dtstart_raw.month, dtstart_raw.day, tzinfo=timezone.utc)
    dtend_prop = get_prop(ve, "DTEND")
    duration_prop = get_prop_value(ve, "DURATION")
    if dtend_prop:
        dtend_raw, _ = parse_ics_dt(dtend_prop, default_tz, vtimezones)
        dtend = dtend_raw if isinstance(dtend_raw, datetime) else datetime(dtend_raw.year, dtend_raw.month, dtend_raw.day, tzinfo=timezone.utc)
    elif duration_prop:
        dtend = dtstart + parse_ics_duration(duration_prop)
    else:
        dtend = dtstart + default_duration
    start_utc = to_utc(dtstart, all_day)
    end_utc = to_utc(dtend, all_day)
    if not (start_utc < window_end and end_utc > window_start):
        return []
    uid = get_prop_value(ve, "UID") or ""
    return [make_event(
        source=source,
        uid=uid,
        title=clamp_title(normalize_ics_text(get_prop_value(ve, "SUMMARY"))),
        location=normalize_ics_text(get_prop_value(ve, "LOCATION")),
        description=normalize_ics_text(get_prop_value(ve, "DESCRIPTION")),
        start_utc=start_utc,
        end_utc=end_utc,
        all_day=all_day,
        original_tz=extract_tzid(dtstart_prop),
        status=(get_prop_value(ve, "STATUS") or "CONFIRMED").strip().lower(),
        url=get_prop_value(ve, "URL"),
        updated_at=get_prop_value(ve, "LAST-MODIFIED"),
        categories=parse_categories(ve),
        occurrence_start_override=original_start_utc,  # keep identity stable vs base occurrence
    )]


def make_event(
    *,
    source: dict[str, Any],
    uid: str,
    title: str,
    location: str | None,
    description: str | None,
    start_utc: datetime,
    end_utc: datetime,
    all_day: bool,
    original_tz: str | None,
    status: str,
    url: str | None,
    updated_at: str | None,
    categories: list[str] | None = None,
    occurrence_start_override: datetime | None = None,
) -> dict[str, Any]:
    occ_start = (occurrence_start_override or start_utc).replace(microsecond=0)
    start_iso = start_utc.replace(microsecond=0).isoformat()
    end_iso = end_utc.replace(microsecond=0).isoformat()
    source_id = source["id"]
    calendar_id = source.get("calendar_id") or "primary"
    eid = stable_event_id(source_id, calendar_id, uid, occ_start.isoformat())
    return {
        "id": eid,
        "source_id": source_id,
        "calendar_id": calendar_id,
        "uid": uid,
        "title": title,
        "location": location,
        "description": description,
        "start_utc": start_iso,
        "end_utc": end_iso,
        "all_day": all_day,
        "original_tz": original_tz,
        "status": status,
        "url": url,
        "updated_at": updated_at,
        "categories": ",".join(categories or []),
    }


def extract_tzid(prop: dict[str, Any] | None) -> str | None:
    if not prop:
        return None
    return prop.get("params", {}).get("TZID")


def parse_exdates(
    ve: dict[str, Any],
    default_tz: TZInfo | None = None,
    vtimezones: dict[str, dict[str, Any]] | None = None,
) -> set[datetime]:
    out: set[datetime] = set()
    for prop in ve.get("EXDATE", []):
        # may be comma-separated
        params = prop.get("params", {})
        for raw in prop["value"].split(","):
            raw = raw.strip()
            if not raw:
                continue
            fake = {"params": params, "value": raw}
            try:
                dt, is_all_day = parse_ics_dt(fake, default_tz, vtimezones)
                out.add(to_utc(dt, is_all_day))
            except Exception:
                continue
    return out


def parse_ics_duration(value: str) -> timedelta:
    # Minimal ISO-8601 duration parser for common ICS values: PnDTnHnMnS / PnW
    import re
    m = re.fullmatch(r"(?P<sign>[+-])?P(?:(?P<w>\d+)W)?(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<min>\d+)M)?(?:(?P<s>\d+)S)?)?", value.strip())
    if not m:
        return timedelta(0)
    sign = -1 if m.group("sign") == "-" else 1
    weeks = int(m.group("w") or 0)
    days = int(m.group("d") or 0)
    hours = int(m.group("h") or 0)
    mins = int(m.group("min") or 0)
    secs = int(m.group("s") or 0)
    return sign * timedelta(weeks=weeks, days=days, hours=hours, minutes=mins, seconds=secs)


def expand_rrule_basic(dtstart: datetime, rrule: str, window_start: datetime, window_end: datetime) -> list[datetime]:
    # Very small fallback for common feeds when python-dateutil is unavailable.
    # Supports FREQ=DAILY/WEEKLY/MONTHLY/YEARLY with INTERVAL, COUNT, UNTIL.
    parts: dict[str, str] = {}
    for item in rrule.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k.strip().upper()] = v.strip()
    freq = parts.get("FREQ", "").upper()
    interval = int(parts.get("INTERVAL", "1") or "1")
    count = int(parts["COUNT"]) if "COUNT" in parts else None
    until = None
    if "UNTIL" in parts:
        try:
            until_raw = parts["UNTIL"]
            if until_raw.endswith("Z"):
                until = datetime.strptime(until_raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            elif "T" in until_raw:
                until = datetime.strptime(until_raw, "%Y%m%dT%H%M%S").replace(tzinfo=dtstart.tzinfo)
            else:
                until = datetime.strptime(until_raw, "%Y%m%d").replace(tzinfo=dtstart.tzinfo)
        except Exception:
            until = None

    out: list[datetime] = []
    cur = dtstart
    n = 0
    # hard cap to avoid runaway
    hard_cap = 5000
    while n < hard_cap:
        if until and cur > until:
            break
        if count is not None and n >= count:
            break
        if cur >= window_start and cur < window_end:
            out.append(cur)
        # stop early if far past window and no count constraint (but until may exist)
        if cur >= window_end and count is None:
            # for simple frequencies, once past window end we can stop
            break
        n += 1
        cur = _add_interval(cur, freq, interval)
        if cur == dtstart:  # safety
            break
    return out if out else ([dtstart] if (dtstart < window_end and dtstart >= window_start - timedelta(days=1)) else [])


def _add_interval(dt: datetime, freq: str, interval: int) -> datetime:
    if freq == "DAILY":
        return dt + timedelta(days=interval)
    if freq == "WEEKLY":
        return dt + timedelta(weeks=interval)
    if freq == "MONTHLY":
        # add months
        month = dt.month - 1 + interval
        year = dt.year + month // 12
        month = month % 12 + 1
        day = min(dt.day, _days_in_month(year, month))
        return dt.replace(year=year, month=month, day=day)
    if freq == "YEARLY":
        try:
            return dt.replace(year=dt.year + interval)
        except ValueError:
            # Feb 29 -> Feb 28
            return dt.replace(year=dt.year + interval, day=28)
    # unsupported freq
    return dt + timedelta(days=365 * 100)


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    return (nxt - date(year, month, 1)).days
