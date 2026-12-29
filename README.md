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
- `oled_shift_minutes`: gently shifts the whole display by 0–2 pixels on this interval (default `15`; set `0` to disable). Harmless on an LCD, and useful if you ever move the display to an OLED.
- `category_colors`: optional map of ICS category name → hex color (e.g. `{"Kids": "#8b4fc9"}`) to control the right-edge category indicator. Without it, color words in the category name (`Purple Category`, `Red`, etc.) or a stable color per custom name are used.
- `category_rules`: optional map of keyword → hex color matched against event titles/descriptions (e.g. `{"#purple": "#8b4fc9"}`) as a fallback for feeds that strip ICS categories/colors.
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
# Keep the LCD awake: disable screensaver, blanking, and DPMS power-off
xset s off
xset s noblank
xset -dpms

xsetroot -solid "#0d1014"
matchbox-window-manager -use_titlebar no -use_cursor no &
# wait until the local calendar backend is up
until curl -fsS http://127.0.0.1:8080/api/health >/dev/null 2>&1; do sleep 1; done
exec surf -F -K http://127.0.0.1:8080
```

`-F` starts fullscreen and `-K` enables kiosk mode (no keyboard shortcuts or right-click). The display refreshes itself every 60 seconds; to pick up frontend changes, restart `surf` or reboot. The backend has no external runtime dependencies and serves all fonts/images locally, so the screen needs no internet once synced.

To check headroom after boot: `free -h` and `ps -eo rss,comm --sort=-rss | head`.

### Keeping the LCD from turning off

X11's screensaver/DPMS will blank an idle kiosk display after a few minutes. The three `xset` lines at the top of `~/.xinitrc` above prevent that on every boot:

```sh
xset s off
xset s noblank
xset -dpms
```

You can run the same commands over SSH to wake an already-blanked display without rebooting:

```sh
DISPLAY=:0 xset s off
DISPLAY=:0 xset s noblank
DISPLAY=:0 xset -dpms
```

If the panel still goes dark, check your monitor's own power-saving/sleep setting (HDMI monitors often have an independent OSD timer) and any Pi display power management (`vcgencmd display_power 1` for DSI panels). Brightness is hardware/OSD-controlled: on Pi DSI panels, `sudo sh -c 'echo 40 > /sys/class/backlight/rpi_backlight/brightness'` (range 10–255); on HDMI monitors use the monitor's buttons.

## Notes / limitations

- Read-only view (no event creation/editing).
- ICS recurrence support is built-in for common cases; installing `python-dateutil` is recommended for full RRULE correctness:
  ```bash
  python3 -m pip install python-dateutil
  ```
- The app stores OAuth refresh tokens in `config.json` if you use `--write`; protect file permissions (`chmod 600 config.json`).
- For best “it just works” on locked-down calendars, ICS is the lowest-friction option; Google/Outlook connectors are included for direct API sync.
- Event left bar + tinted background show which **calendar source** the event came from (blue = Outlook, green = Google by default); a thin **right bar** shows an event's **category/color** when available.
- **Why Outlook/Gmail colors often don't show up:** ICS (RFC 5545) has no standard color field, and both Outlook's published ICS link and Google's public/private ICS link omit event colors and labels entirely (Outlook's published feed also strips `CATEGORIES`, even if you set a purple category in Outlook). When a feed *does* include `CATEGORIES` or RFC 7986 `COLOR`, the right bar picks it up automatically. Otherwise, to color individual events without OAuth, add a tag to the event title/description (e.g. `#purple`) and map it in `config.json`:
  ```json
  "category_rules": { "#purple": "#8b4fc9", "#kids": "#d46a24" }
  ```
  To read native Outlook categories or Google event colors, you would need to switch that source to the OAuth connector (requires app credentials and OAuth setup).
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
