# scripts/

Helper scripts that don't run as part of the Aerodrome service. Everything
here is developer / maintainer tooling, safe to ignore at runtime.

The release tooling (`screenshots.py`, `screenshot_traffic.py`, `check_release_zip.py`,
`check_installers.py`, `check_faa_data.py`, `check_components.py`, `check_docs.py`, `build_overview_pdf.py`,
`tech_debt_audit.py`, `package-release.sh`, `sign-release.sh`, `publish-release.sh`) is in the
repository only: the release download leaves it out (`.gitattributes`).

## `screenshots.py`

Takes every picture in `docs/`. It copies the tree to a scratch folder, plays
eight days of invented traffic over San Francisco Bay (`screenshot_traffic.py`)
through the real collector into a throwaway database, starts the real app on it
and photographs the pages. So the pictures show what the app really does with
traffic like that. No live receiver, no real aircraft, nothing about the computer
it runs on: pages about the machine (Status, Logs, Performance, Configuration)
get made-up answers (`MACHINE_ANSWERS`), and photos and routes are placeholders.

**When to run:** after a change that makes a picture look out of date, or when a
feature deserves a picture of its own.

**How to run** (from the repo root; about a minute):

```bash
pip install -r requirements-dev.txt
playwright install chromium
python3 scripts/screenshots.py                 # all of them
python3 scripts/screenshots.py live stats      # just these
```

It overwrites `docs/screenshot-*.png`. Look at every new picture before committing.
The dark map needs a CARTO key in `AERODROME_SCREENSHOT_CARTO_KEY`.

**Adding a picture:**

1. Add a `screenshot_foo(browser)` function like the others, with the file name
   written out in it (the release gate reads it from there).
2. Add it to the `renderers` list in `main()`.
3. Show it in `README.md` where it helps.

**Changing the traffic:** a new US plane needs a tail number that nobody holds.
`TAILS` in `screenshot_traffic.py` lists some that appear nowhere in the FAA's files.

## `check_release_zip.py`

Proves a release zip **is** `git archive` of a given commit or tree, in the
canonical layout — and holds the one list of maintainer-only / local paths
that must never ship. Stdlib only; reads both in memory, extracts nothing.

```bash
python3 scripts/check_release_zip.py ZIP X.Y.Z REF [--repo DIR] [--label TEXT] [--no-hint]
python3 scripts/check_release_zip.py --deny-paths [X.Y.Z]  < paths
python3 scripts/check_release_zip.py --import-check ZIP X.Y.Z
```

