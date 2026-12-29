# Development setup

How to actually run Aerodrome locally for development work — without disrupting a production install if you're already running one.

## The short version

```bash
git clone <repo-url> aerodrome-dev
cd aerodrome-dev
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.yaml.example config.yaml
# Edit config.yaml — at minimum, set receiver.ip to a real readsb/dump1090 host
python3 main.py start
```

Visit `http://localhost:8000`. That's it — no systemd, no sudo, no install scripts needed for dev work.

## Prerequisites

- **Python 3.10 or newer.** The code uses `str | None` union syntax and `match`/`case`, both 3.10+.
- **An ADS-B receiver reachable on your network.** If you don't have one, see "Running without a real receiver" below.
- **A text editor.** This project has no IDE lock-in — vim, VS Code, whatever works.

## Dependencies

Two requirements files:

- `requirements.txt` — runtime. FastAPI, uvicorn, requests, pyyaml, psutil, ruamel.yaml, python-multipart. This is what `install.sh` uses for production installs.
- `requirements-dev.txt` — documentation tooling. Only needed if you'll rebuild screenshots (`scripts/screenshots.py`) or the Overview PDF (`scripts/build_overview_pdf.py`). Reportlab + Pillow + Playwright.

A venv isn't strictly required on most systems, but Ubuntu/Debian default to a protected system Python these days and `pip install` will refuse without `--break-system-packages`. Use a venv.

## Configuring for dev

The shipped `config.yaml.example` is aimed at a real production install and has some defaults that are annoying during development. For dev, start with the example and then override these:

```yaml
server:
  host: "127.0.0.1"       # don't bind to 0.0.0.0 on a dev machine
  port: 8000
  log_level: "DEBUG"      # INFO is the prod default; DEBUG while developing

data:
  db_file: "./dev.db"     # local path so you don't touch a prod db

receiver:
  ip: "<your receiver>"   # required
  poll_interval: 30       # faster feedback when testing collector changes

retention:
  all_days: 2             # smaller db while iterating
  military_days: 7
  watchlist_days: 30

notifications:
  enabled: false          # don't spam your phone while developing
```

Everything else can stay at the example defaults.

## Running

```bash
source .venv/bin/activate
python3 main.py start
```

`main.py` is the entrypoint for both dev and production. It:

1. Loads `config.yaml` from the install folder (the folder `main.py` is in)
2. Spawns a collector thread (polling your receiver)
3. Starts uvicorn serving FastAPI

**Stopping:** `Ctrl+C` in the terminal, OR `python3 main.py stop` from another terminal (it uses the `.tracker.pid` file in the install folder).

**Status:** `python3 main.py status` shows whether the process is running and what config file it loaded.

**Restart:** `python3 main.py restart` — useful when you've changed template code but not Python, since template content is read fresh on every request but Python modules are only loaded at startup.

### When to restart

- **Changed a `.py` file?** Restart required. No auto-reload is wired up. (You can run under `uvicorn --reload` manually if you want it — see below.)
- **Changed a template?** No restart needed. Reload the browser page.
- **Changed a `static/*` file?** No restart needed, but the page links to it with a version query (`?v=<version>`) and the browser keeps its cached copy until that changes, so hard-refresh (Ctrl+Shift+R) or bump the version.
- **Changed `config.yaml`?** Most config keys are re-read per-poll or per-request. A handful (server host/port, log level) are read once at startup and need a restart. 

### uvicorn auto-reload

For rapid iteration on server-side code, skip `main.py` and go straight to uvicorn:

```bash
uvicorn "main:_app_for_reload" --reload --host 127.0.0.1 --port 8000
```

Note this won't run the collector thread, so `/api/live` etc will return empty. Fine for working on endpoint logic in isolation; not fine for testing the polling loop. `_app_for_reload` isn't currently exposed — if you want this workflow, you'll need to add a shim that calls `get_app(load_config(), "config.yaml")` at module top-level. It's on the list.

## Running without a real receiver

If you don't have an ADS-B receiver on hand, the quickest option is a static JSON file served by Python:

```bash
# in a separate terminal
mkdir fake-receiver && cd fake-receiver
cp ../docs/sample-aircraft.json data/aircraft.json  # if one exists, else hand-craft
python3 -m http.server 8081
```

Then in `config.yaml`:

