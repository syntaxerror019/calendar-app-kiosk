from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path

from .config import load_config
from .db import Database
from .sync import SyncManager
from .server import run_server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lightweight aggregated calendar display (ICS/Google/Outlook)")
    ap.add_argument("--config", default="config.json", help="Path to config.json")
    ap.add_argument("--db", default="data/calendar.db", help="Path to SQLite database")
    ap.add_argument("--static-dir", default="static", help="Path to static frontend directory")
    ap.add_argument("--host", default=None, help="Override bind host")
    ap.add_argument("--port", type=int, default=None, help="Override bind port")
    ap.add_argument("--no-sync", action="store_true", help="Do not start background sync (serve cached data only)")
    ap.add_argument("--sync-once", action="store_true", help="Sync once and exit (no server)")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    cfg["_config_path"] = str(Path(args.config).resolve())
    if args.host:
        cfg["host"] = args.host
    if args.port:
        cfg["port"] = args.port

    # Resolve static dir relative to config file location if not absolute
    static_dir = Path(args.static_dir)
    if not static_dir.is_absolute():
        # try cwd first, then relative to repo root (this file's parent/..)
        if not static_dir.exists():
            repo_static = Path(__file__).resolve().parent.parent / args.static_dir
            if repo_static.exists():
                static_dir = repo_static

    db = Database(args.db)
    db.upsert_sources(cfg.get("sources", []))

    sync = SyncManager(cfg, db)

    if args.sync_once:
        sync.sync_now()
        print("Sync complete.")
        return 0

    if not args.no_sync:
        sync.start()

    def _handle_sig(_sig, _frame):
        print("\nShutting down...")
        sync.stop()
        try:
            db.close()
        except Exception:
            pass
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        run_server(cfg, db, static_dir, sync_manager=sync)
    finally:
        sync.stop()
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
