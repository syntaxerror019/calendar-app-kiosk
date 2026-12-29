# Calendar App (lightweight aggregated calendar)

A small, self-hosted calendar display that aggregates events from multiple sources into one modern month view.

- **Sources supported:** ICS URLs (Google Calendar public/secret ICS links, Outlook published ICS, iCloud/other ICS feeds), Google Calendar API (OAuth), Microsoft Outlook/365 (Microsoft Graph, device-code OAuth)
- **UI:** month grid + “Today / selected day” agenda panel
- **Backend:** Python (stdlib) + SQLite cache
- **Designed for low-power devices** (e.g. Raspberry Pi Zero 2W): one process, static frontend, periodic polling

## How it works

- A background sync loop polls each configured source every N minutes.
- Events are normalized (UTC + timezone/all-day preserved) and stored in a local SQLite DB.
- The web UI reads only the local API (`/api/month`, `/api/day`) and renders the calendar.
- If a source fails, cached events remain visible and the source is marked unhealthy in status.

### Sync details by source

- **ICS:** HTTP GET with `If-None-Match`/`If-Modified-Since` when available. ICS is treated as a snapshot feed, so the app parses the feed and replaces events in the configured time window. Recurring events (RRULE) are expanded into the window (basic built-in expansion; `python-dateutil` improves RRULE support if installed).
- **Google:** OAuth refresh token -> access token. Uses Google Calendar API `events.list` with `singleEvents=true` (recurrence expanded). Stores `nextSyncToken` for incremental sync; falls back to full window resync if the token expires.
- **Outlook (Graph):** OAuth refresh token via device-code flow. Uses `calendarView` for an expanded window view and primes a delta link for incremental updates when possible. Falls back to window resync when needed.

## Quick start (ICS-only, easiest)

1. **Create config**

   ```bash
   cp config.example.json config.json
   ```

2. **Add an ICS URL** (examples below) and set `"enabled": true`.

3. **Run the app**

   ```bash
   python3 -m calapp --config config.json --db data/calendar.db
   ```

4. Open <http://localhost:8080>

The app creates the SQLite DB automatically.

## Configuration

See `config.example.json`. Key fields:

