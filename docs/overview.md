% Source markdown for the Aerodrome Overview PDF.
%
% Rendered by scripts/build_overview_pdf.py. Line-oriented syntax:
%
%   # Heading            → page-level heading (forces page break before, except first)
%   ## Subheading        → section heading within a page
%   plain paragraph      → body copy
%   _lead paragraph_     → lead paragraph (larger, only used right after # headings)
%   **bold** *italic* `code`  → inline formatting in body paragraphs
%
%   :::feature
%   Title: Body text for this feature row.
%   :::
%                         → feature_row (label + description on one line)
%
%   :::image screenshot-live.png
%   Optional caption text.
%   :::
%                         → image with optional italic caption below.
%                         Image path is relative to docs/.
%
%   :::stats
%   :::
%                         → renders the 6-card "fun stats" grid (fixed layout).
%
%   {releases} {python_lines} {python_modules} {html_lines} {html_pages}
%   {endpoints} {sqlite_tables}
%                         → inline substitutions, computed from the repo at
%                         build time.
%
%   %  ← lines starting with % are ignored (these comments).
%
% The "cover page" layout is handled entirely in Python because it uses
% page-level drawing (background color, title positioning) that doesn't
% belong in a markdown document. This file drives everything from page 2
% onward.

# What Aerodrome is

_Aerodrome is a self-hosted web dashboard for your personal ADS-B receiver. Point it at readsb, dump1090, tar1090, or any ADS-B source that exposes a JSON aircraft feed, and it turns the raw stream into something you'd actually want to leave open on a second monitor._

It's not a replacement for FlightAware or the giant commercial trackers. Those show you the whole sky; Aerodrome shows you *your* sky — whatever your antenna can hear, indexed and searchable, with a watchlist for aircraft you care about, automatic highlighting of military traffic, a rich statistics view, and push notifications to your phone when something interesting appears overhead.

It's open-source, runs on anything from a Raspberry Pi to a spare x86 box, keeps your data on your own machine, and needs no account anywhere. The few things it looks up on the internet are aircraft owners and registrations (hexdb.io), routes (adsb.lol), photos (planespotters.net) and a monthly check for new releases on GitHub, plus the map tiles your browser loads; weather radar, FlightAware routes and push notifications stay off until you set them up.

:::image screenshot-live.png max_h=3.8
The Live view — aircraft currently visible to the receiver.
:::

# A brief history

Aerodrome started life as a bash script — `adsbmilitary.sh`, version 1.6.6. It did one useful thing: polled a local readsb instance on a cron schedule, parsed the output with `jq`, and sent a Pushover notification whenever a military aircraft appeared overhead. Functional, unpretentious, and written the way every useful tool starts.

The decision to rewrite came out of two realizations. First, the bash script had outgrown bash — every new feature meant wrestling with shell quoting and cron behavior. Second, once you have a script that's been running at home for a year, you start wanting to actually look at the data. Not just notifications when a C-17 flies over, but questions like: what's the busiest hour of my airspace? When did I last see this tail number? How far out can my antenna reach?

The rewrite became a structured Python application: a polling collector, a FastAPI web server, a SQLite database in WAL mode, a dark-themed single-page frontend, and a configurable notification system. The name "Overwatch" was considered and rejected (already a video game); "Aerodrome" stuck.

The project has gone through a lot of iteration since then. As of this document, the changelog has **{releases}** numbered releases. Most of them are small — a new stat card, a tooltip, a bug fix — but a handful are substantial: the rich Stats tab with coverage roses and all-time records, the optional in-house ntfy push notification server, the full backup and restore flow, the upload-and-apply updates from the web UI, and most recently a performance diagnostic page for people running the tracker on constrained hardware at serious scale.

The throughline has been "build the tool you want to use yourself, not the product you'd pitch." Every feature exists because someone — usually the author, sometimes a user running on a Pi near a busy airport — hit a specific frustration and asked for a fix.

# What it does

The main tracker interface has six tabs across the top.

:::feature
Live: what's in the sky right now — a sortable list beside a live radar map, refreshing every few seconds. The list shows ICAO, callsign, type, altitude, speed and distance, with military aircraft highlighted and watchlist entries tagged. The map draws each contact as its aircraft type's silhouette, coloured by altitude, pointing where it's heading and sized by aircraft class (a plain arrow, or a rotor disc for a helicopter, for the few types without one), with red military and amber watchlist rings, receiver range rings, an optional max-range coverage outline, per-aircraft trails, a weather-radar overlay, and the nearby airports (their code, and their runways when zoomed in; click a code for that airport's takeoffs and landings today, and its full page: a year of takeoffs and landings a day, its busiest hours, runway use and who visits, its runways and radio frequencies, and links to its charts, including the FAA's plates for US airports). Click a plane — on the map or in the list — for an in-place panel with its registered owner, when it took off from a nearby airport, live telemetry, a photo of the airframe, and a link to full details; the map itself can be docked to any side of the split.
:::

:::feature
Watchlist: aircraft you've flagged to follow. Add by ICAO, callsign prefix, or a substring match on aircraft type (so "cirrus" catches every Cirrus). Tabs badge when there's a watchlist aircraft currently in the air.
:::

:::feature
Military: auto-detected military flights based on hex ranges, callsign prefixes, special-aircraft lists and your receiver's own military flags. Shows every military aircraft seen in your retention window, with special-category labels (AWACS, refueling, VIP transport, etc.) where applicable.
:::

:::feature
Emergencies: every time a plane in range squawked 7700 (general emergency), 7600 (radio failure) or 7500 (hijack), kept for good. Each one says when, how long, and what the plane did next: where it landed, the code it went back to, or that it left range still on it. The tab is red while one is happening, and pulses after a new one until you open it (you choose how, or turn it off).
:::

:::feature
Stats: the rich analytics tab. Today's counts, the takeoffs and landings your receiver saw at each nearby airport, all-time records, aircraft-type breakdown, hourly activity histogram, "first time seen" list, 7-day unique-aircraft chart, watchlist frequency, and receiver coverage rose showing which compass directions your antenna pulls best.
:::

:::feature
Search: full-text search across every aircraft your receiver has ever seen, going back as far as your retention window allows. Type a callsign, ICAO, type, country, operator, or relative-date token like `today`, `hour:14`, `distance:50-100`, `military`, `watchlist` — or a nearby airport's code (`KDFW` or `DFW`) for a link to its page. Sortable columns, date-range presets, page-size control, CSV export, and shareable hash URLs. Stats drill-panels deep-link here with the right filters and sort already applied.
:::

:::image screenshot-stats.png max_h=8.5
The Stats tab — long, because there's a lot to show.
:::

## The display board

Open `/board` on a TV and Aerodrome becomes a full-screen wall display for an FBO lounge, office, or hangar — no menus, big type, a live clock, and automatic recovery for long unattended runs. Three layouts, chosen per screen: a full-screen radar wall, an airport-arrivals-style flight board with a photo of each aircraft, and a hybrid pairing the radar with an auto-rotating photo rail of the closest aircraft (photo, tail number, route, altitude, and distance for each — tap a card for its details, or swipe to step back to one that just rotated away). The radar layouts are fully interactive — drag, pinch, and zoom with the Live map's control set (touch screens work out of the box), tap any plane for a slide-out details card (photo, operator, route, live telemetry), with the view snapping back to its home framing after a few idle minutes. A 1080p TV on a Raspberry Pi is all it needs.

:::image screenshot-board-hybrid.png max_h=4.6
The display board's hybrid layout — radar beside a photo rail of the closest aircraft.
:::

# How it works

Architecturally, Aerodrome is three moving parts in one Python process.

:::feature
The collector: polls your ADS-B receiver every 60 seconds (configurable), pulls the current aircraft JSON, classifies each hex (normal / military / watchlist), enriches with registration lookup via `hexdb.io`, and appends rows to a SQLite database. Uses Write-Ahead Logging mode so reads and writes don't contend.
:::

:::feature
The web server: a FastAPI application that serves the dashboard templates and the {endpoints} JSON API endpoints behind them. Single-process, listening on every network interface on port 8000 by default.
:::

:::feature
The notifier: optional. Dispatches push notifications via ntfy (self-hosted or the public ntfy.sh relay) when aircraft matching your rules appear. Includes cooldown and rate-limit logic so a single busy hour doesn't spam you with alerts.
:::

## Data model

{sqlite_tables} tables. Three are sighting logs with configurable per-table retention (`all_sightings`, `military_sightings`, `watchlist_sightings`) — they get pruned on a schedule. Three are permanent: `seen_aircraft` stores the first-ever sighting of every ICAO, `aircraft_flights` holds one small row per flight, and `stats_records` holds the all-time superlatives (furthest, fastest, highest, etc.). `airport_events` keeps the takeoffs and landings it saw, a year by default; the rest are hourly rollups that keep Stats and Search fast, and caches for owner, route and photo lookups. Everything lives in one SQLite file that's straightforward to back up, inspect, or copy to a bigger disk.

## Runs as a systemd service

Install produces a proper systemd unit that starts on boot, restarts on failure, and logs to `journalctl`. The included install script handles Python venv creation, dependency install, and Aerodrome's system permissions: one small, root-owned helper with a fixed set of checked actions (installing and managing the local ntfy server, moving the demo feeder), plus a restart rule — the web UI gets exactly those, never blanket root access. The local ntfy server itself runs as an unprivileged, sandboxed service.

# Push notifications

Aerodrome pushes alerts to your phone via **ntfy** — an open-source pub/sub notification service by Philipp C. Heckel. You can point Aerodrome at the public ntfy.sh instance (free, anonymous, easy) or install a private ntfy server locally — Aerodrome will do that for you with one click from the Notifications settings page.

:::feature
Watchlist hits: an aircraft matching one of your watchlist rules appears in range.
:::

:::feature
Military overhead: any military aircraft enters your reception radius.
:::

:::feature
Special categories: AWACS, tankers, VIP transports, and other specifically-tagged flights.
:::

:::feature
Receiver offline: your local ADS-B feed has gone silent — often the first sign a receiver or antenna has a problem.
:::

:::feature
Daily summary: a once-a-day recap of activity: unique aircraft, military count, watchlist hits, furthest contact.
:::

Each event type can be enabled or disabled independently. Cooldown rules prevent the same aircraft from paging you every time it re-enters range. An hourly rate limit protects against notification storms if the watchlist is too broad. A built-in setup wizard walks users through installing the ntfy mobile app, adding the server URL, subscribing to the topic, and sending a test notification to verify the full path works.

:::image screenshot-setup-guide.png max_h=8.5
The onboarding modal — mobile setup in four steps.
:::

# Performance at scale

ADS-B traffic volume varies dramatically depending on where your antenna lives. A rural receiver might log a few hundred sightings a day; one near a major airport can log millions. Hardware requirements scale accordingly.

## Hardware tiers

:::feature
Rural / quiet airspace: Under ~500 aircraft/day, under ~300k sightings at 30-day retention. Raspberry Pi 4 with any reasonable SD card is fine. Everything is fast.
:::

:::feature
Suburban / moderate: ~500-2,000 aircraft/day, ~300k-1.5M sightings at 30-day retention. Raspberry Pi 4 still works, but use an A2-rated SD card for random-I/O performance (examples as of 2026: SanDisk Extreme Pro, Samsung Pro Plus). Stats tab loads in the 3-8 second range.
:::

:::feature
Major-airport / heavy: 2,000+ aircraft/day, 1.5M+ sightings at 30-day retention. Raspberry Pi 5 strongly recommended, and an NVMe HAT is worth the money — the Stats tab's worst-case queries are bound by storage I/O, and NVMe is roughly 10-20x the random-read throughput of an SD card. Example HATs (as of 2026): Pimoroni NVMe Base, Pineberry Pi HatDrive. Any small x86 box with an SSD is an equivalent alternative.
:::

:::feature
If you don't want to upgrade hardware: Reducing retention is the easiest win. A 3M-row install at 30-day retention becomes a 1M-row install at 10-day retention — and often runs comfortably on the original hardware tier. Adjust in the Configuration → Retention tab in the web UI, or edit `retention.all_days` in `config.yaml`.
:::

Aerodrome ships a built-in **Performance diagnostic page** that measures your actual system: database size and per-table row counts, SQLite pragmas, index coverage, six representative query timings with `EXPLAIN QUERY PLAN` output, disk-read throughput, and auto-generated hints. It produces a plaintext report that captures the whole picture at once. No guessing — measurement first.

:::image screenshot-performance.png max_h=8.0
The Performance diagnostic page — storage, query plans, and auto-generated hints for constrained hardware.
:::

# Operations

Running a service at home long-term means updates, backups, and things occasionally going wrong. Aerodrome takes this seriously.

## Updates via the web UI

The Updates page polls GitHub on a configurable cadence (daily, weekly, monthly — the default — or never) and shows when a new release is available. Click "Apply update" and the server downloads the release zip, verifies its SHA256 checksum, refuses it unless it's signed, unpacks and test-loads the new version to the side, switches it in, and restarts — and puts the previous version back on its own if the new one doesn't start. The previous version stays in `.backups/<timestamp>/` in case you want to go back by hand. Three optional notification surfaces — in-card banner, gear-menu badge, and ntfy push to your phone — let you know about new releases without checking the page. Automatic updates, off by default, install the latest release on a schedule you pick (every day or one day a week, at a set time), which suits a display board nobody sits at; a release that was put back is never installed automatically again. Dropping a local zip onto the Updates page and SSH/rsync both still work as alternatives for specific-version installs or scripted workflows.

## Full backup and restore

One click downloads a complete disaster-recovery zip: config.yaml, the aircraft-history database (snapshotted safely via SQLite's online backup API so it's consistent even while the service is writing to it), and the ntfy server config if you're running one. Upload to a fresh Aerodrome install and you're back to where you were.

## Health monitoring

A gear menu badge lights up amber when something needs attention — sudoers drift after an update, sustained system load, a degraded hexdb resolver, a notification server that isn't answering or an alert that failed to send, a core component offline. The Status page breaks down every subsystem: collector thread, web server, database connectivity, receiver reachability, tail-number resolver latency, whether alerts can reach your phone, plus system-level CPU/load/memory/disk with color coding.

## It honestly doesn't need much babysitting

The tracker has been running continuously at the author's home for many months across dozens of releases. Most weeks, the only maintenance is checking the Stats tab to see what interesting flew over.

# Fun stats

Some numbers about the project itself, for the curious.

:::stats
:::

## And some things it does *not* have:

No cloud account. No user tracking. No telemetry. No ads. No subscription. No analytics SDK. No "premium features." No agreement to sign. It runs on your hardware, serves your data, and talks to exactly the services you tell it to.

## What's interesting about the data

On a moderate suburban receiver, you'll typically see between 500 and 2,000 unique aircraft per day — a mix of airliners, general aviation, the occasional helicopter, and whatever military traffic is routing through your airspace that week. The Stats tab will surface patterns you wouldn't have noticed otherwise: which airline dominates your skies, the shape of the morning rush, the range of your antenna in each compass direction, and the rare long-tail sightings (a research aircraft, a one-off military exercise, a transatlantic diversion).

# Getting started

## What you need

:::feature
An ADS-B receiver on your network: anything that exposes a JSON aircraft feed — readsb, dump1090-fa, tar1090, PiAware, etc. Most receivers run this by default on port 8080.
:::

:::feature
A host to run Aerodrome: a Linux machine with systemd — Debian/Ubuntu/Raspberry Pi OS, Fedora/RHEL, Arch or openSUSE. Hardware depends on traffic volume — see the *Performance at scale* section above for concrete tier guidance. Python 3.10+.
:::

:::feature
(Optional) a phone: for push notifications — both iOS and Android are supported via the ntfy mobile app.
:::

## Installation

One command on a fresh Linux host (Debian/Ubuntu, Fedora/RHEL, Arch or openSUSE): `bash <(curl -fsSL https://install.aerodromeadsb.com)`. The bootstrap detects your platform, installs prerequisites, downloads the latest release and verifies its checksum and signature, prompts for the bare minimum config (receiver IP, optional latitude/longitude), and hands off to the bundled install script which creates a Python virtualenv, writes the systemd unit, sets up the scoped sudoers rule, and starts the service. Open `http://your-host:8000/` and visit the gear menu's Configuration page to adjust settings — auto-detected timezone, watchlist, notifications, retention, display preferences. The manual install path (download zip, edit `config.yaml`, run `./install.sh`) remains supported for offline installs, version-pinning, and git-checkout workflows.

Don't have a real ADS-B receiver yet? Add `--demo` to the install command and Aerodrome installs in demo mode with a small synthetic feeder running alongside it — the dashboard fills with 50 simulated aircraft, a starter watchlist, occasional military traffic and emergency squawks. An in-app wizard at Configuration → Demo handles the transition to your real receiver when you're ready. See the *Demo mode* section in `docs/INSTALL.md` for details.

The first minute of data will populate as the collector polls the receiver. Watchlist and notifications can be configured through the web UI — no YAML editing required after initial setup.

## Tech stack

:::feature
Language: Python 3.10+, a little JavaScript (vanilla, no build step, no framework).
:::

:::feature
Web: FastAPI + Uvicorn. HTML pages served directly, no template engine; the fonts and the map library ship with Aerodrome.
:::

:::feature
Database: SQLite in WAL mode. No external DB server.
:::

:::feature
Push: ntfy, self-hosted or public. Installed and managed by Aerodrome itself if you want the self-hosted path.
:::

:::feature
Deployment: Systemd service. Install scripts for Debian/Ubuntu, Fedora/RHEL, Arch and openSUSE.
:::

:::feature
License: MIT. Use it, fork it, modify it, redistribute it.
:::