```yaml
receiver:
  ip: "127.0.0.1"
  port: 8081
  path: "/data/aircraft.json"
```

The sample JSON needs to match the structure readsb/dump1090 serves. The schema:

```json
{
  "aircraft": [
    {
      "hex": "a12345",
      "flight": "DAL312  ",
      "alt_baro": 32000,
      "gs": 438,
      "lat": 40.7,
      "lon": -74.0,
      "squawk": "1200",
      "t": "A321",
      "r": "N123DL"
    }
  ],
  "now": 1735862400
}
```

`collector.py::normalize()` is the source of truth for what fields Aerodrome reads; anything missing falls back to None. You can generate plausible-looking fixture data with a few lines of Python and edit the file between polls to test changes.

## Code layout for dev work

See `ARCHITECTURE.md` for the mental model. Short version:

- `collector.py` — data plane. Polling, normalization, storage, notifications.
- `server.py` — control plane. FastAPI endpoints, template rendering.
- `main.py` — wires the two together. CLI entrypoint.
- `templates/*.html` — the pages.
- `static/theme.css`, `static/theme.js` — shared theme system.

`server.py` is a big file. Jump to a specific endpoint with your editor's symbol search; every route is declared with `@app.get("/api/...")` or `@app.post(...)` and the decorator line is usually within 30 lines of the handler body.

## Testing your changes

Run the unit tests from the repo root:

```bash
python3 -m unittest -v
```

They're stdlib `unittest` files (`test_*.py`) covering migrations, search, categorisation, the collector poll loop and more, plus subprocess suites that drive the release scripts (`bump-version.sh`, `package-release.sh`, `sign-release.sh`, `publish-release.sh`) and the installers (`install.sh`, `scripts/bootstrap.sh`, `uninstall.sh`, `scripts/recover-sudoers.sh` — stub `sudo`, a fake root, never the real `/etc`) in throwaway copies of your working tree. Those take a minute or two; `AERODROME_SKIP_SLOW_TESTS=1 python3 -m unittest` skips them for fast iteration — run the full suite before a release.

Beyond that, manual testing is the workflow:

1. Make your change.
2. If you changed Python, restart the service.
3. Exercise the change in the browser at `http://localhost:8000`.
4. Check logs. If you set `log_level: DEBUG` they're noisy but useful.
5. Hit `/api/status` to confirm all subsystems are still healthy — this is a good smoke test after any change to collector or server code.
6. If you changed the UI, open the gear menu → Diagnostics and verify the page loads without JS errors (check browser devtools).

For changes that touch the database layer:

- Delete your local `dev.db` and restart — `init_db()` will create a fresh schema. This is the fastest way to confirm your CREATE TABLE changes are valid.
- For migrations against an existing database, copy an older db to `dev.db` first, then start. The `init_db()` function is designed to be idempotent and forward-migrate safely.

## The lint + doc checker

Before opening a PR, run:

```bash
python3 scripts/check_docs.py
```

This looks for documentation drift (version strings that fell out of sync, missing config keys in example files, etc). Not a substitute for code review but catches the mechanical mistakes that otherwise slip through.

## The tech-debt audit

```bash
python3 scripts/tech_debt_audit.py
```

Static scan for dead Python functions, orphan endpoints, dead JS, stale version comments. Not required to run before PRs, but good to run after a big change to confirm you didn't leave something behind. The report lands at `docs/tech-debt-audit.md` locally — it is not tracked or shipped (findings age fast; run the tool against the code you actually have).

## Screenshots

If your change requires a screenshot update (see CONTRIBUTING.md for the rules), regenerate with:

```bash
pip install -r requirements-dev.txt
python3 -m playwright install chromium
python3 scripts/screenshots.py
```

This runs headless against the templates with synthetic mock data — no live server or real aircraft needed. Output PNGs land in `docs/`.

## Debugging a production install

Sometimes you need to reproduce something that only shows up on your real install. A few paths:

**Pull the live db to your dev machine:**

```bash
scp user@server:/opt/aerodrome/aircraft_history.db ./dev.db
```

Then point your dev config at it. You now have the real data to reproduce Stats-tab issues, query timings, etc.

**Tail the live service log:**

```bash
ssh user@server 'sudo journalctl -u aerodrome -f'
```

**Download the Performance diagnostic report:**

