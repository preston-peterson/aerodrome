# Aerodrome
<!-- Version: 3.4.217 -->

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Platform: Linux (Debian, Fedora, Arch, openSUSE)](https://img.shields.io/badge/platform-Linux-orange.svg)](https://www.linux.org/)

Aerodrome turns your home ADS-B receiver into a dashboard you'd actually
leave open. It's not a replacement for FlightAware — it shows you _your_
sky, indexed and searchable, without the cloud account or the ads.

![Stats tab](docs/screenshot-stats.png)

## What it is

Aerodrome is a self-hosted web dashboard for your personal ADS-B receiver.
Point it at readsb, dump1090, tar1090, or anything that exposes a JSON
aircraft feed, and it turns the raw stream into something worth leaving
open on a second monitor: live aircraft, a personal watchlist,
auto-detected military traffic, full-text search across every aircraft
your receiver has ever seen, a rich Stats tab, and optional push
notifications to your phone.

It's open-source under MIT, runs on anything from a Raspberry Pi to a
spare x86 box, and keeps your data on your own machine. It needs no
account anywhere; the few things it looks up on the internet are listed
under [What Aerodrome doesn't have, and what it looks up](#what-aerodrome-doesnt-have-and-what-it-looks-up).

## What it isn't

It's not a global tracker. The big commercial sites pool data from
thousands of receivers worldwide; Aerodrome only shows what your antenna
hears. That's deliberate — your sky, indexed the way you care about it,
without an account or a subscription.

It's also not a polished product. Aerodrome started as a bash script that
pinged my phone when a military aircraft flew over, and grew from there.
Every feature exists because someone — usually me, sometimes a user
running on a Pi near a busy airport — hit a specific frustration and
wanted a fix. The throughline is "build the tool you want to use
yourself, not the product you'd pitch."

## The six tabs

![Live tab](docs/screenshot-live.png)

**Live.** What's in the sky right now, refreshed every few seconds: a
list (ICAO, callsign, type, the year it was built, altitude, speed,
distance, with military aircraft highlighted, watchlist entries tagged,
and planes using the FAA's privacy addresses tagged PIA) beside a live
radar map that draws each aircraft by its type and altitude, with trails, range
rings, optional weather radar and the airports around you. Click a plane
for a panel with its owner, route, where it took off, how old it is, live
telemetry and a photo. Click an airport's code for its takeoffs and landings today, and
from there its own page: a year of takeoffs and landings, its busiest
hours, runway use and who visits.

![An airport's page](docs/screenshot-airport.png)

Type an airport's code (KDFW or DFW) in the Live tab's Airport box, or use
the buttons on its panel, to see only the aircraft arriving there or leaving
it. Departures are the planes your receiver saw take off from it. Arrivals
come in two kinds: "on approach", lined up and descending toward it in the
last few minutes, and "expected", a flight that usually lands there at about
this time and is heading that way, often 15 to 20 minutes ahead. Both are
learned from the takeoffs and landings your receiver has recorded, so nothing
is looked up, and arrivals are offered only at airports where it has seen
enough landings; at the rest the filter shows departures.

![Watchlist tab](docs/screenshot-watchlist.png)

**Watchlist.** Aircraft you've flagged to follow. Add by ICAO, callsign
prefix, or a substring match on aircraft type (so "cirrus" catches every
Cirrus); click an entry to edit it. Tabs badge when there's a watchlist
aircraft currently in the air, optionally with a configurable flash effect.

**Military.** Auto-detected military flights based on hex-range rules,
callsign prefixes (RCH, NAVY, ARMY...), and special-aircraft lists.
Special categories (AWACS, refueling, VIP transport, etc.) get their own
labels where applicable.

![Emergencies tab](docs/screenshot-emergencies.png)

**Emergencies.** Every time a plane in range squawked 7700 (general
emergency), 7600 (radio failure) or 7500 (hijack), kept for good. Each one
says when, how long, and what the plane did next: where it landed, the code
it went back to, or that it left range still on it. The tab is red while
one is happening, and pulses after a new one until you open it (you choose
how, or turn it off).

**Stats.** Today's counts, the takeoffs and landings your receiver saw at
each nearby airport, all-time records, aircraft-type breakdown,
hourly activity histogram, "first time seen" list, 7-day unique-aircraft
chart, watchlist frequency, and a polar coverage rose showing which
compass directions your antenna pulls best. Most cards drill down — click
any extreme value or list row to see the specific aircraft behind it.

![Search tab](docs/screenshot-search.png)

**Search.** Full-text search across every aircraft your receiver has
ever seen, going back as far as your retention window allows. Type a
callsign, ICAO, type, country, or operator. Use parser tokens like
`today`, `last:7d`, `hour:14`, `distance:50-100`, `military`,
`watchlist`, `commercial`, `helicopter`, `emergency` or `7700` for the
planes that squawked one, or a nearby airport's code
(`KDFW` or `DFW`) for a link to its page. Sortable columns, date-range
presets, page-size control, CSV export, and shareable hash URLs.
Each aircraft has its own page: its history, its takeoffs and landings, a
map of where it has flown, and a list of its flights. Pick one to see it on
its own and play it back, with its altitude, speed and heading as it goes.

## The display board

![Display board — hybrid layout](docs/screenshot-board-hybrid.png)

Open `/board` on any screen you want to leave running — an FBO lounge, an
office, a hangar — and Aerodrome becomes a full-screen wall display: no
menus, big type readable from across the room, a live clock, and automatic
recovery if the receiver or browser hiccups. Three layouts, chosen per
screen: a full-screen **radar wall**, an airport-arrivals-style **flight
board** with a photo of each aircraft (below), and a **hybrid** pairing the
radar with an auto-rotating photo rail of the closest aircraft (above) — tap a
card for its details, or swipe/scroll to step back to one that just rotated
away (rotation pauses while you browse). The
radar layouts are fully interactive — drag, pinch, and zoom (touch screens
work out of the box) with the Live map's control set, tap any plane for a
slide-out card with its photo, operator, route, and live telemetry, and the
view snaps back to its home framing after a few idle minutes so a wandering
zoom never strands the kiosk. The first visit shows a picker;
`/board?mode=radar|board|hybrid` skips it for kiosk autostart, and a 1080p
TV on a Raspberry Pi is all the hardware it needs. Add `airport=KDFW` to show
only that airport's arrivals and departures (`&show=arrivals` for one side);
the flight-board layout then reads like an airport's arrivals screen.

![Display board — flight-board layout](docs/screenshot-board-flight.png)

![Display board — one airport's arrivals and departures](docs/screenshot-board-airport.png)

## Architecture

```
┌─────────────────┐       ┌─────────────────────┐       ┌──────────────┐
│  ADS-B Receiver │──────▶│  Aerodrome host     │◀──────│  Browser     │
│  (readsb, etc.) │ HTTP  │  (Python + SQLite)  │ HTTP  │  (laptop or  │
│  serves JSON    │       │                     │       │   phone)     │
└─────────────────┘       └─────────────────────┘       └──────────────┘
```

Three moving parts in one Python process:

- **Collector** — polls your receiver every 60 seconds, classifies each
  aircraft, looks up its owner, registration and type (hexdb.io, and your
  receiver's own aircraft database), notes takeoffs and landings at nearby
  airports, and appends rows to SQLite (WAL mode, so reads and writes
  don't contend).
- **Web server** — FastAPI + Uvicorn, serves the dashboard and its JSON
  API, and looks up routes and photos when they're shown. Listens on every
  network interface, port 8000, by default (`web.host`, `web.port`).
- **Notifier** — optional. Push notifications via [ntfy](https://ntfy.sh)
  (self-hosted or the public relay) with cooldowns and rate limits so a
  busy hour doesn't spam your phone.

## Project structure

The repository. The release download leaves out the test files and the
release tooling (marked `export-ignore` in `.gitattributes`).

```
aerodrome/
├── main.py                       entrypoint — wires up collector + web + notifier
├── updater.py                    update guard: staged apply, swap, automatic rollback (stdlib only)
├── auto_update.py                automatic updates: when a scheduled run is due, what the last one did
├── python_support.py             the oldest Python Aerodrome runs on, and when each version's security fixes end
├── release_signature.py          is this the release that was signed? (checks only, stdlib only)
├── atomic_io.py                  crash-safe small-file writes (temp + fsync + rename)
├── config_io.py                  all-or-nothing config.yaml writes, last-good, startup recovery
├── restore_io.py                 full-backup restore: checked and staged, switched in at startup, rolled back if it won't load
├── collector.py                  ADS-B polling, classification, hexdb enrichment, SQLite writes
├── server.py                     FastAPI app — dashboard pages + the JSON API
├── mcp_server.py                 AI apps: the /mcp address and its read-only lookups, off unless turned on
├── notifier.py                   ntfy push notifications with cooldowns
├── search.py                     Search-tab query language and ranking
├── tzwindow.py                   local days, hours and clock changes, in one place
├── type_classes.py               engine class of each aircraft type (generated), for the record ceilings
├── faa_types.py                  US planes' types from the FAA registry, when the receiver's lookup is wrong or empty
├── schema_migrations.py          forward-only DB migrations, runs on startup
├── config_validator.py           config.yaml validation (Settings saves, imports)
├── capacity.py                   disk and growth projection helpers
├── distance.py                   haversine + unit conversion
├── categorize.py                 military / watchlist / civil classification
├── countries.py                  ICAO range → country lookup
├── designators.py                aircraft type and operator decoders
├── hexdb_resolver.py             registration lookup (hexdb.io client)
├── route_resolver.py             callsign → flight-route lookup (adsb.lol client)
├── airports.py                   the airports near the receiver, for the maps' airport layer
├── airport_events.py             the takeoffs and landings the receiver sees, live and filled in from history
├── flights.py                    each aircraft's sightings split into flights, for the flight counts and the aircraft page's list and replay
├── emergencies.py                the emergency squawks seen so far and how each one ended, for the Emergencies tab
├── flightaware.py                optional FlightAware AeroAPI route lookups, with a monthly limit
├── photo_resolver.py             aircraft photo lookup (planespotters.net client)
├── slow_query_log.py             query-timing instrumentation
├── ntfy_installer.py             local ntfy server status + install/configure/remove (through the helper)
├── privhelper.py                 the one module that runs sudo (system helper, restart, rules read)
├── config.yaml.example           shipped template for config.yaml
├── requirements.txt              runtime dependencies (pinned compatible-with)
├── requirements-dev.txt          screenshot harness + PDF builder deps
├── install.sh                    setup script (venv, systemd unit, system helper + sudoers rule; --privileges-only)
├── uninstall.sh                  symmetric removal (--purge / --keep)
├── bump-version.sh               release tooling — version + CHANGELOG + PDF rebuild
├── VERSION                       single line, the canonical version string
├── templates/                    HTML pages served by server.py
├── static/                       CSS, JS, the bundled fonts, map library, aircraft shapes, airport list
├── scripts/
│   ├── bootstrap.sh              curl-installable one-line setup (see Install)
│   ├── aerodrome-helper          root-owned system helper (install.sh installs it to /usr/local/libexec/aerodrome/)
│   ├── recover-sudoers.sh        permissions refresh: hands off to install.sh --privileges-only
│   ├── package-release.sh        produces the release zip (self-verified; --verify)
│   ├── sign-release.sh           signs that zip with the maintainer's key and writes its .sha256
│   ├── publish-release.sh        publishes + verifies a GitHub Release (--check-only pre-push)
│   ├── check_release_zip.py      proves zip == git archive of a commit/tree; maintainer-path denylist
│   ├── check_installers.py       installer-consistency release gate
│   ├── check_components.py       release gate — packages and bundled Leaflet checked for known security problems (--refresh)
│   ├── check_faa_data.py         release gate — the lists built from the FAA registry are under 30 days old (--refresh)
│   ├── build_overview_pdf.py     rebuilds docs/Aerodrome_Overview.pdf
│   ├── screenshots.py            takes docs/*.png: the real app, playing invented traffic
│   ├── screenshot_traffic.py     the invented traffic
│   ├── gen_type_classes.py       rebuilds type_classes.py from a local copy of ICAO DOC 8643
│   ├── gen_faa_types.py          rebuilds faa_types.csv from the FAA aircraft registry and ICAO DOC 8643
│   ├── gen_type_shapes.py        draws the map's aircraft silhouettes (static/shapes/, shapes-data.js)
│   ├── build_airports.py         rebuilds static/airports.json + airport-info.json from OurAirports (public domain)
│   ├── type_dims.csv             wingspan, length and engine count per type, from the FAA's public table
│   ├── shape_coverage.py         release gate — which aircraft types have a silhouette
│   ├── admin_audit.py            Playwright check of the admin pages' header strip
│   ├── tech_debt_audit.py        advisory tech-debt report
│   └── check_docs.py             advisory drift detector
├── tools/
│   └── synthetic_feeder/         demo-mode synthetic ADS-B feeder (v3.1.0)
│       ├── generator.py          fleet simulation — deterministic ICAOs, motion model
│       ├── serve.py              HTTP server — serves /data/aircraft.json
│       ├── seed_watchlist.py     install-time demo-watchlist seeder
│       └── backfill.py           generate historical sightings for testing
├── docs/                         user-facing documentation, screenshots, PDF
├── .github/                      issue templates, PR template
├── test_aerodrome_helper.py      unit tests — the system helper on a fake root (ntfy, feeder, kill points, health)
├── test_airport_events.py        unit tests — takeoffs and landings: detector, fill-in, retention, endpoints
├── test_airports.py              unit tests — the airport list: build, nearby airports, endpoint, setting
├── test_api_reference.py         unit tests — API.md covers every route and query parameter; /docs off
├── test_auto_update.py           unit tests — automatic updates: schedule, results, whole runs through the apply
├── test_backup_restore.py        unit tests — staged restore, startup switch + rollback, kill points
├── test_bootstrap.py             installer tests — bootstrap.sh in a stub sandbox
├── test_bump_version.py          release tests — bump-version.sh gates, check, re-run, PDF
├── test_categorize.py            unit tests — military/civil classification
├── test_check_components.py      release tests — the component security gate and its refresh
├── test_check_faa_data.py        release tests — the FAA registry age gate and its refresh
├── test_check_installers.py      release tests — installer-consistency gate
├── test_check_release_zip.py     release tests — zip checker, package + publish scripts
├── test_collector_recovery.py    unit tests — demo feeder port recovery through the helper
├── test_collector_state.py       unit tests — the Status page's Collector card: why writes stopped
├── test_collector_upkeep.py      tests — retention batches, lookup indexes, notification timing
├── test_config_page_b4b.py       unit tests — Settings-page recovery notice, save and upload refusals (static)
├── test_config_page_b4c.py       unit tests — Backup & restore page: problem list, restore notices, Cancel, Put this back (static)
├── test_config_write_safety.py   unit tests — all-or-nothing config writes, recovery, private files
├── test_cyan_fill_text.py        unit tests — text on a cyan fill stays readable
├── test_designators.py           unit tests — aircraft type and operator decoders
├── test_destructive_endpoints.py unit tests — switch-to-real + watchlist-history deletes
├── test_emergencies.py           unit tests — the emergency history: rule, collector, fill-in, how it ended, schema v25
├── test_emergency_alerts.py      unit tests — emergency alerts: the tab's count, the phone message, settings, retired settings
├── test_faa_types.py             unit tests — US planes' types from the FAA registry: rule, generator, history fix, endpoints
├── test_feed_owner.py            unit tests — the receiver's registration and owner: schema v20, write and read paths
├── test_flightaware.py           unit tests — FlightAware client: lookups, monthly limit, key state
├── test_flight_routes.py         unit tests — FlightAware route history: schema v19, write and read paths
├── test_flightaware_wiring.py    unit tests — FlightAware key masking, route endpoint, watchlist alert route
├── test_frontend_browser.py      tests — real pages in Chromium with scripted answers: hangs, failures, late replies
├── test_icao_hex.py              unit tests — ICAO hex ingest validation
├── test_install_sh.py            installer tests — install.sh + recover-sudoers.sh under stub sudo
├── test_main_status.py           unit tests — `main.py status`, the terminal summary
├── test_maintenance_locks.py     unit tests — one maintenance operation at a time, backups leave nothing behind
├── test_map_carto_key.py         unit tests — map.carto_api_key validation
├── test_mcp_server.py            unit tests — AI apps: the protocol, every lookup, nothing private in an answer
├── test_migration_v7.py          unit tests — schema migration v7
├── test_ntfy_installer_helper.py unit tests — every ntfy entry point goes through the helper
├── test_ntfy_yaml.py             unit tests — notification-server settings (validation, server.yml, restore, Notifications tab, message cache)
├── test_perf_table_sizes.py      unit tests — Performance page table sizes are measured on request
├── test_photo_resolver.py        unit tests — photo enrichment cache logic
├── test_poll_robustness.py       unit tests — collector poll resilience to bad records
├── test_preflight.py             unit tests — startup config validation
├── test_privhelper.py            unit tests — the one sudo caller: argv, errors told apart in any language
├── test_python_support.py        unit tests — supported Python versions, and refusing a release that needs a newer one
├── test_release_signature.py     unit tests — release signatures: Ed25519, altered trees, the copy in bootstrap.sh
├── test_request_limits_offload.py unit tests — request-size caps, the upload gate, handlers off the event loop
├── test_route_resolver.py        unit tests — route enrichment + current-leg inference
├── test_schema_migrations.py     unit tests — migration framework
├── test_search.py                unit tests — search query language
├── test_search_windows.py        tests — date windows, names, card and drill parity
├── test_tzwindow.py              unit tests — local days, hours and clock changes
├── test_type_shapes.py           unit tests — aircraft silhouettes: table, dimensions and shipped files agree
├── test_watchlist_tail.py        tests — watchlist entries by tail number
├── test_search_v2_91_tokens.py   unit tests — search token grammar (v2.91 additions)
├── test_service_account.py       unit tests — no privileged call names an account or a group
├── test_session_track.py         unit tests — session-aware track stitching
├── test_startup_rollup_backfill.py unit tests — rollup backfills before migrations, the gate
├── test_stats_drills.py          unit tests — Stats detail-panel drill queries
├── test_stats_most_seen.py       unit tests — all-time most-seen stats card
├── test_stats_records.py         unit tests — speed and altitude ceilings, record self-heal, Today's cards
├── test_status_and_lookups.py    unit tests — health summary, no-owner and offline lookups, clock after boot
├── test_sudoers_boundary.py      unit tests — what the v6 rules grant (sudo's matching) and deny
├── test_sudoers_gate_contract.py unit tests — Updates-page sudoers gate + refresh commands
├── test_text_shades.py           unit tests — red, amber and green text shades
├── test_type_code.py             unit tests — aircraft type code (feed vs hexdb fallback)
├── test_uninstall.py             installer tests — uninstall.sh removal rules
├── test_update_apply.py          unit tests — staged update apply, boot guard, rollback, kill points
├── test_update_retire.py         unit tests — files earlier releases left behind are retired on update
├── test_updates_modal_commands.py unit tests — Updates-page refresh command (static)
├── test_updates_page_b4a.py      unit tests — Updates-page update states and wording (static)
├── test_web_hardening.py         unit tests — Host allowlist + input sanitising
├── README.md                     this file
├── CHANGELOG.md                  per-release entries, bottom-up additions
├── CONTRIBUTING.md               bug-report checklist, why PRs are disabled
├── SECURITY.md                   vulnerability reporting and threat model
├── ARCHITECTURE.md               deeper architectural notes for forkers
├── DEVELOPMENT.md                local-development setup and testing
├── API.md                        endpoint reference
└── LICENSE                       MIT
```

## Install

You need:

- An ADS-B receiver on your network serving an `aircraft.json` endpoint
  (readsb, dump1090-fa, tar1090, PiAware — anything compatible)
- A Linux host with systemd and one of: apt-get (Debian/Ubuntu/Raspberry Pi OS),
  dnf (Fedora/RHEL/Rocky/Alma), pacman (Arch/Manjaro), or zypper (openSUSE).
  All four families are tier-1 supported as of v3.2.0.
- Python 3.10+ (installed automatically by the bootstrap if missing)

Don't have a receiver yet but want to see what Aerodrome looks like
populated? When the bootstrap reaches the **Real receiver or demo
mode?** prompt, pick option **[2] Demo mode**. The bootstrap installs
a small synthetic feeder alongside Aerodrome itself, so the dashboard
comes alive with 50 simulated aircraft, watchlist hits, and the
occasional emergency squawk — no receiver needed. When you're ready
for the real thing, an in-app wizard at **Configuration → Demo →
Switch to real receiver** walks through the transition. See the
[Demo mode](docs/INSTALL.md#demo-mode-v310) section in INSTALL.md for
details. (Scripted installs can pass `--demo` to skip the menu and go
straight to a demo install non-interactively.)

One command:

```bash
bash <(curl -fsSL https://install.aerodromeadsb.com)
```

The bootstrap detects your platform, installs prerequisites (`unzip`,
plus Python's venv module — separately packaged on Debian-family,
bundled into the main python3 package on Fedora/Arch/openSUSE),
downloads the latest release zip from GitHub Releases, verifies its
SHA256 checksum and its signature, prompts you to pick real-receiver
or demo mode, prompts for the bare minimum config (receiver IP/port,
lat/lon, distance unit), and hands off to the bundled `install.sh` to
create a Python venv, install the systemd service, and start it. The
whole thing typically takes under a minute. When it finishes, open
`http://your-host:8000/` in a browser and visit
**gear menu → Configuration** to adjust the timezone, set up a
watchlist, enable push notifications, and configure the rest — no
terminal or YAML editing required.

After the initial install, future releases install with one click from
the `/updates` page in the dashboard — also no terminal or zip-handling
required.

<details>
<summary>Manual install (alternative)</summary>

If you'd rather inspect the bootstrap before running it, install
offline, or pin to a specific release version:

```bash
# Download a release zip from
#   https://github.com/preston-peterson/aerodrome/releases
# (or git clone the repo)

unzip aerodrome-v*.zip
cd aerodrome-v*/

# Edit config.yaml — set receiver.ip to your ADS-B receiver's address;
# set receiver.lat / receiver.lon if you want the Distance column populated.
$EDITOR config.yaml

# Install. Creates a Python venv, sets up the systemd service, and starts it.
chmod +x install.sh
./install.sh
```

The bootstrap script itself is at `scripts/bootstrap.sh` in the zip;
you can also run it directly from a local copy with `--from-zip <path>`
to install from a zip you've already downloaded:

```bash
bash scripts/bootstrap.sh --from-zip ~/Downloads/aerodrome-vX.Y.Z.zip
```

Run with `--help` for the full list of flags (receiver settings,
prefix path, version pin, non-interactive mode, etc.).

</details>

For more — updating, configuring, troubleshooting, hardware sizing,
remote access — see **[docs/INSTALL.md](docs/INSTALL.md)**.

## Hardware sizing, briefly

ADS-B traffic varies a lot by location. What counts is how many
aircraft your receiver hears at once and how often Aerodrome checks for
them (once a minute by default), more than how many fly past in a day.
Three rough tiers:

- **Quiet** (most home receivers): Raspberry Pi 4 with any SD card.
  Everything is fast.
- **Moderate** (a high, clear antenna in busy airspace): Raspberry Pi 4
  with an SD card still works well. The Stats page takes a few seconds
  to open.
- **Busy** (a far-reaching antenna in very busy airspace, especially
  when checking more often than once a minute): Raspberry Pi 4 with 4 GB
  of memory and a USB SSD in place of the SD card, or a faster computer
  such as a Raspberry Pi 5 or a small PC. On an SD card Aerodrome still
  records every aircraft, but the Stats page can take 20 seconds to open.

Not sure? After a day, the Status page shows **Daily growth**: under
100k rows a day is quiet, 100k-300k moderate, over 300k busy.

Aerodrome ships a built-in `/performance` page that measures your actual
system — DB size, query timings, disk throughput — and prints
auto-generated hints. Measurement first; no guessing.

Fuller guidance and concrete examples in
**[docs/INSTALL.md](docs/INSTALL.md)**.

## What Aerodrome doesn't have, and what it looks up

No cloud account. No user tracking. No telemetry. No ads. No subscription.
No analytics SDK. No "premium features." No agreement to sign. It runs
on your hardware and keeps your data there.

It does look a few things up on the internet. By default it asks
hexdb.io for an aircraft's owner and registration, adsb.lol for its
route, and planespotters.net for a photo; those requests carry the
aircraft's ICAO code or callsign, never your location or anything about
you. It checks GitHub once a month for a new release, and installs one
only when you click Apply or turn on automatic updates. Your browser
loads the map tiles from OpenStreetMap or CARTO. The fonts and the map
library ship with Aerodrome. Weather radar (RainViewer), FlightAware
routes, push notifications and AI apps stay off until you set them up.
An AI app you connect sends what it looks up to the company that runs
it; Configuration → AI apps says what that includes.

Route lookups can be turned off with `display.show_routes`, and the
update check with `updates.github.enabled`.

## Project status

Aerodrome is a one-person project I work on for fun. The code is here
because it might be useful to someone else with a home ADS-B receiver
and similar tastes — not because I'm building a product or a community.

What that means in practice:

- **Bug reports are welcome.** File an issue if something is broken;
  I'll usually get to it eventually. Best-effort, no SLA, no promises.
- **Pull requests are disabled at the repository level.** Aerodrome is
  built the way one person wants it built. If you want to take it
  somewhere different, the MIT license invites you to fork freely —
  that's a feature, not a problem.
- **Feature suggestions** are fine in issues, but the bar for "I'll
  actually build this" is "I want it for myself." If the answer is
  "great idea but not for me," I'll say so.

## Read more

- **[docs/Aerodrome_Overview.pdf](docs/Aerodrome_Overview.pdf)** —
  the longer, narrative version: origin story, design decisions, what's
  interesting about the data, project numbers.
- **[docs/INSTALL.md](docs/INSTALL.md)** — full operations manual:
  install, update, configure, back up, troubleshoot.
- **[CHANGELOG.md](CHANGELOG.md)** — every release, with explanatory
  notes on what changed and why.
- **In-app docs** — once installed, the gear menu's Documentation page
  shows this README, the operations manual, the changelog, the search
  guide, the performance notes and the API reference inline, so you can read them on a
  phone without leaving the dashboard.

## License

[MIT](LICENSE). Use it, fork it, modify it, redistribute it.

## Acknowledgments

Built on top of the work of many others:

- [readsb](https://github.com/wiedehopf/readsb) /
  [dump1090](https://github.com/flightaware/dump1090) /
  [tar1090](https://github.com/wiedehopf/tar1090) — the ADS-B receivers
  whose JSON output Aerodrome consumes.
- [hexdb.io](https://hexdb.io) — owner, registration and type lookups.
- [adsb.lol](https://www.adsb.lol) — flight routes, from its open route data.
- [planespotters.net](https://www.planespotters.net) — aircraft photos,
  credited to each photographer where they're shown.
- [OurAirports](https://ourairports.com) — the airport list, runways and radio frequencies (public domain).
- [FAA aircraft registry](https://www.faa.gov/licenses_certificates/aircraft_certification/aircraft_registry/releasable_aircraft_download)
  — the FAA's privacy addresses, and each US plane's build year and airworthiness
  certificate date (US government data; no names are kept).
- [FAA d-TPP](https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/dtpp/) — which US airports have plates
  (US government data); the airport page links to the FAA's own list.
- [RainViewer](https://www.rainviewer.com) — the optional weather-radar overlay.
- [FlightAware AeroAPI](https://www.flightaware.com/aeroapi/) — optional
  route lookups with your own key.
- [ntfy](https://ntfy.sh) by Philipp C. Heckel — the push notification
  service.
- [FastAPI](https://fastapi.tiangolo.com) /
  [Uvicorn](https://www.uvicorn.org) /
  [SQLite](https://www.sqlite.org) — the runtime.
- [Leaflet](https://leafletjs.com) — the JavaScript map library behind
  the Live radar, the display board and the aircraft page's position map.
  Bundled with Aerodrome (no CDN dependency at runtime).
- [Outfit](https://github.com/Outfitio/Outfit-Fonts) and
  [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono) — the
  fonts, under the SIL Open Font License, bundled with Aerodrome.
- [OpenStreetMap](https://www.openstreetmap.org) contributors — the
  light-theme base map tiles and the underlying map data. Used under
  the [Open Database License](https://www.openstreetmap.org/copyright).
- [CARTO](https://carto.com) — the dark-theme "Dark Matter" base map
  tiles, used under their
  [attribution terms](https://carto.com/attributions). Built on top of
  OpenStreetMap data. CARTO now requires a free API key for these tiles;
  Configuration → Map walks you through getting one.