- `host` / `port`: bind address for the web server
- `display_timezone`: `"local"` or an IANA timezone like `"America/New_York"` (set explicitly so all sources display in one consistent timezone; `"local"` uses the host machine's timezone)
- `display_mode`: `"auto"` (dark from 7 PM to 7 AM in `display_timezone`, light otherwise), `"dark"` (always dark), or `"light"` (always light). Switches automatically on the 60-second display refresh; no buttons or interaction.
- `oled_shift_minutes`: gently shifts the whole display by 0–2 pixels on this interval to reduce static-image burn-in on OLED screens (default `15`; set `0` to disable).
- `category_colors`: optional map of ICS category name → hex color (e.g. `{"Kids": "#8b4fc9"}`) to control the right-edge category indicator. Without it, color words in the category name (`Purple Category`, `Red`, etc.) or a stable color per custom name are used.
- `sync_interval_minutes`: poll interval per source
- `sources[].timeout_seconds`: optional HTTP read timeout for ICS sources (default 45s; retries twice on timeout)
- `window_days_back` / `window_days_forward`: how far to pull/expand events
- `sources[]`: list of calendar sources

### Source types

#### ICS

```json
{
  "id": "personal-ics",
  "name": "Personal",
  "type": "ics",
  "color": "#4f8cff",
  "enabled": true,
  "url": "https://.../calendar.ics"
}
```

Where to get an ICS URL:
- **Google Calendar:** Calendar settings -> “Integrate calendar” -> *Secret address in iCal format* (or public ICS if public)
- **Outlook.com:** Settings -> Calendar -> Shared calendars -> Publish a calendar -> ICS link
- **Microsoft 365/Outlook:** publish/share an ICS link if available (org policies vary), or use the Outlook Graph connector below

#### Google Calendar (OAuth)

Requires a Google Cloud OAuth client (Desktop app). Add a source:

```json
{
  "id": "work-google",
  "name": "Work (Google)",
  "type": "google",
  "color": "#34a853",
  "enabled": true,
  "calendar_id": "primary",
  "client_id": "....apps.googleusercontent.com",
  "client_secret": "..."
}
```

Then authenticate to obtain a refresh token:

```bash
python3 -m calapp.auth google --config config.json --source work-google --write
```

This opens a local browser auth flow and writes `refresh_token` back into `config.json`.

#### Outlook / Microsoft 365 (Graph, device code)

Create an Azure app registration (Mobile & desktop app) with delegated Graph permission `Calendars.Read` (and `offline_access`). Add a source:

```json
{
  "id": "work-outlook",
  "name": "Work (Outlook)",
  "type": "outlook",
  "color": "#7c5cff",
  "enabled": true,
  "calendar_id": "primary",
  "client_id": "YOUR_AZURE_APP_CLIENT_ID",
  "tenant": "common"
}
```

Authenticate (headless-friendly device code flow):

```bash
python3 -m calapp.auth outlook --config config.json --source work-outlook --write
```

The terminal will show a code/URL to open on another device.

## Running on a Raspberry Pi (kiosk-style)

Example systemd service (adjust paths/user):

```ini
[Unit]
Description=Calendar App
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/pi/calendar-app
ExecStart=/usr/bin/python3 -m calapp --config /home/pi/calendar-app/config.json --db /home/pi/calendar-app/data/calendar.db
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

### Minimal-resource kiosk on a Pi Zero 2W (512 MB RAM)

Use **Pi OS Lite (32-bit)** + WebKitGTK's `surf` instead of Chromium (Chromium can use 300–500 MB and swap on a Zero 2W; `surf` + Xorg + Matchbox + this Python backend typically totals ~150–220 MB).

```bash
sudo apt update
sudo apt install -y xinit xauth xserver-xorg-core xserver-xorg-video-fbdev \
  matchbox-window-manager surf fonts-liberation curl
```

Enable console auto-login (`sudo raspi-config` → System Options → Boot / Auto Login → Console Autologin), then put this in `~/.bash_profile`:

```sh
[ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ] && exec startx
```

And create `~/.xinitrc`:

```sh
xset s off -dpms
xsetroot -solid "#0d1014"
matchbox-window-manager -use_titlebar no -use_cursor no &
# wait until the local calendar backend is up
until curl -fsS http://127.0.0.1:8080/api/health >/dev/null 2>&1; do sleep 1; done
exec surf -F -K http://127.0.0.1:8080
```

`-F` starts fullscreen and `-K` enables kiosk mode (no keyboard shortcuts or right-click). The display refreshes itself every 60 seconds; to pick up frontend changes, restart `surf` or reboot. The backend has no external runtime dependencies and serves all fonts/images locally, so the screen needs no internet once synced.

To check headroom after boot: `free -h` and `ps -eo rss,comm --sort=-rss | head`.

### OLED burn-in prevention

This display runs 24/7 with mostly static elements, so a few precautions matter on an OLED panel:

1. **Turn brightness down to the lowest comfortable level** — this is by far the biggest factor. On Pi DSI/touchscreen panels: `sudo sh -c 'echo 40 > /sys/class/backlight/rpi_backlight/brightness'` (range 10–255); on HDMI monitors use the monitor's own brightness/OSD setting.
2. **Pixel shift is built in:** `oled_shift_minutes` (default `15`) moves the entire UI by 0–2 whole pixels through a 4-step pattern, so no text or border sits on the exact same pixels indefinitely. Integer shifts keep text crisp.
3. **Avoid high brightness + high contrast:** the dark palette uses a soft charcoal background (`#13171c` / `#1b2027`) rather than pure black/white extremes, and auto dark/light switching at 7 AM / 7 PM changes the static pattern twice a day.
4. **Blank the screen briefly on a schedule.** Add this to `~/.xinitrc` (before `exec surf ...`) to turn the panel fully off for 2 minutes every 6 hours, which discharges all pixels evenly:

   ```sh
   (while true; do
     sleep 6h
     xset dpms force off
     sleep 2m
     xset dpms force on
   done) &
   ```

   For a Raspberry Pi DSI display, use `vcgencmd display_power 0` / `vcgencmd display_power 1` instead of `xset dpms`. If your panel ignores DPMS, dimming it for a few minutes via the backlight is the next best thing.

Check `config.example.json` for the new option.

## Notes / limitations

- Read-only view (no event creation/editing).
- ICS recurrence support is built-in for common cases; installing `python-dateutil` is recommended for full RRULE correctness:
  ```bash
  python3 -m pip install python-dateutil
  ```
- The app stores OAuth refresh tokens in `config.json` if you use `--write`; protect file permissions (`chmod 600 config.json`).
- For best “it just works” on locked-down calendars, ICS is the lowest-friction option; Google/Outlook connectors are included for direct API sync.
- Event left bar + tinted background show which **calendar source** the event came from (blue = Outlook, green = Google by default); a thin **right bar** shows the event's ICS **category/color label** when present (e.g. Outlook's "Purple Category"). Category names are read from `CATEGORIES` in the ICS feed; note that Outlook's published ICS shares category *names*, not the assigned color swatch, so color words in the name or `category_colors` in `config.json` determine the right-bar color.
- Holiday watermark fonts in `static/fonts/` are open-source Google Fonts (SIL OFL 1.1); holiday artwork in `static/holiday-bg/` comes from Noto Emoji 2D PNGs (Apache 2.0). Both are bundled locally so the display needs no internet at render time.

## Development

Project layout:

```text
calapp/           # backend (config, db, sync, connectors, server)
static/           # frontend (index.html, styles.css, app.js)
config.example.json
```

Useful commands:

```bash
python3 -m calapp --config config.json --db data/calendar.db   # run server + sync
python3 -m calapp --config config.json --db data/calendar.db --sync-once
python3 -m calapp --config config.json --db data/calendar.db --no-sync
```
