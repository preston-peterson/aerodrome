"""
Render all documentation screenshots for the Aerodrome README.

The pages that show aircraft are photographed from the real app: a scratch copy
of this tree, on a history of invented traffic that went through the real
collector (scripts/screenshot_traffic.py). The pages that would show the machine
this runs on (Status, Logs, Performance, Configuration) load their real template
with invented answers instead. Output goes to docs/ and overwrites the PNGs.

Usage (from the repo root, takes about a minute):
    pip install -r requirements-dev.txt
    playwright install chromium
    python3 scripts/screenshots.py

No real aircraft, receiver, home location or watchlist is ever shown. The
traffic follows San Francisco's clock: run it while it's daytime there, or the
sky is half empty.

Map tiles: the dark map needs a CARTO key. Without one the dark tiles say
"API KEY REQUIRED", so set AERODROME_SCREENSHOT_CARTO_KEY in the environment
for the run (it is used for tile requests only: never written to the PNGs,
and the scratch files that carry it are deleted after the run).

To render only some screenshots, name them:
    python3 scripts/screenshots.py live board_radar

To add a new screenshot:
  1. Add a new `screenshot_foo()` function below
  2. Add it to the list in main()
  3. Show it in README.md where it helps
"""
import asyncio
import contextlib
import http.server
import json
import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.async_api import async_playwright

# Playwright's BUNDLED Chromium has no build for some newer Linux distros
# (e.g. Ubuntu 26.04), so `p.chromium.launch()` fails there. On those hosts we
# fall back to driving the flatpak ungoogled-chromium (the same browser the
# mockup render wrapper uses) over the DevTools protocol. No sudo, no extra
# download — just needs the flatpak app installed.
_FLATPAK_CHROMIUM = "io.github.ungoogled_software.ungoogled_chromium"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_flatpak_chromium():
    """Launch headless flatpak chromium with remote debugging; return its CDP
    url once that answers. main() closes it over CDP: ending the `flatpak run`
    process would leave the browser itself running."""
    port = _free_port()
    subprocess.Popen(
        ["flatpak", "run", "--filesystem=/tmp", _FLATPAK_CHROMIUM,
         "--headless=new", f"--remote-debugging-port={port}",
         "--no-first-run", "--no-default-browser-check", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(40):
        try:
            urllib.request.urlopen(f"{url}/json/version", timeout=1).read()
            return url
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("flatpak chromium CDP endpoint never came up")

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------

REPO_ROOT    = Path(__file__).resolve().parent.parent
OUT_DIR      = REPO_ROOT / 'docs'
VERSION      = (REPO_ROOT / 'VERSION').read_text().strip()  # for screenshots
sys.path.insert(0, str(REPO_ROOT))

import yaml  # noqa: E402  (the app's own modules and their needs, from the tree)
import collector  # noqa: E402
import screenshot_traffic as traffic  # noqa: E402
from schema_migrations import apply_schema_migrations  # noqa: E402

NOW       = int(time.time())

# Deterministic seed so chart bars etc. look the same across runs. This is
# cosmetic only — no real data is derived from it.
random.seed(42)

# ---------------------------------------------------------------------------
# Synthetic data
# ---------------------------------------------------------------------------

UI_CFG = {
    "distance_enabled": True,
    "distance_unit": "mi",
    # v3.4.111: ring distances sized to the synthetic fleet (all within
    # ~23 mi of the receiver) so the display board's scope fills the frame
    # instead of huddling every contact inside the innermost default ring.
    "map": {"ring_distances": [8, 16, 24], "show_range_rings": True,
            "carto_api_key": (os.environ.get("AERODROME_SCREENSHOT_CARTO_KEY")
                              or "screenshot-fixture-key")},
    "display": {"wallboard_layout": "ask"},
    "track_link_provider": "airplanes_live",
    # v2.50.24: the harness was missing these — without them the UI's
    # track_link rendering falls through to "—" because it can't look up
    # the provider's URL template. Mirrors the canonical registry in
    # collector.py:TRACK_LINK_PROVIDERS, kept in sync manually (the list
    # changes rarely, and adding a runtime import here would tangle the
    # harness with collector module loading).
    "track_link_providers": {
        "airplanes_live":  {"label": "airplanes.live",  "url": "https://globe.airplanes.live/?icao={HEX_LOWER}",          "reg_required": False},
        "flightaware":     {"label": "FlightAware",     "url": "https://flightaware.com/live/modes/{HEX_UPPER}/redirect", "reg_required": False},
        "flightradar24":   {"label": "Flightradar24",   "url": "https://www.flightradar24.com/data/aircraft/{REG_LOWER}", "reg_required": True},
        "airnavradar":     {"label": "AirNavRadar",     "url": "https://www.airnavradar.com/data/registration/{REG_UPPER}", "reg_required": True},
        "planefinder":     {"label": "PlaneFinder",     "url": "https://planefinder.net/data/aircraft/{REG_UPPER}",      "reg_required": True},
    },
    "track_link_fallback": "airplanes_live",
    "default_military_color": "#ef4444",
    "watchlist_alerts": {
        "enabled": True, "trigger": "live", "effect": "pulse_dot",
        "color": "#f59e0b",
    },
    "emergency_alerts": {
        "enabled": True, "trigger": "continuous_dismissable", "effect": "pulse_dot",
        "color": "#ef4444",
    },
    "stats": {
        "enabled": True, "refresh_interval": 300,
        "timezone": "America/Los_Angeles",
        "track_gap_minutes": 5,
        "cards": {}, "groups": {},
        "new_record_alerts": {
            "enabled": True, "color": "#22c55e",
            "dismiss_after_seconds": 30,
        },
    },
}

def _photo_placeholder_data_uri(top=(26, 34, 54), bottom=None) -> str:
    """A tiny generated 419x280 PNG (flat or vertical-gradient) as a data:
    URI — the photo slots in the docs shots, with no external fetch and
    no real photograph (nothing to attribute, nothing to leak)."""
    import base64
    import struct
    import zlib
    w, h = 419, 280
    bottom = bottom or top
    rows = []
    for y in range(h):
        f = y / (h - 1)
        px = bytes([round(top[i] + (bottom[i] - top[i]) * f) for i in range(3)] + [255])
        rows.append(b'\x00' + px * w)
    raw = b''.join(rows)
    def chunk(tag, data):
        c = struct.pack('>I', len(data)) + tag + data
        return c + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
    ihdr = struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0)
    png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
           + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))
    return 'data:image/png;base64,' + base64.b64encode(png).decode()

