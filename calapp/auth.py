from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from .config import load_config


GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_DEVICE_CODE_URL = "https://oauth2.googleapis.com/device/code"
GOOGLE_SCOPES = "https://www.googleapis.com/auth/calendar.readonly"

MS_DEVICE_CODE_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode"
MS_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
MS_SCOPES = "offline_access Calendars.Read User.Read"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Authenticate calendar sources and print/store refresh tokens")
    ap.add_argument("provider", choices=["google", "outlook"], help="Provider to authenticate")
    ap.add_argument("--config", default="config.json", help="Path to config.json")
    ap.add_argument("--source", required=True, help="Source id from config to authenticate")
    ap.add_argument("--port", type=int, default=8765, help="Local port for Google loopback redirect")
    ap.add_argument("--write", action="store_true", help="Write refresh_token back into the config file")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    source = next((s for s in cfg.get("sources", []) if s.get("id") == args.source), None)
    if not source:
        print(f"Source not found: {args.source}", file=sys.stderr)
        return 2
    if source.get("type") != args.provider:
        print(f"Source {args.source} is type {source.get('type')!r}, not {args.provider!r}", file=sys.stderr)
        return 2

    if args.provider == "google":
        refresh = auth_google(source, port=args.port)
    else:
        refresh = auth_outlook(source)

    if not refresh:
        print("No refresh_token received.", file=sys.stderr)
        return 1

    print("\nrefresh_token:\n")
    print(refresh)
    print()

    if args.write:
        _write_refresh_token(args.config, args.source, refresh)
        print(f"Saved refresh_token to {args.config} for source '{args.source}'.")

    else:
        print("Add this as refresh_token in your config (or rerun with --write).")

    return 0


def _write_refresh_token(config_path: str, source_id: str, refresh_token: str) -> None:
    data = json.loads(open(config_path, "r", encoding="utf-8").read())
    for s in data.get("sources", []):
        if s.get("id") == source_id:
            s["refresh_token"] = refresh_token
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# ---------------- Google (loopback localhost redirect) ----------------

def auth_google(source: dict, port: int = 8765) -> str | None:
    client_id = source.get("client_id")
    client_secret = source.get("client_secret")
    if not client_id or not client_secret:
        raise SystemExit("Google source requires client_id and client_secret in config")

    redirect_uri = f"http://localhost:{port}/callback"
    state = "calendar-app"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    url = GOOGLE_AUTH_URL + "?" + urlencode(params)

    code_holder: dict[str, str] = {}

    class CB(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            p = urlparse(self.path)
            if p.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(p.query)
            if "error" in qs:
                code_holder["error"] = qs["error"][0]
                msg = f"Auth error: {qs.get('error_description', qs['error'])[0]}"
            elif "code" in qs:
                code_holder["code"] = qs["code"][0]
                msg = "Authorization received. You can close this tab and return to the terminal."
            else:
                msg = "No code received."
            body = f"<html><body><p>{msg}</p></body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    server = HTTPServer(("127.0.0.1", port), CB)
    t = threading.Thread(target=server.handle_request, daemon=True)
    t.start()

    print("Open this URL in a browser to authorize Google Calendar access:\n")
    print(url)
    print(f"\nWaiting for redirect on {redirect_uri} ...")
    t.join(timeout=300)
    server.server_close()

    if code_holder.get("error"):
        raise SystemExit(f"Google auth failed: {code_holder['error']}")
    code = code_holder.get("code")
    if not code:
        raise SystemExit("Timed out waiting for Google authorization.")

    # Exchange code for tokens
    data = urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }).encode("utf-8")
    req = Request(GOOGLE_TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        raise SystemExit(f"Token exchange failed: {e.read().decode('utf-8', errors='replace')}")
    refresh = payload.get("refresh_token")
    if not refresh:
        print("Token response did not include refresh_token. You may need to remove prior consent and retry with prompt=consent.")
        print(json.dumps(payload, indent=2))
    return refresh


# ---------------- Outlook (device code flow - great for headless Pi) ----------------

def auth_outlook(source: dict) -> str | None:
    client_id = source.get("client_id")
    tenant = source.get("tenant", "common")
    if not client_id:
        raise SystemExit("Outlook source requires client_id in config")

    device_url = MS_DEVICE_CODE_URL.format(tenant=tenant)
    token_url = MS_TOKEN_URL.format(tenant=tenant)

    data = urlencode({
        "client_id": client_id,
        "scope": MS_SCOPES,
    }).encode("utf-8")
    req = Request(device_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(req, timeout=20) as resp:
            dc = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        raise SystemExit(f"Device code request failed: {e.read().decode('utf-8', errors='replace')}")

    user_code = dc.get("user_code")
    verification_uri = dc.get("verification_uri") or dc.get("verification_url")
    message = dc.get("message")
    device_code = dc.get("device_code")
    interval = int(dc.get("interval", 5))
    expires_in = int(dc.get("expires_in", 900))

    print()
    if message:
        print(message)
    else:
        print(f"Go to {verification_uri} and enter code: {user_code}")
    print()

    deadline = time.time() + expires_in
    while time.time() < deadline:
        time.sleep(interval)
        body = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id,
            "device_code": device_code,
        }
        if source.get("client_secret"):
            body["client_secret"] = source["client_secret"]
        data = urlencode(body).encode("utf-8")
        req = Request(token_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return payload.get("refresh_token")
        except HTTPError as e:
            err = json.loads(e.read().decode("utf-8", errors="replace") or "{}")
            code = err.get("error")
            if code == "authorization_pending":
                continue
            if code == "slow_down":
                interval += 2
                continue
            if code in ("expired_token", "authorization_declined", "bad_verification_code"):
                raise SystemExit(f"Outlook auth failed: {code} - {err.get('error_description')}")
            # other errors
            raise SystemExit(f"Outlook token poll failed: {err}")

    raise SystemExit("Timed out waiting for Outlook device authorization.")


if __name__ == "__main__":
    raise SystemExit(main())