The Performance page (gear menu → Diagnostics → Performance) has a "Copy diagnostic report" button. The resulting text includes query timings, EXPLAIN QUERY PLAN output, index coverage, and disk-read throughput — the kind of thing you want in a reproduction case for a slow-query bug.

## Versioning + releases

Every change gets a version bump via `bump-version.sh`:

```bash
./bump-version.sh patch "Fixed crash on empty receiver response" --type=fixed
./bump-version.sh minor "Added CSV export for the Search tab" --type=added
./bump-version.sh major "Changed config format — breaking change" --type=changed
```

Before anything is written, the release gates run: a syntax check of every Python file, an import check, a static name-resolution check, a JavaScript parse of every template's inline scripts and Aerodrome's own `static/*.js` (as classic browser scripts, so a top-level `return`/`await`/`import`/`export` is an error), the aircraft-shape data check, an installer-consistency check (`scripts/check_installers.py`), a PII audit of every file git can see, and a documentation-image check (every image under `docs/` is either one `scripts/screenshots.py` makes, or is listed with its exact sha256 in the reviewed list `scripts/reviewed-doc-images.sha256`). **A gate failure writes nothing** — fix the problem and re-run the same command. A gate turned off with a `--skip-*` flag is printed as SKIPPED. Only then does it update `VERSION`, rewrite the `<!-- Version: ... -->` markers at the top of every Python and HTML file, and prepend a new entry to `CHANGELOG.md`. Every bump also rebuilds `docs/Aerodrome_Overview.pdf` (with `venv/bin/python3` when present, since that's where reportlab lives; the build is deterministic, so the same tree gives the same bytes) and, on minor/major bumps, surfaces a reminder if the tech-debt audit is stale.

`./bump-version.sh check` runs the same gates and writes nothing (no network either) — `scripts/package-release.sh` runs it before every package, after refusing any untracked, non-ignored file (the gates would see it, the zip wouldn't contain it: `git add` it or ignore it).

The JavaScript gate needs **node 18 or newer** on `PATH`. Ubuntu 22.04's `apt install nodejs` is v12, which is too old — install a current Node from NodeSource or nvm there. On a contributor machine that can't have node, `--skip-js-parse` skips that one gate; never use it for a published release.

The other release steps:

- `bash bump-version.sh set X.Y.Z "summary" -y --type=added|changed|fixed|removed` sets an exact version instead of bumping.
- `bash bump-version.sh check` re-runs every required gate and writes nothing.
- `bash scripts/package-release.sh` builds `../aerodrome-packages/aerodrome-vX.Y.Z.zip` (it runs `check` first and verifies the zip it wrote). It adds `RELEASE-MANIFEST`, a list of every file's sha256.
- `bash scripts/sign-release.sh X.Y.Z` signs that list with the maintainer's [minisign](https://jedisct1.github.io/minisign/) key and writes the zip's `.sha256`. It asks for the key's password, or takes it from the command in `AERODROME_SIGNING_PASSWORD_CMD`. If you change `release_signature.py`, copy it into `scripts/bootstrap.sh` again (a test compares them).
- Installs refuse a release that isn't signed with one of the keys in `release_signature.py` (`PUBLIC_KEYS`). To try a zip you built, use `bash scripts/bootstrap.sh --from-zip <zip> --allow-unsigned`. If your fork publishes its own releases, put your own public keys there.
- `bash scripts/publish-release.sh X.Y.Z --target <sha> --check-only` checks a release for publishing without touching the network; without `--check-only` it publishes the GitHub Release.

Don't edit `VERSION` by hand — the version-string sync across 20+ files is tedious and easy to get wrong.

## A note on the "big template" pattern

`templates/index.html` is very large. This is intentional:

- It gets served as one request and parses in the browser once. No module-loader round-trips, no bundle-splitting complexity.
- The JS is plain enough that "find in file" is a viable navigation tool.
- All the state lives in a handful of top-level `let` declarations near the top of the script block.

If you're used to React/Vue, this will feel wrong. Resist the urge to split it up. The cost of adding a framework or bundler would dwarf the savings on a codebase this size, and the current structure has shipped well over a hundred releases without becoming unmanageable.

## Where to ask

Open an issue with the `question` label. If you're adding something substantial, it's usually worth sketching the approach in an issue before writing the code.