# A few sky-toned gradients stand in for the photos: no real photographs.
PHOTO_VARIANT_URIS = [
    _photo_placeholder_data_uri((94, 138, 183), (183, 208, 230)),   # day sky
    _photo_placeholder_data_uri((205, 137, 84), (238, 200, 148)),   # sunset
    _photo_placeholder_data_uri((120, 132, 148), (188, 198, 210)),  # overcast
    _photo_placeholder_data_uri((77, 106, 150), (160, 185, 214)),   # blue hour
]

# --- Status page payload ---------------------------------------------------
STATUS = {
    "overall_ok": True,
    "version": VERSION,
    "timestamp": NOW,
    "components": {
        "receiver": {"ok":True,"url":"http://192.0.2.10:8080/data/aircraft.json","response_ms":45,"error":None},
        "database": {"ok":True,"path":"/opt/aerodrome/aircraft_history.db","size_mb":45.0,
                     "stats":{"all":{"total":185234,"unique":6501},
                              "military":{"total":1452,"unique":89},
                              "watchlist":{"total":234,"unique":12}},
                     "capacity": {
                         "ok": True,
                         "db_size_mb": 45.0,
                         "rows_per_day": 18500,
                         "mb_per_day": 3.0,
                         "bytes_per_row": 170.4,
                         "days_of_data": 10.2,
                         "data_source": "measured",
                         "retention_days": 30,
                         "projected_settled_mb": 90.0,
                         "disk_free_mb": 12400.0,
                         "disk_total_mb": 40960.0,
                         "headroom_ratio": 138.3,
                         "what_if": [
                             {"days": 7,   "projected_mb": 21.0,  "headroom_ratio": 593.0},
                             {"days": 14,  "projected_mb": 42.0,  "headroom_ratio": 296.4},
                             {"days": 30,  "projected_mb": 90.0,  "headroom_ratio": 138.3},
                             {"days": 60,  "projected_mb": 180.0, "headroom_ratio": 69.1},
                             {"days": 90,  "projected_mb": 270.0, "headroom_ratio": 46.1},
                             {"days": 180, "projected_mb": 540.0, "headroom_ratio": 23.0},
                         ],
                         "error": None,
                     },
                     "error":None},
        "collector":      {"ok":True,"last_write_seconds_ago":28,"records_per_sec_5m":4.2,"records_sample_count_5m":1260,"error":None},
        "webserver":      {"ok":True,"host":"0.0.0.0","port":8000,"error":None},
        "hexdb_resolver": {"ok":True,"response_ms":112,"error":None},
    },
    "system": {
        "ok": True, "error": None,
        "uptime_seconds": 186400, "started_at": NOW - 186400,
        "cpu_percent": 12.4,
        "process_cpu_percent": 3.8,
        "cpu_cores": 4,
        "memory": {"used_mb":512, "total_mb":2048, "percent":25.0},
        "disk":   {"used_gb":14.2, "total_gb":40.0, "percent":35.5},
    },
}

# --- Full config used by the config.html screenshots ----------------------
FULL_CONFIG = yaml.safe_load((REPO_ROOT / 'config.yaml.example').read_text())
FULL_CONFIG["receiver"].update(ip="192.0.2.10", latitude=traffic.RECEIVER[0], longitude=traffic.RECEIVER[1])

