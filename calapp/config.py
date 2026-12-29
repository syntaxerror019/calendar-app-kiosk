from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "0.0.0.0",
    "port": 8080,
    "display_timezone": "local",  # "local" or IANA name like "America/New_York"
    "display_mode": "auto",  # "auto" (dark 7pm-7am), "dark", or "light"
    "oled_shift_minutes": 15,  # gently shift static pixels to reduce OLED burn-in (0 = off)
    "sync_interval_minutes": 10,
    "window_days_back": 45,
    "window_days_forward": 185,
    "sources": [],
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"Config file not found: {p}. Copy config.example.json to config.json and edit it."
        )
    with p.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("Config root must be a JSON object")
    cfg = _deep_merge(DEFAULT_CONFIG, data)
    cfg["sources"] = _normalize_sources(cfg.get("sources", []))
    _validate(cfg)
    return cfg


def _normalize_sources(sources: Any) -> list[dict[str, Any]]:
    if not isinstance(sources, list):
        raise ValueError("config.sources must be a list")
    out = []
    for i, src in enumerate(sources):
        if not isinstance(src, dict):
            raise ValueError(f"config.sources[{i}] must be an object")
        s = dict(src)
        s.setdefault("enabled", True)
        s.setdefault("color", _default_color(i))
        s.setdefault("name", s.get("id") or f"Source {i+1}")
        s.setdefault("calendar_id", "primary")
        s.setdefault("tenant", "common")
        # normalize type
        if "type" in s and isinstance(s["type"], str):
            s["type"] = s["type"].lower().strip()
        out.append(s)
    return out


def _default_color(i: int) -> str:
    palette = [
        "#4f8cff", "#34a853", "#fbbc04", "#ea4335", "#7c5cff",
        "#00a3a3", "#ff7a59", "#5f6368",
    ]
    return palette[i % len(palette)]


def _validate(cfg: dict[str, Any]) -> None:
    for key in ("port", "sync_interval_minutes", "window_days_back", "window_days_forward"):
        val = cfg.get(key)
        if not isinstance(val, int) or val < 0:
            raise ValueError(f"config.{key} must be a non-negative integer")
    if cfg["port"] == 0 or cfg["port"] > 65535:
        raise ValueError("config.port must be between 1 and 65535")
    if cfg["sync_interval_minutes"] < 1:
        cfg["sync_interval_minutes"] = 1
    mode = str(cfg.get("display_mode", "auto")).lower().strip()
    if mode not in {"auto", "dark", "light"}:
        raise ValueError("config.display_mode must be one of: auto, dark, light")
    cfg["display_mode"] = mode
    ids = set()
    for i, src in enumerate(cfg.get("sources", [])):
        sid = src.get("id")
        stype = src.get("type")
        if not sid or not isinstance(sid, str):
            raise ValueError(f"config.sources[{i}].id is required")
        if sid in ids:
            raise ValueError(f"Duplicate source id: {sid}")
        ids.add(sid)
        if stype not in {"ics", "google", "outlook"}:
            raise ValueError(
                f"config.sources[{i}].type must be one of: ics, google, outlook (got {stype!r})"
            )
        if stype == "ics" and not src.get("url"):
            raise ValueError(f"config.sources[{i}].url is required for ics sources")
        if stype == "google":
            for k in ("client_id", "client_secret"):
                if not src.get(k):
                    raise ValueError(f"config.sources[{i}].{k} is required for google sources")
        if stype == "outlook":
            if not src.get("client_id"):
                raise ValueError(f"config.sources[{i}].client_id is required for outlook sources")
