from __future__ import annotations

import hashlib
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        # treat naive as UTC (caller should avoid this)
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso_dt(value: str) -> datetime:
    # Handles RFC3339/ISO8601 like 2025-01-02T03:04:05Z or with offset
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    # date-only
    if len(v) == 10:
        d = date.fromisoformat(v)
        return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        # ambiguous; assume UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_date_ymd(value: str) -> date:
    return date.fromisoformat(value.strip())


def month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    if month == 12:
        end = date(year + 1, 1, 1)
    else:
        end = date(year, month + 1, 1)
    return start, end


CATEGORY_COLORS: list[tuple[str, str]] = [
    ("purple", "#8b4fc9"),
    ("violet", "#8b4fc9"),
    ("lavender", "#9b6fd6"),
    ("pink", "#d24f92"),
    ("magenta", "#c247a6"),
    ("red", "#c83b3b"),
    ("orange", "#d46a24"),
    ("yellow", "#c28d16"),
    ("gold", "#c28d16"),
    ("green", "#00b03a"),
    ("teal", "#1f8a8a"),
    ("cyan", "#238fa8"),
    ("blue", "#0047ff"),
    ("navy", "#0047ff"),
    ("brown", "#8a5a32"),
    ("grey", "#6e7785"),
    ("gray", "#6e7785"),
]
FALLBACK_CATEGORY_PALETTE = ["#8b4fc9", "#d46a24", "#1f8a8a", "#c83b3b", "#c28d16", "#d24f92"]


def category_color(names: list[str] | str | None, overrides: dict[str, str] | None = None) -> str | None:
    """Pick a stable accent color for an ICS category (Outlook/Google color label).

    Exact overrides from config win, then color words in the name, then a stable
    hash-based palette for arbitrary custom category names.
    """
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",") if n.strip()]
    if not names:
        return None
    overrides = overrides or {}
    for name in names:
        key = name.strip().lower()
        if key in overrides:
            return overrides[key]
        if key.startswith("#") and len(key) in (4, 7):
            try:
                int(key[1:], 16)
                return key
            except ValueError:
                pass
    for name in names:
        key = name.lower()
        for word, color in CATEGORY_COLORS:
            if word in key:
                return color
    key = names[0].strip().lower()
    return FALLBACK_CATEGORY_PALETTE[sum(key.encode("utf-8")) % len(FALLBACK_CATEGORY_PALETTE)]


def category_from_rules(
    title: str | None,
    description: str | None,
    rules: dict[str, str] | None = None,
) -> str | None:
    """Optional keyword -> color rules for ICS feeds that strip categories/colors.

    Matches case-insensitively against the event title and description, longest
    keyword first, so tags like ``#purple`` or ``Kids`` can drive the right bar.
    """
    if not rules:
        return None
    haystack = ((title or "") + "\n" + (description or "")).lower()
    for keyword in sorted(rules, key=len, reverse=True):
        if keyword and keyword.lower() in haystack:
            return rules[keyword]
    return None


def month_grid_bounds(year: int, month: int, week_start: int = 6) -> tuple[date, date]:
    """Return (grid_start, grid_end_exclusive) covering the full month view.
    week_start: 0=Monday, 6=Sunday (Python's weekday() convention, Monday=0..Sunday=6).
    Defaults to Sunday to match the calendar header.
    """
    first, next_month = month_bounds(year, month)
    # weekday(): Monday=0..Sunday=6
    delta = (first.weekday() - week_start) % 7
    grid_start = first - timedelta(days=delta)
    # 6 rows * 7 days = 42 cells
    grid_end = grid_start + timedelta(days=42)
    # ensure full month is covered (it always is with 42, but keep logic explicit)
    if grid_end < next_month:
        grid_end = grid_end + timedelta(days=7)
    return grid_start, grid_end


def day_bounds_local(d: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start_local = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def range_bounds_local(start_d: date, end_d_exclusive: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start_local = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0, tzinfo=tz)
    end_local = datetime(end_d_exclusive.year, end_d_exclusive.month, end_d_exclusive.day, 0, 0, 0, tzinfo=tz)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


WINDOWS_TZ_TO_IANA: dict[str, str] = {
    "UTC": "UTC",
    "Coordinated Universal Time": "UTC",
    "tzone://Microsoft/Utc": "UTC",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Pacific Standard Time": "America/Los_Angeles",
    "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix",
    "Central Standard Time": "America/Chicago",
    "US Central Standard Time": "America/Chicago",
    "Eastern Standard Time": "America/New_York",
    "US Eastern Standard Time": "America/New_York",
    "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Warsaw",
    "Romance Standard Time": "Europe/Paris",
    "India Standard Time": "Asia/Kolkata",
    "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "New Zealand Standard Time": "Pacific/Auckland",
}


def tz_from_name(name: str | None) -> ZoneInfo | None:
    """Resolve an IANA or Windows/Microsoft timezone name to ZoneInfo."""
    if not name:
        return None
    clean = str(name).strip().strip('"')
    try:
        return ZoneInfo(clean)
    except Exception:
        pass
    iana = WINDOWS_TZ_TO_IANA.get(clean)
    if iana:
        try:
            return ZoneInfo(iana)
        except Exception:
            return None
    # Strip common "tzone://Microsoft/" prefix if present
    if clean.startswith("tzone://Microsoft/"):
        tail = clean[len("tzone://Microsoft/"):]
        iana = WINDOWS_TZ_TO_IANA.get(tail)
        if iana:
            try:
                return ZoneInfo(iana)
            except Exception:
                return None
    return None


def get_display_tz(config: dict[str, Any]) -> ZoneInfo:
    tz_name = config.get("display_timezone", "local")
    if not tz_name or tz_name == "local":
        local = datetime.now().astimezone().tzinfo
        if isinstance(local, ZoneInfo):
            return local
        # fallback: try env
        import os
        env_tz = os.environ.get("TZ")
        if env_tz:
            try:
                return ZoneInfo(env_tz)
            except Exception:
                pass
        return ZoneInfo("UTC")
    return ZoneInfo(str(tz_name))


def stable_event_id(source_id: str, calendar_id: str, uid: str, start_utc_iso: str) -> str:
    raw = f"{source_id}|{calendar_id}|{uid}|{start_utc_iso}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def clamp_title(title: str | None) -> str:
    t = (title or "").strip()
    return t or "(No title)"


def safe_str(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        return s or None
    return str(v)


def dt_to_local_iso(dt_utc_iso: str, tz: ZoneInfo) -> str:
    dt = parse_iso_dt(dt_utc_iso)
    return dt.astimezone(tz).isoformat()


def date_for_event(event: dict[str, Any], tz: ZoneInfo) -> str:
    """Return the local display date (YYYY-MM-DD) for an event's start."""
    if event.get("all_day"):
        # All-day: start_utc is stored as UTC midnight of the date; display by the UTC date
        # (ICS/Google/Outlook all-day semantics are date-based).
        dt = parse_iso_dt(event["start_utc"])
        return dt.date().isoformat()
    dt = parse_iso_dt(event["start_utc"]).astimezone(tz)
    return dt.date().isoformat()


def local_date_str(now_utc: datetime | None, tz: ZoneInfo) -> str:
    now = now_utc or utc_now()
    return now.astimezone(tz).date().isoformat()