# --- Log sample for the logs.html screenshot ------------------------------
# Synthesize a realistic-looking log with a mix of DEBUG (most common),
# INFO (periodic), WARNING (occasional), and ERROR (rare) lines so the
# screenshot shows all the severity colors without leaking anything real.
def _build_log_sample(n_lines=220):
    lines = []
    for i in range(n_lines):
        ts = datetime.fromtimestamp(NOW - (n_lines - i) * 45, ZoneInfo(traffic.TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")
        stamp = f"{ts},{i % 1000:03d}"
        if i % 60 == 0:
            lines.append(f"{stamp} [adsb.collector] ERROR: Failed to connect to receiver at http://192.0.2.10:8080 after 3 retries: timeout")
        elif i % 35 == 0:
            lines.append(f"{stamp} [adsb.hexdb] WARNING: hexdb.io rate limit hit, backing off 30s")
        elif i % 8 == 0:
            lines.append(f"{stamp} [adsb.main] INFO: Collector iteration {i+12400}, wrote {random.randint(8, 24)} aircraft to db")
        elif i % 15 == 0:
            lines.append(f"{stamp} [adsb.server] INFO: 127.0.0.1 - GET /api/live HTTP/1.1 - 200 OK ({random.randint(4, 18)} ms)")
        else:
            lines.append(f"{stamp} [adsb.collector] DEBUG: Polling http://192.0.2.10:8080/data/aircraft.json -> 200 OK, {random.randint(6, 18)} aircraft")
    return "\n".join(lines) + "\n"

LOG_SAMPLE = _build_log_sample()
LOG_INFO = {
    "path": "/opt/aerodrome/logs/tracker.log",
    "size_bytes": 2_413_056,
    "line_count": 28_340,
    "mtime": NOW,
    "error": None,
}

# --- Performance diagnostic payload ----------------------------------------
# Designed to look like a moderately busy Pi 4 / USB-SSD install — not
# catastrophic (would look alarming and unrepresentative), not tiny (wouldn't
# showcase the page). 30 days of retention at ~300-400 unique aircraft/day.
# Query timings show a healthy system post-v2.41.9's window-CTE fix (all under
# 150 ms). The diagnostic page looks interesting, not scary.
PERF_DIAG = {
    "ok": True,
    "generated_at": NOW,
    "aerodrome_version": VERSION,
    "sqlite_version": "3.46.0",
    "python_version": "3.12.3",
    "platform": {"system": "Linux", "machine": "aarch64", "processor": "",
                 "release": "6.6.28+rpt-rpi-v8"},
    "storage": {
        "db_file": "/opt/aerodrome/aircraft_history.db",
        "size_bytes": 285 * 1024 * 1024,
        "size_human": "285.0 MB",
        "wal_bytes": 4 * 1024 * 1024,
    },
    "pragmas": {
        "journal_mode": "wal", "page_size": 4096, "page_count": 73_000,
        "cache_size": -2000, "wal_autocheckpoint": 1000,
        "synchronous": 1, "temp_store": 0, "auto_vacuum": 0, "mmap_size": 0,
    },
    "tables": [
        {"name": "all_sightings",       "rows": 1_841_302, "count_ms": 72.4,
         "oldest_ts": NOW - 30 * 86400, "newest_ts": NOW, "span_days": 30.0},
        {"name": "military_sightings",  "rows": 8_214,     "count_ms": 2.1,
         "oldest_ts": NOW - 30 * 86400, "newest_ts": NOW - 1800, "span_days": 30.0},
        {"name": "watchlist_sightings", "rows": 412,       "count_ms": 0.8,
         "oldest_ts": NOW - 25 * 86400, "newest_ts": NOW - 8400, "span_days": 25.0},
        {"name": "seen_aircraft",       "rows": 11_205,    "count_ms": 3.2,
         "oldest_ts": NOW - 210 * 86400, "newest_ts": NOW - 180, "span_days": 210.0},
        {"name": "stats_records",       "rows": 8,         "count_ms": 0.3},
    ],
    "indexes": [
        {"table": "all_sightings",       "name": "idx_all_seen"},
        {"table": "all_sightings",       "name": "idx_all_icao"},
        {"table": "all_sightings",       "name": "idx_all_seen_icao"},
        {"table": "military_sightings",  "name": "idx_mil_seen"},
        {"table": "watchlist_sightings", "name": "idx_watch_seen"},
        {"table": "seen_aircraft",       "name": "idx_seen_first"},
    ],
    "queries": [
        {"label": "live_aircraft (all_sightings seen in last 5 min)",
         "ok": True, "ms": 4.2, "plan": [
             {"detail": "SEARCH all_sightings USING COVERING INDEX idx_all_seen_icao (seen_at>?)"},
         ]},
        {"label": "all_tab_count (DISTINCT icao over last 30d)",
         "ok": True, "ms": 38.7, "plan": [
             {"detail": "USE TEMP B-TREE FOR count(DISTINCT)"},
             {"detail": "SEARCH all_sightings USING COVERING INDEX idx_all_seen_icao (seen_at>? AND seen_at<?)"},
         ]},
        {"label": "military_count (over last 30d)",
         "ok": True, "ms": 1.4, "plan": [
             {"detail": "USE TEMP B-TREE FOR count(DISTINCT)"},
             {"detail": "SEARCH military_sightings USING INDEX idx_mil_seen (seen_at>? AND seen_at<?)"},
         ]},
        {"label": "watchlist_count (over last 30d)",
         "ok": True, "ms": 0.9, "plan": [
             {"detail": "USE TEMP B-TREE FOR count(DISTINCT)"},
             {"detail": "SEARCH watchlist_sightings USING INDEX idx_watch_seen (seen_at>? AND seen_at<?)"},
         ]},
        {"label": "all_tab_page (window CTE, full 30d window)",
         "ok": True, "ms": 142.8, "plan": [
             {"detail": "CO-ROUTINE filtered"},
             {"detail": "  SEARCH all_sightings USING COVERING INDEX idx_all_seen_icao"},
             {"detail": "CO-ROUTINE ranked"},
             {"detail": "  USE TEMP B-TREE FOR ORDER BY (PARTITION BY icao ORDER BY seen_at DESC)"},
             {"detail": "SCAN ranked"},
             {"detail": "USE TEMP B-TREE FOR ORDER BY"},
         ]},
        {"label": "seen_aircraft_total (all-time unique ICAOs)",
         "ok": True, "ms": 0.7, "plan": [
             {"detail": "SCAN seen_aircraft USING COVERING INDEX idx_seen_first"},
         ]},
    ],
    "io_baseline": {
        "bytes_read": 1024 * 1024,
        "elapsed_ms": 12.4,
        "throughput_mb_s": 82.3,
    },
    "hints": [],  # healthy system, no warnings
}

# ---------------------------------------------------------------------------
# What the machine pages are told: the first entry whose key is in the URL.
# Anything not listed gets {}; nothing on those pages reaches the real app.
# ---------------------------------------------------------------------------
MACHINE_ANSWERS = [
    ('/api/ui-config', UI_CFG),
    ('/api/perf/diagnostics', PERF_DIAG),
    ('/api/status', STATUS),
    ('/api/capacity', {"ok": True, "capacity": STATUS["components"]["database"]["capacity"]}),
    ('/api/timezones', {"timezones": []}),
    ('/api/config/db-tuning', {
        "ok": True, "auto_resolves_to": "balanced", "system_memory_gb": 4.0,
        "profiles": {
            "default":      {"cache_mib": 2,   "mmap_mib": 0,   "temp_store": 0},
            "conservative": {"cache_mib": 8,   "mmap_mib": 32,  "temp_store": 2},
            "balanced":     {"cache_mib": 32,  "mmap_mib": 128, "temp_store": 2},
            "aggressive":   {"cache_mib": 64,  "mmap_mib": 256, "temp_store": 2},
            "high_memory":  {"cache_mib": 128, "mmap_mib": 512, "temp_store": 2},
        }}),
    ('/api/config/backups', {"backups": []}),
    ('/api/backup/pre-restore', {"snapshots": []}),
    ('/api/backup/preview', {
        "ok": True, "items": [{"name": "config.yaml", "bytes": 5243}, {"name": "aerodrome.db", "bytes": 846200012}],
        "approximate_total_bytes": 846205255, "warnings": []}),
    ('/api/backup/list-server-side', {
        "ok": True, "count": 1, "total_bytes": 402653184,
        "backups": [{"filename": "aerodrome-backup-20260115-030000.zip",
                     "path": "/opt/aerodrome/.backups/aerodrome-backup-20260115-030000.zip", "bytes": 402653184,
                     "mtime": 1768446000, "sha256": "9f2c41a7d0e3b5c8a1f6e4d2b7c9035e8a6d1f4b2c7e0a93d5b8f16c2e4a7d03"}]}),
    ('/api/config/validate', {"errors": []}),
    ('/api/config', FULL_CONFIG),
    ('/api/diagnostics/slow-queries/recent', {"ok": True, "entries": [], "capacity": 200}),
    ('/api/notifications/recent', {"ok": True, "entries": [], "notifications": []}),
    ('/api/notifications/stats', {"ok": True, "stats": None, "reason": "Nothing sent yet"}),
    ('/api/logs/info', LOG_INFO),
    ('/api/logs/tail', LOG_SAMPLE),
    # Nothing running, no update result, nothing pending, no recovery, no restore.
    ('/api/maintenance/status', {"busy": None, "update": None, "update_pending": None, "config": None, "restore": None}),
]


# ---------------------------------------------------------------------------
# The real app, on invented traffic
# ---------------------------------------------------------------------------

class App:
    """A scratch copy of this tree, its history filled by scripts/screenshot_traffic.py, running."""

    def __init__(self, work, days=traffic.DAYS):
        self.root = Path(work) / "aerodrome"
        files = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                               capture_output=True, check=True).stdout.decode().split("\0")
        for name in files:
            if name and (REPO_ROOT / name).is_file():
                (self.root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / name, self.root / name)
        midnight = datetime.now(ZoneInfo(traffic.TIMEZONE)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        self.sky = traffic.Sky(NOW, days, midnight)
        self.feeder = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._feeder())
        threading.Thread(target=self.feeder.serve_forever, daemon=True).start()
        port = _free_port()
        self.url = f"http://127.0.0.1:{port}"
        self.db = self.root / "history.db"
        cfg = yaml.safe_load((REPO_ROOT / "config.yaml.example").read_text())
        cfg["receiver"].update(ip="127.0.0.1", port=self.feeder.server_port, poll_interval=traffic.POLL,
                               latitude=traffic.RECEIVER[0], longitude=traffic.RECEIVER[1])
        cfg["web"].update(host="127.0.0.1", port=port)
        cfg["data"]["db_file"] = str(self.db)
        cfg.setdefault("map", {}).update(UI_CFG["map"])
        cfg["stats"]["timezone"] = traffic.TIMEZONE
        cfg["watchlist"] = [{"tail": self.sky.ga[0]["r"], "label": "Friend's Cessna"},
                            {"callsign": "JBU", "label": "Brother's airline"},
                            {"model": "SR22", "label": "Any Cirrus SR22"}]
        collector.init_db(str(self.db))
        conn = sqlite3.connect(self.db)
        apply_schema_migrations(conn, VERSION)
        conn.close()
        print(f"  playing {days} days of invented traffic through the collector...")
        traffic.history(self.sky, cfg, midnight - (days - 1) * 86400)
        (self.root / "config.yaml").write_text(yaml.safe_dump(cfg))
        dead = "http://127.0.0.1:9"      # no lookups: the traffic isn't real, and nothing should leave
        env = dict(os.environ, HOME=str(work), AERODROME_NO_UPDATE_CHECK="1", http_proxy=dead, https_proxy=dead,
                   HTTP_PROXY=dead, HTTPS_PROXY=dead, no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
        self.log = open(Path(work) / "app.log", "w")
        self.proc = subprocess.Popen([sys.executable, "main.py", "start"], cwd=self.root, env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(80):
            try:
                self.get("/api/version")
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError(f"the app never answered; see {self.log.name}")
        while not self.get("/api/emergencies")["fill"]["done"]:
            time.sleep(0.5)

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=20) as r:
            return json.load(r)

    def _feeder(app):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(app.sky.aircraft_json(time.time())).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        return Handler

    def busiest(self):
        """The airliner with the most takeoffs and landings in the last day, for the aircraft page."""
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT e.icao FROM airport_events e JOIN seen_aircraft s ON s.icao = e.icao WHERE e.at > ? "
                                "AND s.aircraft_type IN ('B738', 'B739', 'A320', 'E75L') GROUP BY e.icao "
                                "ORDER BY COUNT(*) DESC, e.icao LIMIT 1", (int(time.time()) - 86400,)).fetchone()[0]
        finally:
            conn.close()

    def close(self):
        self.proc.terminate()
        self.proc.wait(20)
        self.feeder.shutdown()
        self.log.close()


APP = None      # set by running()


@contextlib.asynccontextmanager
async def running(days=traffic.DAYS):
    """The app, up with `days` of invented history, and a browser to look at it with."""
    global APP
    with tempfile.TemporaryDirectory(prefix="aerodrome-shots-") as work:
        APP = App(work, days)
        try:
            async with async_playwright() as p:
                try:
                    browser = await p.chromium.launch()
                except Exception:
                    print("  bundled Chromium unavailable; using the flatpak over CDP")
                    browser = await p.chromium.connect_over_cdp(_start_flatpak_chromium())
                try:
                    yield browser
                finally:
                    await (await browser.new_browser_cdp_session()).send("Browser.close")
        finally:
            APP.close()


async def _shoot(browser, path: str, outfile: str, *, viewport: dict = None, ready_fn=None, machine: bool = False,
                 height: int = None):
    """Open one of the app's pages, optionally run a prep function, then
    screenshot. `ready_fn` gets the page object and can click tabs etc.
    `machine`: a page about the computer it runs on, told MACHINE_ANSWERS.
    `height`: how much of a long page to keep."""
    # Dark, like a fresh install on most systems, and on the clock of the place shown.
    page = await browser.new_page(viewport=viewport or {'width': 1600, 'height': 900}, color_scheme='dark',
                                  timezone_id=traffic.TIMEZONE)
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    async def machine_answer(route):
        body = next((v for key, v in MACHINE_ANSWERS if key in route.request.url), {})
        if isinstance(body, str):
            await route.fulfill(body=body, content_type="text/plain")
        else:
            await route.fulfill(json=body)

    async def photo(route):
        hex_code = route.request.url.split("/api/aircraft/")[1].split("/")[0]
        await route.fulfill(json={"ok": True, "found": True, "icao": hex_code, "photo_link": "#", "photographer": "Docs placeholder",
                                  "thumbnail_url": PHOTO_VARIANT_URIS[sum(map(ord, hex_code)) % len(PHOTO_VARIANT_URIS)]})

    async def flight_route(route):
        await route.fulfill(json=APP.sky.route(route.request.url.split("/api/callsign/")[1].split("/")[0]))

    if machine:
        await page.route("**/api/**", machine_answer)
    else:
        await page.route("**/api/aircraft/*/photo*", photo)
        await page.route("**/api/callsign/*/route*", flight_route)
    await page.goto(APP.url + path)
    await page.wait_for_timeout(1500)
    if ready_fn:
        await ready_fn(page)
    if machine and not height:      # the window as tall as the page: the Save bar stays at the bottom
        await page.set_viewport_size({'width': page.viewport_size['width'],
                                      'height': await page.evaluate("document.documentElement.scrollHeight")})
        await page.wait_for_timeout(300)
    clip = {'x': 0, 'y': 0, 'width': page.viewport_size['width'], 'height': height} if height else None
    await page.screenshot(path=str(OUT_DIR / outfile), full_page=True, clip=clip)
    await page.close()
    if errors:
        print(f"  ! errors in {outfile}:")
        for e in errors[:3]:
            print(f"      {e}")
    return OUT_DIR / outfile


# ---------------------------------------------------------------------------
# One function per screenshot. To add a new one: copy this pattern, add the
# function name to the list at the bottom of main(), and reference the new
# image in README.md.
# ---------------------------------------------------------------------------

async def screenshot_live(browser):
    return await _shoot(browser, '/', 'screenshot-live.png', ready_fn=_close_up)

async def _close_up(p):
    """The Live map, on the traffic around the bay rather than on everything in range,
    and the list dragged wide enough for every column."""
    await p.evaluate("localStorage.setItem('liveListW', '1045px'); setRadarDock('right')")
    await p.wait_for_timeout(300)
    await p.evaluate("_radar.map.setView([37.56, -122.13], 10)")
    await p.wait_for_timeout(2500)      # map tiles

def _tab(name, wait=1200):
    async def ready(p):
        await p.evaluate(f"go('{name}')")
        await p.wait_for_timeout(wait)
    return ready

async def screenshot_watchlist(browser):
    return await _shoot(browser, '/', 'screenshot-watchlist.png', viewport={'width': 1600, 'height': 900}, ready_fn=_tab('watchlist'), height=900)

async def screenshot_military(browser):
    return await _shoot(browser, '/', 'screenshot-military.png', viewport={'width': 1600, 'height': 900}, ready_fn=_tab('military'), height=900)

async def screenshot_emergencies(browser):
    return await _shoot(browser, '/', 'screenshot-emergencies.png', viewport={'width': 1400, 'height': 700}, ready_fn=_tab('emergencies'))

async def screenshot_search(browser):
    """Search with a type, a word and a date: what the filter chips are for."""
    async def ready(p):
        await _tab('search', 300)(p)
        await p.fill('#searchInput', 'B738 today')
        await p.evaluate("runSearch()")
        await p.wait_for_timeout(1200)
    return await _shoot(browser, '/', 'screenshot-search.png', viewport={'width': 1600, 'height': 900}, ready_fn=ready, height=900)

async def screenshot_stats(browser):
    """Stats tab with every section expanded — needs a tall viewport."""
    return await _shoot(browser, '/', 'screenshot-stats.png', viewport={'width': 1400, 'height': 1800}, ready_fn=_tab('stats', 2500))

async def screenshot_status(browser):
    return await _shoot(browser, '/status', 'screenshot-status.png', machine=True)

async def screenshot_config(browser):
    return await _shoot(browser, '/config', 'screenshot-config.png', machine=True,
                         viewport={'width': 1400, 'height': 700})

async def screenshot_config_database(browser):
    """v2.50.24: Configuration page, Database tab. Shows the SQLite tuning
    profile dropdown (v2.50.13) and the auto-resolve status note (v2.50.14)
    that surfaces what 'Auto' picks for the running hardware. The status
    note is rendered after a /api/config/db-tuning fetch resolves, so we
    wait for the placeholder text to be replaced before snapping."""
    async def ready(p):
        await p.evaluate("switchTab('data')")
        # Auto-resolve fetch is async; the placeholder reads "Loading
        # auto-resolve info…" until it returns. Wait for that to flip
        # so the screenshot captures the populated state. The mock
        # harness intercepts /api/config/db-tuning below to provide a
        # stable response.
        await p.wait_for_function(
            "() => { const e=document.getElementById('dbTuningStatus'); "
            "return e && !e.textContent.includes('Loading'); }",
            timeout=3000,
        )
    return await _shoot(browser, '/config', 'screenshot-config-database.png', machine=True,
                         viewport={'width': 1400, 'height': 700},
                         ready_fn=ready)

async def screenshot_config_alerts(browser):
    """Configuration page, Alerts tab: the Watchlist and Emergencies tabs' alerts."""
    async def ready(p):
        await p.evaluate("switchTab('alerts')")
        await p.wait_for_timeout(400)
    return await _shoot(browser, '/config', 'screenshot-config-alerts.png', machine=True,
                         viewport={'width': 1400, 'height': 960},
                         ready_fn=ready)

async def screenshot_config_backup(browser):
    """v2.50.24: Configuration page, Backup & Restore tab. Shows the
    pre-restore safety-snapshot section added in v2.50.6 alongside the
    config auto-backup retention controls from v2.50.9."""
    async def ready(p):
        await p.evaluate("switchTab('backup')")
        # Backup & Restore loads a few fetches (config backups, pre-restore
        # snapshots, full backup status) — give them a beat to populate.
        await p.wait_for_timeout(800)
    return await _shoot(browser, '/config', 'screenshot-config-backup.png', machine=True,
                         viewport={'width': 1400, 'height': 700},
                         ready_fn=ready)

async def screenshot_config_stats(browser):
    """Configuration page with the Stats tab selected — shows the
    auto-refresh, timezone, and Continuous-track-gap controls."""
    async def ready(p):
        # Click the Stats tab. The page's switchTab() is globally defined.
        await p.evaluate("switchTab('stats')")
        await p.wait_for_timeout(400)
    return await _shoot(browser, '/config', 'screenshot-config-stats.png', machine=True,
                         viewport={'width': 1400, 'height': 700},
                         ready_fn=ready)

async def screenshot_config_notifications(browser):
    """v2.67.2: Configuration page, Notifications tab. Added to the harness
    so the public README screenshot can be regenerated with synthetic
    data — the previous hand-captured version showed the old "ADS-B
    Aerodrome" branding and a real LAN IP that should never appear in
    distribution images."""
    async def ready(p):
        await p.evaluate("switchTab('notifications')")
        # Notifications tab fetches the local-ntfy server status — give it
        # a moment so the section finishes laying out.
        await p.wait_for_timeout(800)
    return await _shoot(browser, '/config', 'screenshot-config-notifications.png', machine=True,
                         viewport={'width': 1400, 'height': 700},
                         ready_fn=ready)

async def screenshot_export(browser):
    """Live tab with the Export dropdown open."""
    async def ready(p):
        await _close_up(p)
        await p.evaluate("""
            () => {
                const btns = Array.from(document.querySelectorAll('.export-dropdown, .export-menu-toggle'));
                if (btns.length) { btns[0].click(); return; }
                const exp = Array.from(document.querySelectorAll('button, .btn'))
                    .find(b => (b.textContent || '').toLowerCase().includes('export'));
                if (exp) exp.click();
            }
        """)
        await p.wait_for_timeout(400)
    return await _shoot(browser, '/', 'screenshot-export.png',
                         ready_fn=ready)

async def screenshot_docs(browser):
    """Documentation viewer — lands on the README tab."""
    async def ready(p):
        # Give the markdown renderer a beat after the fetch resolves
        await p.wait_for_timeout(600)
    return await _shoot(browser, '/documentation', 'screenshot-docs.png',
                         viewport={'width': 1400, 'height': 1100}, ready_fn=ready, height=1100)

async def screenshot_about(browser):
    """v3.4.18: dedicated /about page. Static content (project description,
    license, OSS credits) — no fetched data to wait for beyond the standard
    header version pill."""
    return await _shoot(browser, '/about', 'screenshot-about.png',
                         viewport={'width': 1400, 'height': 700})

async def screenshot_logs(browser):
    """Log viewer with the sample tail loaded."""
    async def ready(p):
        await p.wait_for_timeout(600)
    return await _shoot(browser, '/logs', 'screenshot-logs.png', machine=True,
                         viewport={'width': 1400, 'height': 1000}, ready_fn=ready)


async def screenshot_performance(browser):
    """Performance diagnostics page — renders the standard v2.41.11+ header,
    the auto-run diagnostic results, and all four sections (storage, tables,
    indexes, queries, SQLite + system). Needs a tall viewport because the
    page is long on a real install with 6 indexes + 6 query rows."""
    async def ready(p):
        # The diagnostic auto-runs on page load. Give it a beat to render.
        await p.wait_for_timeout(900)
    return await _shoot(browser, '/performance', 'screenshot-performance.png', machine=True,
                         viewport={'width': 1400, 'height': 700},
                         ready_fn=ready)


async def screenshot_setup_guide(browser):
    """Notifications setup wizard modal — the four-step guide shown to new
    users. Opened by clicking the 'Setup guide' button on the Notifications
    config tab (which calls showOnboardingModal())."""
    async def ready(p):
        # Get to the Notifications tab, then fire the modal directly.
        await p.evaluate("switchTab('notifications')")
        await p.wait_for_timeout(500)
        # Call the modal opener directly — more reliable than finding the
        # button since the button may be hidden until further UI state is
        # ready. The function is globally defined in config.html.
        opened = await p.evaluate("""
            () => {
                if (typeof showOnboardingModal === 'function') {
                    showOnboardingModal();
                    return true;
                }
                return false;
            }
        """)
        if not opened:
            print("    ! showOnboardingModal() not available in scope")
        await p.wait_for_timeout(700)
    return await _shoot(browser, '/config', 'screenshot-setup-guide.png', machine=True,
                         viewport={'width': 1200, 'height': 1000},
                         ready_fn=ready, height=1000)


async def screenshot_aircraft_details(browser):
    """The page of an airliner that comes and goes here: its flights, takeoffs
    and landings, and the last day's track colored by altitude."""
    async def ready(p):
        await p.wait_for_timeout(3500)      # map tiles, the track, the photo
    return await _shoot(browser, f'/aircraft/{APP.busiest()}', 'screenshot-aircraft-details.png',
                        viewport={'width': 1400, 'height': 1100}, ready_fn=ready, height=2300)

async def screenshot_airport(browser):
    async def ready(p):
        await p.wait_for_timeout(3000)
    return await _shoot(browser, '/airport/KSFO', 'screenshot-airport.png', viewport={'width': 1400, 'height': 1000}, ready_fn=ready, height=2060)


# --- The display board (/board), one shot per layout. 1920x1080 is its design
# target (a wall TV). The extra settle time lets the routes and photos arrive.
# The radar shot is captured "awake" (body.mouse forced) so the docs show the
# on-map control set; the others stay asleep — the clean kiosk look.
async def _screenshot_board(browser, query: str, outfile: str, awake: bool = False, size=(1920, 1080)):
    async def ready(p):
        await p.wait_for_timeout(2500)
        await p.evaluate("for (const m of Object.values(_maps)) m.map.setView([37.56, -122.13], 10.25)")
        await p.wait_for_timeout(2000)
        if awake:
            await p.evaluate("document.body.classList.add('mouse')")
            await p.wait_for_timeout(400)
    return await _shoot(browser, f'/board?{query}', outfile, viewport={'width': size[0], 'height': size[1]}, ready_fn=ready)

async def screenshot_board_radar(browser):
    return await _screenshot_board(browser, 'mode=radar', 'screenshot-board-radar.png',
                                   awake=True)

async def screenshot_board_flight(browser):
    return await _screenshot_board(browser, 'mode=board', 'screenshot-board-flight.png')

async def screenshot_board_hybrid(browser):
    return await _screenshot_board(browser, 'mode=hybrid', 'screenshot-board-hybrid.png')

async def screenshot_board_airport(browser):
    return await _screenshot_board(browser, 'mode=board&airport=KSFO', 'screenshot-board-airport.png', size=(1280, 560))


async def main():
    print(f"Rendering screenshots to {OUT_DIR}/ ...")
    renderers = [
        screenshot_live,
        screenshot_watchlist,
        screenshot_military,
        screenshot_emergencies,
        screenshot_search,  # v2.77.0
        screenshot_stats,
        screenshot_status,
        screenshot_config,
        screenshot_config_database,
        screenshot_config_alerts,
        screenshot_config_backup,
        screenshot_config_stats,
        screenshot_config_notifications,
        screenshot_export,
        screenshot_docs,
        screenshot_about,
        screenshot_logs,
        screenshot_performance,
        screenshot_setup_guide,
        screenshot_aircraft_details,
        screenshot_airport,
        screenshot_board_radar,
        screenshot_board_flight,
        screenshot_board_hybrid,
        screenshot_board_airport,
    ]
    wanted = sys.argv[1:]
    if wanted:
        by_name = {fn.__name__[len('screenshot_'):]: fn for fn in renderers}
        unknown = [w for w in wanted if w not in by_name]
        if unknown:
            raise SystemExit(f"unknown screenshot(s): {', '.join(unknown)}; "
                             f"choose from: {', '.join(by_name)}")
        renderers = [by_name[w] for w in wanted]
    async with running() as browser:
        few = asyncio.Semaphore(4)
        async def render(fn):
            async with few:
                out = await fn(browser)
            print(f"  ✓ {out.name} ({out.stat().st_size:,} bytes)")
        await asyncio.gather(*(render(fn) for fn in renderers if fn is not screenshot_docs))
        if screenshot_docs in renderers:        # last: the README on it shows the others
            for png in OUT_DIR.glob("screenshot-*.png"):
                shutil.copy2(png, APP.root / "docs" / png.name)
            await render(screenshot_docs)
    print(f"Done. {len(renderers)} screenshots written.")


if __name__ == '__main__':
    asyncio.run(main())