`REF` is any tree-ish: a commit (the release commit), or a tree id (a
snapshot of the working tree's tracked files). `--label` names it in the
findings ("only in working tree: …") instead of a raw id. It checks:

- **integrity** — every member's CRC;
- **shape** — exactly one top-level `aerodrome-vX.Y.Z/` folder; no absolute
  paths, `..`, backslashes or symlink entries;
- **caches** — no `__pycache__/`, `*.pyc` or `*.pyo`;
- **version** — the `VERSION` file inside says `X.Y.Z`;
- **content** — the same set of files as `git archive REF`, byte-identical,
  with the same executable bits. No exceptions list.

Exit `0` = clean, `1` = findings (listed, capped at 25), `2` = usage or git
error. Each kind of finding gets its own how-to-fix line: a file that
differs or is only in the zip → `unzip -p ZIP '<wrapper>/<path>' > <path>`
(plus `chmod +x` when the zip has it executable); a file only in `REF` →
remove it (`git rm`); an exec-bit difference → `chmod ±x`. `--no-hint` drops
those lines. `package-release.sh` runs it against a snapshot of the working
tree as soon as it is built (with `--no-hint`: that zip is deleted on
failure), and again in `--verify`; `publish-release.sh` runs it against
`--target` before publishing and against the tag on the downloaded zip
afterwards.

`--deny-paths` reads paths on stdin and prints every maintainer-only or
local one (`HANDOFF*.md`, `CLAUDE.md`, `AGENT_GUARDRAILS.md`, `audits/`,
`logs/`, `.claude/`, `graphify-out/`, `config.yaml`, `*.db`, …) — matched
by whole path component, so `dialogs/` or `templates/logs.html` are fine.
Exit `1` when there are any. `package-release.sh` runs it on the tracked
files before zipping; `publish-release.sh` on the `--target` tree and on the
downloaded zip. With `X.Y.Z`, a file an older release is known to have
carried (`docs/tech-debt-audit.md` before v3.4.109) is a note, not a hit.

`--import-check` extracts the zip to a temporary directory and test-imports the
packaged tree in a fresh `python3 -I`: every module that `main.py`, `server.py`
and `collector.py` import at load time must be in the zip, and those three must
import from it (third-party packages are stubbed). Exit `0` = imports, `1` = a
module is missing or fails to import, `2` = usage or unreadable zip.
`package-release.sh` runs it on every build and in `--verify`, so a module that
isn't in git can't ship silently.

## `check_faa_data.py`

`faa_types.csv` (what type a US plane is), `faa_years.csv` (when it was built)
and `pia.py` (the FAA's privacy addresses) come from the FAA aircraft registry
and only change when a release brings new ones. This is a **required** step of
every `bump-version.sh` run, with no skip flag: it stops the release when one of
them was built from a registry copy more than 30 days old. It reads the date in
each file and never uses the network.

```bash
python3 scripts/check_faa_data.py            # how old each one is; exit 1 when too old
python3 scripts/check_faa_data.py --refresh  # download the registry once (75 MB), rebuild all three
```

`--refresh` needs `scripts/doc8643.csv`, a local copy of ICAO's type list that
isn't in the repository (`scripts/shape_coverage.py --update-cache` fetches it).

## `check_components.py`

Aerodrome's Python packages and the Leaflet it ships, checked for known security
problems. An update only installs a newer package when `requirements.txt` asks for
one, so the minimums in that file are what brings a fix to a running install. This
is a **required** step of every `bump-version.sh` run, with no skip flag: it stops
the release when the last check is more than 30 days old, or the list has changed
since. It reads the date at the end of `requirements.txt` and never uses the network.

```bash
python3 scripts/check_components.py                     # when they were checked; exit 1 when too long ago
venv/bin/python3 scripts/check_components.py --refresh  # check them now (5 s); dates the file when nothing is known
```

`--refresh` asks osv.dev about each minimum, the packages they bring in and
Leaflet, and PyPI whether each minimum still runs on the oldest Python Aerodrome
supports. It names the line to change for anything it finds. Only package names and
versions are sent.

## `check_installers.py`

Static consistency gate for the shell installers — a **required** step of
every `bump-version.sh` run (and so of every package), with no skip flag.
Stdlib only, a few hundredths of a second.

```bash
python3 scripts/check_installers.py [ROOT] [check,check,...]
python3 scripts/check_installers.py --help
```

- **bash-syntax** — every git-tracked `*.sh` parses (`bash -n`);
- **pkg-detect** — `pkg_detect()` is byte-identical in `install.sh` and
  `scripts/bootstrap.sh` (each script must work standalone, so the
  function is duplicated on purpose);
- **recover-delegates** (v3.4.145; replaced `sudoers-rules`) — the sudoers
  rules live in ONE place, `install.sh`'s `render_sudoers()`:
  `scripts/recover-sudoers.sh` has no rule line and no `SUDOERS_VERSION`
  marker and hands off to `install.sh --privileges-only`; `install.sh`'s
  first marker (the one the updater reads from a staged copy) sits inside
  `render_sudoers()`, whose `<< SUDOEOF` heredoc is unquoted
  (`<< 'SUDOEOF'` would install a literal `${u}`);
- **sudo-user** — in every `*.sh`, `SUDO_USER` (and `SUDO_UID`/`SUDO_GID`)
  is read only where the script runs as root. A non-root run can inherit it
  (`sudo -iu <account> bash …` leaves the admin's name there), so an
  unguarded `${SUDO_USER:-…}` picks the wrong account. A root test
  (`"$(id -u)"` or `$EUID` equal to 0) guards a read only when the read
  can't run without it passing: earlier on the read's line and joined to it
  by `&&` alone, or as the condition of an `if`/`elif` whose then-branch
  holds the read — on the same line up to that `if`'s own
  `else`/`elif`/`fi`, or on the lines below it, found by indentation (an
  `else` branch never counts). An `||`, a test's `-o`, a `!` before the
  test or a `;` between them means it doesn't. An unquoted heredoc's body
  counts where its `<<` is; `# sudo-user-ok: <why>` marks a line that is
  safe anyway. Cheap, not a parser: when unsure it reports (a root test
  made in another function, a `[ … ] || exit` line above the read, a
  `{ …; }` group); it trusts the indentation, and it sees only `$SUDO_*`
  expansions (not `printenv` or `${!name}`);
- **pipefail-readers** — in every `*.sh` that sets `pipefail`, no reader that
  can stop early (`grep -q`/`-m`/`-l`, `head`, `awk … exit`) sits on the
  right of a pipe: when it stops, the writer dies of SIGPIPE and pipefail
  turns that into a random failure (exit 141). Capture first, then match; or
  let `awk` read to the end with a found-flag. `# pipefail-ok: <why>` marks a
  line that is safe anyway; heredoc bodies are skipped; `sed …q` is not
  covered;
- **ntfy-cache** — every message cache Aerodrome's ntfy has used is purged:
  the helper's purge list holds the sandboxed unit's (its `--cache-file`, in
  its `StateDirectory=`) and the older root-run unit's folder, with SQLite's
  `-wal`/`-shm`; `uninstall.sh` runs the helper's `ntfy-uninstall`, and its
  own purge branch (for a system without the helper) removes the same files
  on code lines. A constant it can't find is a finding, never a pass;
- **priv-version** (v3.4.150) — `scripts/aerodrome-helper`'s line 2
  (`# PRIV_VERSION = N`), its `PRIV_VERSION` constant and `install.sh`'s
  first `SUDOERS_VERSION` are one number;
- **priv-bump** — against the last `vX.Y.Z` tag: when any byte of the helper
  or any rule line `render_sudoers()` writes (comments aside) changed,
  `SUDOERS_VERSION` is higher than the tag's (the only way a new helper or
  new rules reach a system is the permissions refresh that a higher number
  asks for). SKIPPED (with the reason) outside a git checkout and against a
  tag older than v3.4.145;
- **sudo-callsites** — only `privhelper.py` builds a sudo command line (a
  list or tuple starting with `"sudo"`, test files aside);
- **sudoers-boundary** — the rules grant exactly the commands listed in the
  check (`SUDOERS_ALLOWED`: the helper, the restart and `cat` rules and the
  compatibility line), each as root with `NOPASSWD`, on plain rule lines
  only (no `Defaults`, aliases or includes) and with no wildcard, negation,
  `ALL` or `sudoedit`. A command that writes files (`tee`, `install`, `rm`
  but the compatibility line's, …) is named as such. Granting anything new
  means changing the list here too;
- **ntfy-yml-shared** — the shared ntfy-yml block (the `server.yml`
  reader/renderer and the unit text) is byte-identical in
  `ntfy_installer.py` and the helper;
- **helper-api-floor** — the helper parses as Python 3.10, imports only the
  standard library and uses none of a denylist of 3.11+ APIs, however it
  spells them (`mod.X`, an `import mod as m` alias, `from mod import X`) —
  a denylist, not a proof: its tests also run under 3.10;
- **helper-not-stamped** — `bump-version.sh` never stamps a `# Version:`
  line into the helper (line 2 is the `PRIV_VERSION` marker).

Prints one ✓/✗ line per check (`– … SKIPPED: why` when it can't run there)
with indented details; exit `0` = clean, `1` = findings, `2` = usage error (a
`ROOT` that isn't a directory). A `ROOT` with no shell scripts at all is a
finding, never a silent pass. `test_check_installers.py` imports its
functions.

## `build_airports.py`

Rebuilds `static/airports.json` (the airports the maps, the takeoff and landing
detector and the airport pages use) from the public-domain OurAirports data,
and `static/airport-info.json`: what only the airport page shows (runways,
radio frequencies, website and Wikipedia links, and whether the FAA publishes
plates for the airport, from the FAA's d-TPP index for the current 28-day
cycle). Output is deterministic, one airport per line.

```bash
python3 scripts/build_airports.py                  # downloads the three CSVs and the FAA index (~16 MB)
python3 scripts/build_airports.py --airports airports.csv --runways runways.csv \
    --frequencies airport-frequencies.csv --dtpp d-tpp_Metafile.xml
```

Other flags: `--out PATH` (default `static/airports.json`), `--info-out PATH`
(default `static/airport-info.json`) and `--built DATE` (the date to record;
default today). An existing file path is used as given; one that is absent is
downloaded.

## `gen_pia.py`

Regenerates `pia.py`, the FAA's Privacy ICAO Addresses behind the PIA mark,
from the FAA aircraft registry (`ReleasableAircraft.zip`, US government data,
about 75 MB). The addresses are the N-numbers the FAA's ADS-B program office
holds in reserve (`RESERVED.txt`). Before writing, it checks its N-number to
address formula against every registered aircraft in `MASTER.txt` and leaves
out any registered aircraft's address. Only addresses are written, never a name.

```bash
python3 scripts/gen_pia.py                                        # downloads the registry
python3 scripts/gen_pia.py --zip ReleasableAircraft.zip           # use a copy you have
python3 scripts/gen_pia.py --zip ReleasableAircraft.zip --check   # exit 1 if pia.py would change
```

## `gen_type_classes.py`

Regenerates `type_classes.py` from `scripts/doc8643.csv` (ICAO DOC 8643). The
CSV is a local cache that isn't shipped, so the generated table is committed.

```bash
python3 scripts/gen_type_classes.py          # rewrite type_classes.py
python3 scripts/gen_type_classes.py --check  # exit 1 if it would change
```

## `gen_type_shapes.py`

Generates Aerodrome's own parametric aircraft silhouettes, one SVG per ICAO
type code in `static/shapes/`, plus the `static/shapes-data.js` data file.
Dimensions come from `scripts/type_dims.csv`; per-type rows live in the
script's `SOURCES` table. Re-running regenerates every file, so tune shapes by
editing the rows and presets, never the output.

```bash
python3 scripts/gen_type_shapes.py [--out static/shapes] [--js FILE] [--report] [--jobs N] [CODE ...]
```

With codes, only those types are built. `--report` prints a report.

## `shape_coverage.py`

Audit of which aircraft designators a transponder can emit that Aerodrome has
no silhouette for (they fall back to the generic chevron; helicopters are
excluded). `bump-version.sh` runs it as a gate: exit `0` = report printed (an
unavailable DOC 8643 source is not a failure), `2` = the shipped
`static/shapes-data.js` is unreadable or has no shapes.

```bash
python3 scripts/shape_coverage.py                 # human report
python3 scripts/shape_coverage.py --json          # machine-readable
python3 scripts/shape_coverage.py --cache-only    # read doc8643.csv; never fetch or write
python3 scripts/shape_coverage.py --update-cache  # refresh doc8643.csv
python3 scripts/shape_coverage.py --no-doc        # skip DOC 8643 entirely (offline)
```

## `admin_audit.py`

Header-consistency check for the admin pages. Renders each admin page with the
same running app and invented data as `screenshots.py`, crops each to its
header and stacks them into one strip, so drift between pages is visible at a
glance. Run it before shipping a change to an admin-page template or the shared
header.

```bash
pip install -r requirements-dev.txt
playwright install chromium
python3 scripts/admin_audit.py
```

Output goes to `screenshots/admin-audit/` (`admin-audit-strip.png` and
`admin-audit-grid.html`).

## Data files

`doc8643.csv` (ICAO DOC 8643 type designators, a local cache used by
`gen_type_classes.py` and `shape_coverage.py`), `type_dims.csv` (FAA wingspan,
length and engine data used by `gen_type_shapes.py`) and
`reviewed-doc-images.sha256` (hashes of the doc screenshots a human has
reviewed) are inputs to the tools above, not scripts.

## `aerodrome-helper`

Not tooling: the root-owned system helper. `install.sh` installs it to
`/usr/local/libexec/aerodrome/aerodrome-helper` (root:root 0755) with line 1
rewritten to the system Python it picked (`#!/usr/bin/python3.x -IS`), and
the sudoers rule names it without arguments. Any change to it changes what
root does: raise `SUDOERS_VERSION` and its `PRIV_VERSION` together
(priv-version / priv-bump above). Its tests (`test_aerodrome_helper.py`)
load it as a module on a fake root; they also run under Python 3.10.

## `bootstrap.sh`

The curl installer (`bash <(curl -fsSL https://install.aerodromeadsb.com)`);
it goes live as soon as `main` is pushed, so treat every change to it as
public-facing. Everything is a function until its last line, which runs
`main` — a download cut short never runs a partial script. Read-only test
hooks: `AERODROME_BOOTSTRAP_OS_RELEASE`, `AERODROME_BOOTSTRAP_UNIT` and
`AERODROME_BOOTSTRAP_SOURCE_ONLY=1` (define the functions without running
`main`); `test_bootstrap.py` uses them in a stub sandbox.

## `recover-sudoers.sh`

Refreshes Aerodrome's system permissions (the system helper and the sudoers
rule) only. It has no rules of its own: it runs the `install.sh` with the highest
`SUDOERS_VERSION` among its own tree, `<install>/update/`,
`<install>/update/aerodrome/` and `<install>/` (those that support
`--privileges-only`) as `install.sh --privileges-only --install-dir
<install>`. This is the command the Updates page shows:

```bash
sudo bash <install>/update/scripts/recover-sudoers.sh --install-dir <install>   # an update is staged
sudo bash <install>/scripts/recover-sudoers.sh                                 # the installed release
```

The older `sudo AERODROME_INSTALL_DIR=<install> bash …` form still works,
including piped (`curl … | sudo AERODROME_INSTALL_DIR=<install> bash`).
Piped with neither `--install-dir` nor `AERODROME_INSTALL_DIR`, it defaults to
`/opt/aerodrome`. A download cut short runs nothing (the script is one
function, called on its last line).
