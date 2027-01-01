# Installation & Operations Manual

This is the long-form documentation for installing, configuring, updating,
and operating Aerodrome. The README has the ~3-minute version; this file
has everything else.

If you just want to get the service running, jump to
[Installation](#installation). If you've already installed and need
something specific, the table of contents below has direct links.

## Table of contents

- [Requirements](#requirements)
- [Hardware sizing](#hardware-sizing)
- [Capacity planning](#capacity-planning)
- [Installation](#installation)
- [Demo mode (v3.1.0)](#demo-mode-v310)
- [Multi-distro support (v3.2.0)](#multi-distro-support-v320)
- [Remote access (optional)](#remote-access-optional)
- [Managing the service](#managing-the-service)
- [Updating](#updating)
- [Rolling back](#rolling-back)
- [Applying sudoers updates](#applying-sudoers-updates)
  - [System permissions](#system-permissions)
  - [Moving Aerodrome to another account](#moving-aerodrome-to-another-account)
- [Uninstalling](#uninstalling)
- [Configuration](#configuration)
  - [Receiver location](#receiver-location-for-the-distance-column)
  - [Aircraft types](#where-aircraft-types-come-from)
  - [Retention](#retention-per-tab)
  - [Logging](#logging)
  - [Stats](#stats)
  - [Data quality filters](#data-quality-filters)
  - [Military detection](#military-detection)
  - [Watchlist](#watchlist)
  - [Notifications](#notifications)
  - [If config.yaml can't be read](#if-configyaml-cant-be-read)
- [Performance diagnostic](#performance-diagnostic)
- [Backup and restore](#backup-and-restore)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)

## Requirements

- An ADS-B receiver on your network serving an `aircraft.json` endpoint
  (readsb, dump1090-fa, tar1090, PiAware, or any compatible).
- A Linux server with systemd and a supported package manager. As of v3.2.0,
  Aerodrome supports four distro families as tier-1 (see *Multi-distro
  support* below for what is tested on each release):
    - **Debian-family** — Ubuntu 22.04+, Debian 12+, Raspberry Pi OS, Linux Mint, Pop!_OS
    - **Fedora-family** — Fedora 40+, RHEL 9+, Rocky 9+, AlmaLinux 9+
    - **Arch-family** — Arch Linux (rolling), Manjaro, EndeavourOS
    - **openSUSE** — Tumbleweed, Leap 15.5+
  Any other distro with systemd + apt-get/dnf/pacman/zypper will likely
  install (the bootstrap warns and asks before proceeding; `--force` skips
  the question); see *Multi-distro support* below for details.
- Python 3.10+ (installed automatically by the install script if missing).
  Aerodrome's system helper (see *System permissions*) also needs a
  **system** Python 3.10 or newer in `/usr/bin`. RHEL 9 and its rebuilds
  (`python3` is 3.9) and openSUSE Leap 15 (`python3` is 3.6) need their
  newer Python package first: `sudo dnf install python3.11` /
  `sudo zypper install python311`. The installer tells you if this applies.

## Hardware sizing

What counts is how many aircraft your receiver hears at once and how
often Aerodrome checks for them (once a minute by default), more than
how many fly past in a day: a home receiver that sees 4,000 aircraft a
day can still be quiet.

- **Quiet** — most home receivers. A Raspberry Pi 4 with any SD card;
  1 GB of memory is enough. Everything is fast.

- **Moderate** — a high, clear antenna in busy airspace. A Raspberry
  Pi 4 with an SD card still works well, and 1 GB of memory is enough.
  The Stats page takes a few seconds to open; a USB SSD in place of the
  SD card makes it quicker.

- **Busy** — a far-reaching antenna in very busy airspace,
  especially when checking more often than once a minute. A Raspberry
  Pi 4 with 4 GB of memory and a USB SSD in place of the SD card, or a
  faster computer such as a Raspberry Pi 5 or a small PC. On a Pi 4 with
  an SD card Aerodrome still records every aircraft, but the Stats page
  can take 20 seconds to open.

Not sure? After a day, the Status page shows **Daily growth**: under
100k rows a day is quiet, 100k-300k moderate, over 300k busy.

We tested each level on a Raspberry Pi 4, with an ordinary SD card and
with a USB SSD.

### If pages get slow

- **Check once a minute.** In Configuration → Receiver, a Poll interval
  of 60 seconds (the default) stores a quarter of what 15 seconds does.
- **Keep less history.** In Configuration → Retention, 10 days instead
  of 30 leaves a third as much for each page to look through. On a big
  database the old history takes a few hours to clear, and Aerodrome
  keeps recording meanwhile.
- **Move from the SD card to a USB SSD.** The Stats page opens about
  twice as fast the first time.
- **In busy airspace, more memory helps:** a Pi with 4 GB is faster
  than one with 1 GB.
- **Check the Performance page** (gear menu → Diagnostics →
  Performance). It measures your own system and points out what's slow.

## Capacity planning

How much disk you need depends on receiver traffic, which varies a lot
with location and antenna setup. The two reference installs the project
has data for bracket the typical range:

| Traffic    | Rows/day | Daily growth | 7d retention | 30d retention | 60d retention | 90d retention |
|------------|----------|--------------|--------------|---------------|---------------|---------------|
| Quiet      | ~50k     | ~9 MB/day    | ~60 MB       | ~270 MB       | ~540 MB       | ~810 MB       |
| Busy       | ~715k    | ~118 MB/day  | ~830 MB      | ~3.5 GB       | ~7.0 GB       | ~10.6 GB      |

"Quiet" approximates suburban airspace with a modest antenna; "busy"
approximates urban airspace with a high-gain setup. Most installs land
somewhere between these two — pick the band closer to your receiver's
location.

The numbers above are estimates. Once your install has run for ~3 days,
Aerodrome measures the *actual* daily growth rate from your
`all_sightings` table (a rolling 7-day average) and shows projected
steady-state size for your real install in two places:

- **Status page → Capacity card** — current size, daily growth, projected
  settled size at current retention, free disk space, and a what-if
  expansion showing projections at 7/14/30/60/90/180 day retention values
  with headroom warnings.
- **Configuration → Retention tab** — a live preview line under the
  retention fields that updates as you change the All-history value, so
  you can see the projected impact before saving.

If your Capacity card shows headroom under 1.2× at your current
retention, the projected DB will come close to filling your disk — drop
retention or add storage. Aerodrome itself doesn't enforce any
disk-space safety margin, so this is a planning concern, not a runtime
one.

## Installation

Aerodrome has two install paths. The curl one-liner is the canonical
modern path — it auto-detects your platform, installs prereqs, downloads
the latest release with checksum verification, prompts for the bare
minimum config, and starts the service. The manual path stays
fully-supported for users who want to inspect the bootstrap before
running it, install offline, pin to a specific release, or work from a
git checkout.

### Option 1 — Curl install (recommended)

On a fresh host running any tier-1 distro (see Requirements above) with no
Aerodrome installed:

```bash
bash <(curl -fsSL https://install.aerodromeadsb.com)
```

That's it. The bootstrap walks through these steps:

1. **Platform check** — detects the distro family from `/etc/os-release`
   (Debian, Fedora, Arch, or openSUSE) and selects the matching package
   manager (apt, dnf, pacman, or zypper). On an unrecognized distro that
   has one of those package managers, it warns and asks before going on
   (`--force` skips the question) and then uses that package manager.
2. **Existing-install check** — stops if Aerodrome is already installed
   and points you at the in-app updater instead. It never deletes or takes
   over a folder: the install folder must be new, or an empty folder you
   can write to (see *The install folder* below).
3. **Prerequisites** — installs `curl`, `unzip`, `python3` and Python's venv
   module via the detected package manager if they're missing. (On Debian-family this is
   the separate `python3-venv` package; on Fedora, Arch, and openSUSE the
   venv module is bundled into the main `python3` package, so no separate
   install is needed.)
4. **Release resolution** — queries the GitHub Releases API for the
   latest release tag (or accepts `--version vX.Y.Z` to pin, which skips
   the lookup). GitHub limits these lookups per hour for each network; if
   yours has used them up, the bootstrap says so and, when GitHub reports
   it, when the limit resets.
5. **Download + verify** — pulls `aerodrome-vX.Y.Z.zip` and the matching
   `.sha256` file from the GitHub Releases page, verifies the checksum,
   and refuses to proceed if it doesn't match. It then checks the
   release's signature, and refuses a release that isn't signed (see
   *Signed releases*). All of this happens before the install folder is
   created.
6. **Mode + initial configuration** — first asks **Real receiver or
   demo mode?** (interactive menu — pick [1] for a real receiver, [2]
   to install a synthetic feeder alongside Aerodrome for testing). Then
   prompts for the bare minimum: receiver IP/port (skipped in demo mode),
   optional receiver latitude/longitude (enables the Distance column),
   and distance unit. Time zone is auto-detected from `/etc/timezone`
   or `timedatectl` and used silently — change it later in the web UI's
   Configuration page.
7. **Extract + handoff** — extracts to `/opt/aerodrome` (configurable with
   `--prefix`), patches `config.yaml` with the prompted values, and
   hands off to the bundled `install.sh`.
8. **install.sh runs** — creates a Python venv, installs dependencies,
   writes the systemd unit, installs Aerodrome's system permissions — a
   small root-owned helper and the `sudoers.d` rule that names it, checked
   with `visudo` before it takes effect (see *System permissions*) — and
   starts the service. On firewalld-managed hosts (Fedora, openSUSE)
   the bootstrap then opens port 8000 (see *Firewall handling*).

When complete, open `http://your-host:8000/` and visit the gear menu →
Configuration to adjust the auto-detected timezone, set up a watchlist,
enable push notifications, and configure the rest.

**Useful bootstrap flags:**

```
--prefix <path>        The install folder itself (default: /opt/aerodrome)
--version <vX.Y.Z>     Pin to a specific release (default: latest)
--from-zip <path>      Skip the GitHub fetch and install from a local zip
--allow-unsigned       Install a release that isn't signed: a version
                       before 3.4.213, or a zip you built yourself
--demo                 Demo mode: simulated aircraft, no receiver needed
--receiver-ip <ip>     ADS-B receiver IP (skips prompt)
--receiver-port <n>    Receiver port (skips prompt; default 8080)
--lat <n>              Receiver latitude (skips prompt)
--lon <n>              Receiver longitude (skips prompt)
--distance-unit <u>    mi / nmi / km (skips prompt; default mi)
--timezone <tz>        IANA tz name (skips prompt; default: system)
--force                Bypass OS-compat warning on unrecognized distros
                       (any distro with apt-get, dnf, pacman or zypper)
-y, --yes              Accept all defaults non-interactively (needs
                       --receiver-ip, or --demo)
-h, --help             Show full help and exit
```

Run `bash <(curl -fsSL https://install.aerodromeadsb.com) --help` to see
the same list at any time. The setup questions need a terminal: piped in
(`curl … | bash`) the bootstrap stops before downloading anything unless you
add `--yes --receiver-ip <ip>` (or `--yes --demo`).

**The install folder.** `--prefix` names the folder Aerodrome is installed
*into* — its files land directly in it — so use a folder of its own:
`--prefix ~/aerodrome`, not `--prefix ~`. The bootstrap refuses your home
folder, system folders (`/`, `/opt`, `/usr/local`, `/etc`, …) and paths
containing `"`, `\`, `$`, `%`, a control character (such as a tab) or a
trailing space (systemd can't use those in a unit file; spaces inside the
path are fine), and suggests a `<folder>/aerodrome` instead. Where
SELinux is enforcing it also refuses any folder inside a home folder,
because the service couldn't start from there (see "Install location"
below). The folder
must not exist yet, or be an empty folder you can already write: the
bootstrap never deletes anything in it and never changes the owner of a
folder it didn't create (it tells you the `chown` or `chmod` to run if you
want to use one anyway).

**What the bootstrap does NOT do**: configure remote access (Tailscale,
Cloudflare Tunnel, reverse proxy), set up backups beyond what Aerodrome
manages internally, or expose the service to the internet. See the
[Remote access](#remote-access-optional) section for those.

### Option 2 — Manual install (offline, git, version-pinned)

Use this path if you want to inspect the bootstrap before running it,
install offline from a release zip you've already downloaded, work from
a git checkout for development, or otherwise step outside the curl flow.

#### 1. Download

```bash
# From the GitHub Releases page:
#   https://github.com/preston-peterson/aerodrome/releases
# Or clone the repository:
git clone https://github.com/preston-peterson/aerodrome.git
cd aerodrome
```

#### 2. Configure

Edit `config.yaml` to set your receiver's address:

```yaml
receiver:
  ip: "192.0.2.10"            # Replace with your ADS-B receiver IP
  port: 8080                  # Your receiver port
  path: "/data/aircraft.json" # Path to aircraft JSON
```

#### 3. Deploy to your server

If running on the same machine, skip to step 4. Otherwise, copy to your
server:

```bash
rsync -av aerodrome/ user@your-server:/opt/aerodrome/
ssh user@your-server
cd /opt/aerodrome
```

#### 4. Install

> **Note:** Both `install.sh` and `uninstall.sh` need to be made
> executable before running. File-transfer tools like rsync, scp, zip
> extraction, and git checkouts on Windows often strip the executable
> bit, so this step is almost always needed.
>
> Alternatively, you can skip the `chmod` and run the scripts via
> `sudo bash install.sh` — `bash` doesn't care about the execute bit.
> Both forms work identically; pick whichever you prefer.

On the server, in your `/opt/aerodrome` directory:

```bash
chmod +x install.sh uninstall.sh
./install.sh
```

The install script:
- Installs Python 3 and required system packages
- Creates a Python virtual environment
- Installs Python dependencies
- Installs and starts a systemd service called `aerodrome`

When complete, open `http://your-server-ip:8000` in your browser.

> **Note:** The install script configures the systemd service to run as
> the account that runs it — with `sudo bash install.sh`, the account that
> typed `sudo`. To install for another account, give it the folder
> (`sudo chown -R <account>: /opt/aerodrome`) and run the script as that
> account — logged in as it, or with
> `sudo -iu <account> bash /opt/aerodrome/install.sh` (the account needs
> sudo rights for the install). Just don't run it from a root login.

**Bootstrap-from-local-zip variant**: if you'd prefer the bootstrap's
prompts and prereq detection without the GitHub fetch, the bootstrap
itself ships in the zip at `scripts/bootstrap.sh` and accepts a
`--from-zip` flag:

```bash
bash scripts/bootstrap.sh --from-zip ~/Downloads/aerodrome-vX.Y.Z.zip
```

This is the same flow as the curl one-liner but installs from your local
zip instead of downloading from GitHub. Useful for air-gapped installs. A
zip you built or changed yourself isn't signed, so add `--allow-unsigned`
(see *Signed releases*).

## Demo mode (v3.1.0)

Demo mode lets you install and explore Aerodrome with simulated aircraft
data when you don't have a real ADS-B receiver to connect to yet. The
dashboard comes alive with 50 simulated aircraft, watchlist hits,
occasional military traffic (the simulated fleet keeps ~5% in the US
military hex range), and occasional emergency squawks — so you can see
every part of the UI exercised before committing real hardware.

### Installing in demo mode

Three paths, depending on how you're installing:

**Via the curl one-liner — interactive:**

```bash
bash <(curl -fsSL https://install.aerodromeadsb.com)
```

The bootstrap will ask whether you have a real receiver or want demo
mode. Pick option 2 — it skips the receiver IP/port prompts but still
asks for latitude/longitude (those become the simulated receiver's home
position; aircraft cluster around them).

**Via the curl one-liner — non-interactive:**

```bash
bash <(curl -fsSL https://install.aerodromeadsb.com) \
    --demo --lat 37.62 --lon -122.38
```

**Via a manually-downloaded release zip:**

```bash
unzip aerodrome-vX.Y.Z.zip
cd aerodrome-vX.Y.Z/
chmod +x install.sh
./install.sh --demo --home-lat 37.62 --home-lon -122.38
```

This third path is independent of the bootstrap — useful for air-gapped
installs or when you want to inspect the install script before running
it. `install.sh --demo` patches `config.yaml` automatically, runs the
demo-watchlist seeder, and installs the synthetic-feeder systemd unit.

### What's running on a demo install

Two systemd services side by side:

- **`aerodrome.service`** — the main tracker. Reads `config.yaml` (which
  has `receiver.ip: 127.0.0.1` and the feeder's port, normally 8080, in
  demo mode) and polls the synthetic feeder at the same URL it would poll a
  real receiver.
- **`aerodrome-synthetic-feeder.service`** — the simulator. Serves
  `/data/aircraft.json` on `127.0.0.1` (port 8080 unless it was taken, see
  below) with a deterministic fleet
  of 50 aircraft (seed locked to `1903`, so the same simulated aircraft
  appear on every demo install everywhere and persist across restarts).

The feeder is bundled as `tools/synthetic_feeder/` in the release zip,
so demo installs don't need additional downloads.

Port 8080 is the first choice. If something is already listening on it,
`install.sh` takes the first free port of 8080, 8088 and 28080 and sets
`receiver.port` to match; a re-run keeps the port an existing feeder
already uses unless something else has taken it since. To choose the
port yourself, pass `--feeder-port <n>` to `install.sh`
(`./install.sh --demo --home-lat … --home-lon … --feeder-port 8090`); an
explicit port is used even if it looks busy, with a warning. The bootstrap
has no such flag.

### What you see in demo mode

- **A yellow banner** across every page reading "Demo mode — showing
  simulated data. Configure real receiver" with a link to the switch-to-real
  wizard.
- **A `[DEMO]` prefix on every push notification** — so if you've
  configured ntfy, messages arrive as "[DEMO] Military aircraft spotted"
  rather than alarming you with what looks like a real alert.
- **A confirmation dialog when you click "Track ↗"** on any aircraft,
  explaining that the ICAO is simulated and external trackers won't
  find it. "Continue anyway" still opens the link if you want to see
  what FlightAware/airplanes.live returns; "Cancel" closes the dialog.
- **An 8-aircraft starter watchlist** seeded at install time. The
  entries are labelled "Demo: regular #1" through "#8" so they're easy
  to identify (and easy to clear when you switch to real mode).

### Switching to a real receiver

When you have an ADS-B receiver ready, the in-app switch-to-real wizard
handles the transition cleanly. Visit **gear menu → Configuration →
Demo tab → Switch to real receiver →**, or go directly to
`/setup/switch-to-real`.

The wizard is a 4-step flow:

1. **Confirm intent.** With an explicit warning that the demo database,
   demo watchlist, and any accumulated stats will be permanently
   deleted — switching to real mode is destructive of demo state.
2. **Enter real receiver details.** IP, port, optional latitude and
   longitude, optional path override.
3. **Execute.** The server tests reachability of the new receiver first
   (catches typo'd IPs before destroying anything), then stops and
   removes the synthetic-feeder service, deletes the demo database,
   clears the watchlist, updates `config.yaml`, and restarts the
   aerodrome service. Live progress shows each step.
4. **Confirmation.** Your real receiver should start populating the
   dashboard within ~60 seconds. The yellow demo banner disappears on
   the next status poll; the `[DEMO]` prefix drops off notifications
   automatically.

### Uninstalling a demo install

`./uninstall.sh` removes both services (`aerodrome.service` and
`aerodrome-synthetic-feeder.service`) the same way it removes a real
install. The synthetic feeder is detected and cleaned up automatically;
no special demo-mode uninstall flag is needed.

## Multi-distro support (v3.2.0)

Aerodrome supports four Linux distro families as tier-1, and best-effort
support for any other systemd-based distro with one of the recognized
package managers.

**What is tested.** Every release runs on the maintainer's own install
before it is published. Releases that change how Aerodrome is installed on
each distribution (packages, paths, the bootstrap) are also tested on
Ubuntu 24.04, Debian, Fedora, Arch and openSUSE Tumbleweed virtual
machines; releases that change Aerodrome's system permissions (the helper
and its sudoers rules) on Ubuntu 24.04 and on Ubuntu 26.04 (whose `sudo`
is sudo-rs) — on other distributions those are checked by tests that
imitate them. The other distributions and versions listed above are
expected to work but aren't tested on each release. RHEL 9, Rocky 9, AlmaLinux 9 and openSUSE Leap 15 ship a `python3`
older than 3.10: install `python3.11` (dnf) or `python311` (zypper) first —
Aerodrome's system helper runs under it (see *System permissions*).

### Tier-1 families

The bootstrap and `install.sh` automatically detect the distro family
from `/etc/os-release` and use the appropriate package manager:

| Family       | Detection IDs                                                    | Refresh                 | Install                              |
|--------------|------------------------------------------------------------------|-------------------------|--------------------------------------|
| **Debian**   | `debian`, `ubuntu`, `raspbian`, `linuxmint`, `pop`, `elementary`, `neon`, `kali`, `parrot` | `apt-get update`         | `apt-get install -y`                 |
| **Fedora**   | `fedora`, `rhel`, `centos`, `rocky`, `almalinux`, `amzn`, `ol`   | *(auto-refresh on install)* | `dnf install -y`                    |
| **Arch**     | `arch`, `manjaro`, `endeavouros`, `garuda`, `artix`, `cachyos`   | *(none; part of the install)* | `pacman -Syu --needed`          |
| **openSUSE** | `opensuse-*`, `sles`, `sled`                                     | `zypper refresh`        | `zypper install`                     |

On Arch the install is a single `pacman -Syu --needed`, because Arch doesn't
support refreshing the package lists and then installing one package (a
partial upgrade). That means the bootstrap brings the whole system up to
date when it installs prerequisites; it tells you so first.

For derivatives whose ID isn't listed, the family is inferred from
`ID_LIKE` in `/etc/os-release` — so most downstream distros that set
that field correctly (Pop!_OS reports `ID_LIKE=ubuntu debian`, etc.)
fall back to their parent family automatically.

### Package name differences

Python's venv module is a separate package on Debian-family
(`python3-venv`) but bundled into the main `python3`/`python` package on
Fedora, Arch, and openSUSE. The bootstrap handles this difference
transparently — it tests whether `python3 -c 'import ensurepip'` works
and only requests `python3-venv` if needed. You shouldn't have to think
about this.

On Arch and Arch derivatives the Python package is `python` (not
`python3`) and pip is `python-pip`. Everything else is identical across
families.

### Install location (v3.3.0)

Starting with v3.3.0, fresh installs default to `/opt/aerodrome` on
every distro. This is the FHS-blessed location for "add-on application
software packages" and matches the convention every other major
third-party Linux service uses. Three reasons it's the default:

1. **Works on every distro out of the box.** SELinux's targeted policy
   (Fedora, RHEL, openSUSE Tumbleweed) and AppArmor are both permissive
   in `/opt/`. Installing under `/home/` on SELinux-enforcing systems
   doesn't work — systemd can't `ExecStart` a binary in a user's home
   because the targeted policy denies it, so the bootstrap and
   `install.sh` refuse a home folder there before changing anything.
   `/opt/` avoids that entirely.
2. **One mental model.** All docs, scripts, examples, and support
   troubleshooting say `/opt/aerodrome`. No "your install location
   depends on your distro" footnotes.
3. **Cleaner backups.** Sysadmin convention: back up `/opt` and `/etc`,
   leave `/home` to user-managed sync. Aerodrome data lands in the
   right pile by default.

The bootstrap creates `/opt/aerodrome` via `sudo mkdir` and then chowns
it to the install user, so the rest of the install runs unprivileged
just like before. The systemd unit still runs as your regular user (not
root), the config file is still user-owned and editable, and the in-app
updater still works without needing sudo for file operations.

**Override:** Pass `--prefix <path>` to the bootstrap to install
anywhere else:

```bash
bash <(curl -fsSL https://install.aerodromeadsb.com) --prefix ~/aerodrome
```

This restores the pre-v3.3.0 layout if you have a strong preference.
It works only where SELinux isn't enforcing (it's off or permissive on
Debian, Ubuntu and Arch). Where it is enforcing (Fedora, RHEL, openSUSE
Tumbleweed), the bootstrap and `install.sh` refuse a folder inside a
home folder up front, before anything is downloaded or changed, and
point you to `/opt/aerodrome`.

**Existing installs at `~/aerodrome`:** keep working untouched. The
bootstrap never installs over an existing one: when Aerodrome is already
installed it stops and points you at the Updates page, and when an
Aerodrome folder (VERSION + main.py) is already at the `--prefix` — for
example what `uninstall.sh --purge` leaves behind — it stops too (run
`./install.sh` inside that folder to reinstall there, or move it aside).
No forced migration. If you ever want to move an existing install to
`/opt/aerodrome`, the procedure is:
uninstall (keeping data), reinstall to `/opt/aerodrome`, copy your old
`config.yaml` + `aircraft_history.db` over. The web UI's
*Configuration → Backup & Restore* page does that copy step for you
via a full backup/restore.

### Firewall handling

On Fedora, RHEL family, and openSUSE Tumbleweed, `firewalld` is active
by default with a restrictive `public` zone that blocks port 8000.
Aerodrome would be reachable from the install host (`localhost:8000`)
but not from other devices on the network. The bootstrap detects this
state and prompts to open port 8000 persistently on the public zone:

```
firewalld is active. Port 8000 (the web UI) is currently closed.
  Open port 8000 in firewalld so you can reach the dashboard? [Y/n]
```

Default answer is yes — almost every Aerodrome install wants the
dashboard reachable from a laptop on the same network. Say no if you
have a more restrictive zone setup or want to handle firewall rules
yourself. The exact commands the bootstrap runs are:

```bash
sudo firewall-cmd --add-port=8000/tcp --permanent
sudo firewall-cmd --reload
```

These are also printed if you decline the prompt, so you can run them
later. Debian/Ubuntu and Arch don't enable firewalld by default and
will skip this step silently.

When the bootstrap opens the port it records that in
`.aerodrome-firewalld-port` inside the install folder, and `uninstall.sh`
closes port 8000 only when that record is there — what the install
opened, the uninstall closes, and a port that was opened some other way
(another service may need it) is left alone: uninstall prints the close
command instead. Installs made before v3.4.145 have no record, so their
uninstall prints the command too.

### Best-effort tier (tier-2)

If your distro isn't in the tier-1 list but has both `systemctl` AND one
of `apt-get`/`dnf`/`pacman`/`zypper`, the bootstrap will warn and prompt
to continue. It'll then proceed with whichever package manager it finds,
using that family's package names (and `install.sh` does the same). This
covers obscure derivatives the explicit ID list doesn't enumerate.

Override the interactive prompt with `--force` (or `--yes`, which also
needs `--receiver-ip` or `--demo`):

```bash
bash <(curl -fsSL https://install.aerodromeadsb.com) --force
```

### What's not supported (tier-3 hard refuse)

The bootstrap refuses to run if either of these is true:

- **No systemd**: Aerodrome needs systemctl to manage its service. Init
  systems like OpenRC, runit, or s6 (Alpine, Void, Gentoo without
  systemd, etc.) aren't supported. You'd need to write your own service
  scripts; see *Manual install on unsupported distros* below.
- **No recognized package manager**: if none of apt-get/dnf/pacman/zypper
  is on PATH, the bootstrap can't install prerequisites. The same
  manual-install path applies.

### Manual install on unsupported distros

If you're on a distro the bootstrap doesn't support but you still want
to run Aerodrome:

1. **Install prerequisites manually**: Python 3.10+, pip, the venv
   module, curl, unzip. The exact package names depend on your distro.
2. **Download the release zip**: from
   `https://github.com/preston-peterson/aerodrome/releases/latest`.
3. **Extract it** to a directory like `/opt/aerodrome`.
4. **Set up the virtualenv manually**:
   ```bash
   cd /opt/aerodrome
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```
5. **Write your own service script** for your init system (OpenRC,
   runit, etc.). The command Aerodrome's service needs to run is:
   `/opt/aerodrome/venv/bin/python3 /opt/aerodrome/main.py start`. The
   service should run as a non-root user, restart on failure, and have
   network access.
6. **Edit `config.yaml`** to point at your receiver, and start your
   service.

Some Aerodrome features (the in-UI restart button, the sudoers-managed
update channel, the ntfy installer) assume systemd and will be inert on
non-systemd installs. The core dashboard, watchlist, stats, and
notifications all work fine without them.

## Remote access (optional)

Aerodrome listens on port 8000 by default. On your home LAN, that's all
you need. For access from outside your home network — and for push
notifications via a locally-hosted ntfy server to reach your phone while
travelling — use a WireGuard-style overlay network rather than
port-forwarding.

Recommended options:

- **[Tailscale](https://tailscale.com)** — the simplest path. Free for
  personal use, no configuration. Install the Tailscale daemon on your
  Aerodrome server and the Tailscale app on your phone; both devices
  get stable private addresses on the `100.64.x.x` range, reachable
  from anywhere. Aerodrome's web UI, the local ntfy server, and SSH
  all become accessible at the server's overlay address.
- **[Headscale](https://github.com/juanfont/headscale)** — self-hosted
  Tailscale-compatible coordination server if you prefer not to rely
  on Tailscale's hosted coordination.
- **[Netbird](https://netbird.io)** /
  **[ZeroTier](https://www.zerotier.com)** — similar WireGuard-based
  overlays with different tradeoffs.
- **Your own WireGuard** — Aerodrome works fine over any existing VPN.

**Opening Aerodrome by a name.** To block "DNS rebinding" (a malicious web
page pointing its own domain name at your Aerodrome to control it),
Aerodrome only answers requests addressed to a host name it knows. These
always work: IP addresses (including a Tailscale `100.x` address), `localhost`,
this machine's own host name, any single-word name (such as `example-host`),
names ending in `.local`, `.lan`, `.home.arpa`, `.internal`, `.localdomain` or
`.localhost`, and the host of `notifications.public_url`. Any other name (a
public DNS name, a reverse proxy's name, a Tailscale MagicDNS name such as
`example-host.example-tailnet.ts.net`) is refused with a 403 page until you
add it in Configuration → Web server → **Allowed hostnames**
(`web.allowed_hosts`, comma-separated, for example
`aerodrome.example.com, tracker.example.net`). The change applies without a
restart. If you're locked out, open Aerodrome by its IP address, which always
works, and add the name there.

**Why not port-forwarding?** Aerodrome has no authentication; it trusts
the network layer for access control. Exposing it directly to the public
internet would mean anyone who finds the port can read your data, edit
your config, and trigger restarts. Overlay networks close that attack
surface entirely — only devices you've joined to your overlay can reach
the service.

## Managing the service

```bash
sudo systemctl status aerodrome      # Check status
sudo systemctl restart aerodrome     # Restart (after config edits)
sudo systemctl stop aerodrome        # Stop
sudo journalctl -u aerodrome -f      # Follow live logs
```

## Updating

Aerodrome has three update paths, listed by ease of use. The GitHub
channel is the canonical path for most users — discovery and apply are
both one-click from the dashboard. The local-zip upload is for users
who want to apply a specific release zip, such as one downloaded on
another computer. The direct-rsync path is the scripted-deployment
fallback, and the way to update to a build of your own.

### Option 1 — In-app GitHub channel (recommended)

No SSH, no downloads, no terminal.

1. **Open the Updates page** via the gear menu → "Check for updates" or
   directly at `/updates`.

2. **The GitHub card** at the top of the page shows the latest release
   on GitHub. The background scheduler checks this on a configurable
   cadence (Configuration → Updates tab — daily, weekly, monthly, or
   never). The Updates page reads cached state from the database and
   doesn't hit GitHub on every page load.

3. **When a new release is available**, the GitHub card shows a banner
   with the version number and an "Apply update" button. Click it and
   the server:
   - Fetches `aerodrome-vX.Y.Z.zip` and `.sha256` from the GitHub
     Releases page for that tag.
   - Verifies the SHA256 checksum (refuses to proceed if it doesn't
     match).
   - Checks the release's signature, and refuses a release that isn't
     signed (see *Signed releases* below).
   - Stages the zip into the update directory and runs the same apply
     flow as a local-zip upload (Option 2 below): unpacks and test-loads
     the new version to the side, switches it in, restarts the service,
     and puts the previous version back on its own if the new one
     doesn't start.
   - Your browser reconnects automatically after a few seconds.

4. **You can also configure notification surfaces** so you don't have
   to visit the Updates page to know there's something to apply.
   Configuration → Updates tab has three independent toggles:
   - **Show banner on /updates** — in-card banner with the Apply button
     (default on).
   - **Light the gear-menu badge** — amber dot on the gear menu across
     every admin page when an update is available (default on).
   - **Send ntfy push notification** — a message to your phone when a new
     release is out, and when an automatic update installs one, fails or is
     put back (default off). Each release is announced once. The same switch
     is on the Notifications tab as **Aerodrome update**, and notifications
     have to be turned on there.

5. **"Check now"** — the button on the GitHub card forces an immediate
   GitHub check regardless of the configured cadence. Useful if you've
   just seen a release announcement and don't want to wait for the next
   scheduled poll.

6. **Automatic updates** (Configuration → Updates → Automatic updates,
   off by default). Pick a day (every day, or one day a week) and a time
   (in the time zone set on the Display tab). At that time Aerodrome checks GitHub and,
   if the latest release is newer, installs it exactly as the Apply
   button does. Handy for a display board or kiosk nobody sits at: the
   board reloads itself at 04:00, so the default of 03:00 has it showing
   the new release by morning.
   - It runs in the hour after the set time. If Aerodrome was off for
     that whole hour, it waits for the next scheduled day rather than
     updating in the middle of the day.
   - A release that didn't start (so the previous version was put back),
     or that the apply refused (for example, the sudoers rule needs a
     refresh), is never installed automatically again; the next newer
     release is. Apply it by hand to see what it needs.
   - The GitHub card shows when the next run is and what the last one
     did. With **Send ntfy push notification** on, your phone hears when
     it installed a release, put one back or needs you; a message that
     falls in quiet hours waits until they end.

The whole channel can be disabled at Configuration → Updates → "Update
channel enabled" if you'd rather manage updates entirely manually.

### Option 2 — Upload via the web UI (local zip)

For applying a specific release zip rather than the latest GitHub
release. No SSH required.

1. **Download the release zip** from the GitHub Releases page (or
   wherever you got the zip).

2. **Open the Updates page** in your browser.

3. **Drag the zip onto the "Upload a release zip" drop zone** (or
   click it to open a file picker). The server extracts the zip,
   validates that it contains a `VERSION` file and `main.py`, stages
   it and checks its signature. The Local update card shows the staged
   version and whether it's signed.

4. If it's signed and newer than what's running, click **Apply
   X.Y.Z & restart**. The server will:

   - Copy the release to the side (`.update-staging-<timestamp>/`).
     `config.yaml`, `aircraft_history.db*`, `logs/`, `venv/`,
     `.tracker.pid`, `.backups/` and `update/` are never part of it.
   - If the release's `requirements.txt` lists different packages,
     install them into `venv/` (`pip install -r requirements.txt`)
   - Test-load the new version in a fresh Python process. If it can't
     load, the update stops here with the reason and nothing of
     Aerodrome's own changes (see below)
   - Switch the new files in all at once, clear the `update/` folder
     (except its README) and restart the service via `systemctl`
   - Your browser will reconnect automatically after a few seconds.
     About 30 seconds after the new version answers, the update is
     confirmed and the previous version is kept in
     `.backups/<timestamp>/`. Files earlier releases left in the install
     folder that no release ships any more (the test suite and release
     tooling, such as `test_*.py` and `bump-version.sh`) are moved into
     the same folder then. A git checkout keeps them.

That's it. If you'd rather stage updates from the command line (handy
for scripted workflows), you can drop the
unpacked release into `/opt/aerodrome/update/` via rsync or scp:

```bash
rsync -av aerodrome/ user@your-server:/opt/aerodrome/update/
```

Either staging path (UI upload or rsync) ends up in the same place;
click **Apply** in the UI to finish.

### Option 3 — Direct rsync + restart (scripted / fallback)

If the web UI isn't available (service not running, permission issue
with the sudoers rule, etc.), or if you're scripting deployments, you
can update directly:

```bash
rsync -av \
  --exclude='aircraft_history.db' \
  --exclude='logs' \
  --exclude='venv' \
  --exclude='.tracker.pid' \
  --exclude='config.yaml' \
  --exclude='.backups' \
  --exclude='update' \
  aerodrome/ user@your-server:/opt/aerodrome/

ssh user@your-server "sudo systemctl restart aerodrome"
```

Single-line version for terminals that mangle line continuations:

```bash
rsync -av --exclude='aircraft_history.db' --exclude='logs' --exclude='venv' --exclude='.tracker.pid' --exclude='config.yaml' --exclude='.backups' --exclude='update' aerodrome/ user@your-server:/opt/aerodrome/
```

### Signed releases

From version 3.4.213, every release is signed: it carries a list of its
files (`RELEASE-MANIFEST`) and a signature of that list that only
Aerodrome's maintainer can make. The checksum on GitHub shows that a
download arrived intact; the signature shows who made it, even if someone
else got into the GitHub account.

From version 3.4.214, a release that isn't signed is refused, and so is one
with a file changed, added or removed since it was signed. Options 1 and 2
and automatic updates check this before any of the new version runs, and
the Updates page names the files. The one-line installer checks it before
it creates the install folder.

- **If the Updates page names a file you recognise**, it may be one your
  computer added while copying (such as `.DS_Store`), or one left in
  `update/` from another release. Delete it and click **Check again**.
  Otherwise, download the release again from GitHub.
- **Versions before 3.4.213 aren't signed.** To install one from scratch,
  add `--version vX.Y.Z --allow-unsigned` to the one-line installer. The
  Updates page can't go back to one: see *Rolling back* below, or use
  Option 3.
- **A release you built or changed yourself isn't signed either.** For a
  new install, use `bash scripts/bootstrap.sh --from-zip <zip>
  --allow-unsigned`. To update an install, use Option 3.
- **Files you copy into place yourself (Option 3) and git clones aren't
  checked:** running `./install.sh` or `git pull` works as before.

Only use `--allow-unsigned` when you know where the release came from.

To check a release yourself, unpack it and use the checker from your own
install:

```
python3 /opt/aerodrome/release_signature.py verify path/to/aerodrome-vX.Y.Z
```

### What an in-app update does when something is wrong

Options 1 and 2 check the new version before they change anything:

- **Applying takes a few seconds longer** than it used to: the new
  version is unpacked and test-loaded to the side first.
- **A release that can't load is refused** with the reason (the file and
  line of a syntax error, or the package that's missing). Aerodrome's
  files are left as they were and the release stays staged, so you can
  fix the cause and press Apply again.
- **Python packages.** If the new release changes its requirements, the
  packages are installed before the test-load — and they stay installed
  even if the update is then refused or later rolled back (Aerodrome's
  Python environment is shared by every version). If installing them
  fails but the new version still loads, the update goes ahead; the
  Updates page says so, with the installer's message under Details (it
  is logged too).
  If the version you're running no longer loads with the new packages,
  the log says so, because going back to it would then fail too.
- **The first start after a big upgrade can take several minutes** (a
  one-time rebuild of data summaries, then the database upgrade). After
  4 minutes the Updates page says it is still starting and keeps
  checking; you can also watch `sudo journalctl -u aerodrome -f`. If you
  restart Aerodrome twice while that first start is still running, the
  update counts as failed and is rolled back — apply it again and let it
  finish.
- **The same version, or an older one,** is refused (409). Re-installing
  or going back is possible through the API only:
  `POST /api/updates/local/apply?allow_reinstall=true` or
  `?allow_downgrade=true`, and only to a signed release (3.4.213 or
  later; see *Signed releases*).
- **One maintenance task at a time.** While an update, restore,
  server-side backup or config import is running, the others are refused
  with what's running and when it started.

### Updates need a restart permission

An in-app update restarts Aerodrome through the sudo rule that
`install.sh` sets up (see *System permissions*). Without it — an install made by hand, a rule that
was removed, or Aerodrome started outside systemd — an update is refused
before anything changes: "The update was not applied: Aerodrome can't
restart itself on this install". Put the rule back with the command in
*Applying sudoers updates* below (or re-run `install.sh`), or update by
hand (Option 3).

### Security fixes in the packages Aerodrome uses

An update also installs newer versions of the Python packages Aerodrome
runs on, but only when the release asks for them. Every release is checked
against the published list of known security problems, and asks for a fixed
version when there is one, so keeping Aerodrome up to date keeps its
packages up to date. The computer's own updates (`sudo apt upgrade` and the
like) are still yours to install; they cover Python itself.

### Moving to a newer Python

An update that needs a newer Python than yours is refused before anything
changes, and Aerodrome keeps running as it was. A newer Python comes with a
newer release of the computer's system: Ubuntu 22.04 has 3.10 and Ubuntu 24.04
has 3.12, for example.

After moving the system, give Aerodrome a fresh `venv` folder. Your settings
and history aren't in it. In Aerodrome's folder, as the account it runs as:

```bash
sudo systemctl stop aerodrome
mv venv venv-old
python3 -m venv venv
venv/bin/pip install -r requirements.txt
sudo systemctl start aerodrome
```

Once Aerodrome is back up, delete `venv-old`.

### Config auto-migration (all paths)

Regardless of which update path you use, Aerodrome handles config
schema changes automatically. **If the new release adds config keys
your `config.yaml` doesn't have yet, they're auto-merged in with their
defaults and your previous config is backed up as
`config.yaml.bak.<timestamp>`.** Your existing values are never
overwritten. The 5 most recent backups are kept; older ones are pruned
automatically. Both the backup and the merged config are written all or
nothing: if the disk is full, `config.yaml` is left exactly as it was
(and the new keys use their defaults until there is space).

The service logs what was added, so you can see new settings at:

```bash
sudo journalctl -u aerodrome -n 50
```

If you'd rather overwrite your config entirely (e.g. to get fresh
comments), drop the `--exclude='config.yaml'` from the rsync command.

## Rolling back

**Automatically.** If a release applied in the app (Options 1 and 2)
fails to start twice, Aerodrome puts the previous version back on its
own — at once, without counting, if the disk is too full to record the
attempt — and records which version was put back and why in
`.update-last-result.json` and the service log
(`GET /api/maintenance/status` returns it). The Updates page shows it
in a banner, with the reason under Details, until you dismiss it.

- The previous version's files wait in `.update-old-<timestamp>/` until
  the new version has answered for about 30 seconds; then they move to
  `.backups/<timestamp>/`. That folder is what a rollback puts back: if
  it is deleted before then, there is nothing to put back, and Aerodrome
  keeps the new version (and says so in the service log) instead of
  rolling back.
- A release that was rolled back is kept in `.update-failed-<timestamp>/`
  (the newest two) in case you want to look at it. (On a full disk that
  doesn't support hard links, some of its files may be missing there.)
- `config.yaml` goes back to the copy taken just before the update (a new
  version may add settings to it on its first start). A setting changed
  in the half-minute between the new version's first answer and its
  confirmation is undone too if that version then fails and is rolled
  back. (A restart you ask for from the new version's own pages confirms
  the update first, so it never causes a rollback.)
- Changes the newer version made to the database stay. Every release
  keeps the database readable and writable by the release before it, so
  the previous version works with it.

**By hand.** To go back to the version before a confirmed update, use
the snapshot in `.backups/<timestamp>/`. It holds the older version's
copies of the files the newer release replaced — not a full release —
and any leftover files from earlier releases that the update moved
aside (copying those back is harmless).
Move aside the files the snapshot doesn't have first, so none of the
newer release's are left behind:

```bash
ssh user@your-server
cd /opt/aerodrome
ls -1 .backups/            # pick the snapshot (a YYYYMMDD-HHMMSS folder)
TS=TIMESTAMP               # replace with the folder name
sudo systemctl stop aerodrome
# 1. List the entries the snapshot doesn't have (your own files are
#    skipped). These are what the newer release added — plus any file the
#    newer release stopped shipping, which the older version may still need.
for f in *; do
  case "$f" in config.yaml*|*.db|*.db-wal|*.db-shm|*.pre-restore|logs|venv|update) continue ;; esac
  [ -e ".backups/$TS/$f" ] || echo "$f"
done
# 2. Check that list and move those entries aside (don't delete them):
mkdir -p ".rollback-$TS" && mv -- NAME1 NAME2 ".rollback-$TS/"
# 3. Put the older version's files back and start it:
cp -a ".backups/$TS/." ./
sudo systemctl start aerodrome
```

If the older version then fails to start because a file is missing,
move that file back from `.rollback-$TS/` and start it again.

`.backups/<timestamp>/` holds the release's own files only — your
`config.yaml` and database aren't in it and don't need restoring (if you
opted in to a database snapshot, it's there as `<database>.snapshot`;
delete the copy `cp` put in the install folder, or use it to restore the
database too). Aerodrome keeps the 5 most recent snapshots; older ones
are pruned automatically.

## Applying sudoers updates

Some releases add new system-level operations — things like "install
the local ntfy server" or "write a systemd unit" — that require new
entries in `/etc/sudoers.d/aerodrome`. Aerodrome detects when a staged
release needs a sudoers refresh and shows you an amber "Sudoers update
required" banner on the Updates page *before* letting you apply. The
Apply button is disabled until the sudoers file is refreshed.

**Why doesn't Aerodrome just update the sudoers file automatically?**
Because that would be a permission-escalation risk. If the Aerodrome
service (running as a non-root account) could write new sudo rules
for itself, any compromise of the service would let an attacker grant
themselves arbitrary root privileges. Keeping the refresh a manual
step means you explicitly consent to each permission change.

**What do I do when I see the banner?** SSH to your server and run the
command the banner shows — copy it with the button next to it. For a
staged update it looks like:

```bash
ssh user@your-server
sudo bash /opt/aerodrome/update/scripts/recover-sudoers.sh --install-dir /opt/aerodrome
```

This only refreshes Aerodrome's system permissions. The script runs
whichever copy of `install.sh` — the staged one or the installed one —
carries the newest permission rules, in a mode (`--privileges-only`) that
installs Aerodrome's system helper and rewrites `/etc/sudoers.d/aerodrome`
(see *System permissions*): the new rules are checked with `visudo` first
and swapped in all at once, after the helper they name, so a failed check
leaves the old file exactly as it was. If Aerodrome manages a local
notification server, the refresh then moves it to its restricted setup
(see *Notifications*). It doesn't reinstall or restart Aerodrome or change
anything else (your config, database, logs and venv are untouched), it
keeps the account Aerodrome runs as, and it never replaces newer
permission rules with older ones. You don't need to stop the service
first. After running, click **Re-check** in the modal; once the version
matches, the Apply button enables and you can proceed with the update
normally.

With no update staged (the banner on the Updates page says the
*installed* release expects newer rules), the command is the installed
copy: `sudo bash /opt/aerodrome/scripts/recover-sudoers.sh`. Older
Aerodrome versions show older forms of the command —
`sudo bash /opt/aerodrome/update/install.sh` or
`sudo AERODROME_INSTALL_DIR=/opt/aerodrome bash /opt/aerodrome/update/scripts/recover-sudoers.sh`
— and both do the same permissions-only refresh once a v3.4.145 or later
release is staged. Some older releases instead show
`sudo bash /opt/aerodrome/install.sh` (the *installed* installer) for a
staged update, for example on the upload card. That re-runs the release you
already have and writes *its* permission rules, so the prompt won't clear:
run `sudo bash /opt/aerodrome/update/install.sh` instead, or
`sudo bash /opt/aerodrome/update/aerodrome/install.sh` if the update was
staged into that folder.

After a deliberate rollback to an older release (v3.4.145 or later), a
re-run of its installer keeps the newer rules it finds (it says so, and
prints the command to use the older rules on purpose):
`sudo bash /opt/aerodrome/install.sh --privileges-only --allow-privilege-downgrade`.
Installers older than v3.4.145 don't check, and write their own rules —
the older, wider ones — so don't re-run one of those after rolling back.
The newer rules keep the older release working (it restarts, re-checks and
switches from demo mode as before); only its notification-server buttons
stop working until you update again, while notifications keep being sent.

**Run the command right after staging the update yourself.** It runs files
from the install folder and `update/`, which Aerodrome's own account can
write: run it when you have just staged the update, not for an update you
don't recognize.

### System permissions

Aerodrome runs as an ordinary account. The few things it does as root go
through `/etc/sudoers.d/aerodrome` (v3.4.150, rules version 6), which lets
that account run exactly:

- **Aerodrome's system helper**, `/usr/local/libexec/aerodrome/aerodrome-helper`
  — a small root-owned program (`root:root`, mode 0755) with a fixed set of
  checked actions: install, configure, upgrade or remove the local ntfy
  server, and move or remove the demo feeder. It checks every argument
  itself, writes only its own files (never through a symlink, never in a
  folder the account could write), and refuses anything else;
- **`systemctl restart aerodrome`** (the "Restart now" button and the
  restart after an update);
- **`cat /etc/sudoers.d/aerodrome`** (so the Updates page can compare rule
  versions);
- the demo feeder's stop, disable and unit-removal commands, and
  `systemctl daemon-reload`, which the previous release's "switch to a
  real receiver" uses (kept for one release so going back stays possible).

Nothing else: no file writes (that removal of the demo feeder's unit
aside), no other units. `install.sh` installs the
helper with the system Python it finds in `/usr/bin` (3.10 or newer; it
picks `/usr/bin/python3` when that is new enough, else the newest
`python3.1x`) and names that interpreter in the helper's first line, run in
isolated mode (`-IS`). The helper never runs from the install folder, and
the folder it lives in must be root's alone, or the installer stops. If no
suitable Python is found, the installer stops before changing anything and
names the package to install.

To see what is granted: `sudo -l -U <service account>`. To ask the helper
its version: `sudo /usr/local/libexec/aerodrome/aerodrome-helper version`.

**Which releases need this?** Most don't. The banner only appears
when a release genuinely changed the sudoers file — you'll see it in
the changelog for those releases too. After the refresh, every
subsequent release that keeps the same sudoers version applies with
no extra step.

### Moving Aerodrome to another account

Aerodrome's service runs as the account that installed it, and a re-run
of `install.sh` keeps that account: run without `sudo` by a different
account, it stops with a message before changing anything, and
`sudo bash install.sh` keeps the existing account. To move Aerodrome to
another account deliberately:

```bash
sudo systemctl disable --now aerodrome
sudo rm /etc/systemd/system/aerodrome.service
sudo systemctl daemon-reload
sudo chown -R <new-account>: /opt/aerodrome
# …and a database or log folder you keep outside the install folder, if any
# then, as the new account (logged in as it, or: sudo -iu <new-account>):
cd /opt/aerodrome && ./install.sh
```

On a demo install, do the same for `aerodrome-synthetic-feeder` first
(`disable --now`, remove its unit file, `daemon-reload`).

## Uninstalling

> **Note:** If you didn't run `chmod +x uninstall.sh` during install,
> or you pulled a fresh copy since then, you'll need to run it before
> the script can execute (file transfers strip the executable bit).

To remove Aerodrome completely:

```bash
ssh user@your-server
cd /opt/aerodrome
chmod +x uninstall.sh
./uninstall.sh
```

The uninstall script is interactive by default — it asks one question
per kind of data (database, backups, logs, config), naming the file or
folder and its size. If you want to skip the questions:

```bash
./uninstall.sh --purge   # Remove everything Aerodrome created (data included)
./uninstall.sh --keep    # Remove only the service and venv, keep all data
```

It always removes the systemd service(s), the sudoers rule and Aerodrome's
system helper, the Python virtual environment, runtime files
(`.tracker.pid`, `__pycache__`) and staged updates (`update/`). `--purge`
also removes:

- the database (wherever `data.db_file` points), its `-wal`/`-shm` files,
  its `.pre-restore` safety copies and the daily-summary state file;
- `.backups/` — pre-update snapshots, database snapshots **and the backup
  zips you made in the web UI**: copy any backup you want to keep out of
  `.backups/` first;
- the logs;
- `config.yaml` and its backups (`config.yaml.bak.*`,
  `ntfy-server.yml.from-backup.*`);
- a local ntfy server Aerodrome installed, with its cached messages (in
  `/var/lib/aerodrome-ntfy`, and in `/var/lib/ntfy` from before v3.4.150)
  and `/etc/ntfy/server.yml.pre-v6`, the copy of your config kept when it
  moved to its restricted setup. `/var/cache/ntfy` belongs to ntfy's own
  package and is never purged.

A database or log folder you keep *outside* the install folder is handled
file by file: from a log folder elsewhere only Aerodrome's own
`tracker.log*` files are removed (the folder goes too only if that leaves
it empty), and a database elsewhere is removed only if it really is an
SQLite database. System and home folders are never touched, whatever
`config.yaml` says. The install folder itself is not removed — the script
prints the command for that.

Run the `uninstall.sh` inside your install folder (a symlink to it works
too). It stops without changing anything when its folder isn't an Aerodrome
install (a copy kept somewhere else), when it is the copy inside a staged
update (`update/`; it names the right one), or when Aerodrome sits directly
in a system or home folder — remove that kind of install by hand.

Port 8000 in firewalld is closed only if the installer recorded opening
it (see *Firewall handling*); otherwise the close command is printed.
`--keep` never closes it.

The uninstaller does **not** remove system packages like `python3` or
`pip`, since those may be used by other applications.

## Configuration

All settings live in `config.yaml`. You can edit it two ways:

**Option 1 — Web UI (recommended)**

Open `http://your-server:8000/config` (or click the ⚙ icon →
Configuration in the header). Every setting from `config.yaml` is
editable with inline validation. Changes to live settings (retention,
distance unit, special aircraft) apply immediately. Changes to
restart-required settings (receiver IP, web port, etc.) show an amber
banner with a "Restart now" button.

The install script sets up a targeted `sudoers.d` rule so the
"Restart now" button works without a password (see *System permissions*
for everything it allows). It's removed automatically on uninstall.

**Option 2 — Edit the YAML directly**

```bash
nano config.yaml
sudo systemctl restart aerodrome
```

Either way, your edits are preserved on upgrade via the auto-merge
described in the [Updating](#updating) section.

Saving in the web UI (and adding or removing a watchlist entry) writes
`config.yaml` all or nothing: if the disk is full, nothing changes and
the save is reported as failed, with the reason. Settings that can only work on this machine are
checked when you change them: the web server's listen address must be
one of this machine's addresses (use `0.0.0.0` to listen on all of them),
its port must be free (not used by another program, and above 1023
unless Aerodrome's account may use lower ones), and the database file's
folder must exist. `config.yaml` is kept
readable by the account Aerodrome runs as only — it can hold API keys
and notification credentials.

A save replaces `config.yaml` with a new file. Two layouts are written
in place instead: a `config.yaml` that is a symlink into a folder
Aerodrome's account can't write, and a `config.yaml` that belongs to
another account but that Aerodrome's account may write (its owner and
mode are kept). A `config.yaml` Aerodrome's account can't write at all —
another account's, or one you made read-only — is never changed: the
save fails and says why.

### If config.yaml can't be read

If `config.yaml` is empty, cut short or has a YAML mistake when
Aerodrome starts — typically a hand edit with a typo — Aerodrome doesn't
stop. It starts on the last settings that worked
(`.backups/config.yaml.last-good`, refreshed every time Aerodrome starts
and can listen on its address — a save in the web UI changes it only at
the next start), keeps your file as
`.backups/config.yaml.broken.<date>`, logs a warning naming the copy
it used and its web port (`journalctl -u aerodrome`), and shows a notice
in Settings until you dismiss it. If there is no
last-good copy yet, it uses the newest automatic
`config.yaml.bak.<date>` that loads and whose database still exists.
`.pre-restore` copies — configs you deliberately replaced with a
restore — are never used. If nothing usable is found, Aerodrome stops
with a message saying so, as before.

To apply a hand edit that was set aside this way, fix it in
`.backups/config.yaml.broken.<date>` (`<install_dir>/venv/bin/python3 -c
"import yaml,sys; yaml.safe_load(open(sys.argv[1]))" <file>` shows where
the mistake is), copy it over `config.yaml` and restart.

The same applies to a listen address that can't be used: if
`web.host`/`web.port` in `config.yaml` can't be listened on (for
example, a port another program has taken since you saved it) and the
last settings that worked listen somewhere that can, Aerodrome starts
on those instead — again keeping your file in `.backups/`, logging a
warning and showing a notice in Settings until you dismiss it. Otherwise
it stops with the address error, as before, and
systemd tries again every 15 seconds. It never falls back to settings
that listen more widely than yours — all addresses (`0.0.0.0`) instead
of the one address you set, or a network address instead of
`127.0.0.1`: an address you narrowed on purpose that isn't up yet at
boot (a VLAN, Wi-Fi or VPN address) is waited for, not replaced.

`main.py stop` and `main.py status` only read `config.yaml`; they never
change it.

### Receiver location (for the Distance column)

To show distance from your receiver to each aircraft, set your
receiver's coordinates:

```yaml
receiver:
  latitude: 37.7749       # Your receiver's latitude
  longitude: -122.4194    # Your receiver's longitude
  distance_unit: "mi"     # "mi", "nmi", or "km"
```

Find your coords at [latlong.net](https://www.latlong.net/). If you
leave `latitude` or `longitude` as `null`, the Distance column is
hidden.

### Where aircraft types come from

Aircraft types come from the receiver. readsb sends each aircraft's type
code only when it is started with `--db-file`; dump1090-fa does not send
it at all.

Without that, Aerodrome looks the type up on hexdb.io in the background.
In one install that covered about 72% of live traffic. An aircraft with
no known type has no silhouette on the map and shows a plain chevron.

If you run readsb, starting it with `--db-file` gives the fullest answer.

For planes registered in the United States, Aerodrome also checks the type
against a copy of the FAA's aircraft registry that comes with it. When a
registration number moves to another plane, the lists receivers use can go on
naming the old one, so a small plane can show up as a business jet. If the
registry says it's another type, or the receiver sends none, the registry's
type is used. Planes already in your history are corrected when Aerodrome
starts after an update that brings a newer copy.

The receiver's type stays when:

- the registry's name covers more than one type (a Learjet 75 is registered
  as a Learjet 45) or isn't specific enough to tell;
- the plane is newer than the copy, or keeps flying faster or higher than the
  registry's type can;
- the plane is registered in another country.

Sightings already saved keep the type they were saved with.

### Where owner names come from

The owner on the map panel, the aircraft page and the board comes from
hexdb.io. For an airliner, hexdb usually names the airline that flies it.

readsb started with `--db-file` also sends each aircraft's registration and
its registered owner. Aerodrome keeps both:

- An aircraft hexdb doesn't know shows the receiver's owner and registration,
  and Search finds it by its registration.
- When the receiver names a different owner of record (often a bank that holds
  the aircraft in trust for the airline), the map panel and the aircraft page
  add a **Registered to** line with that name.

Either name can be out of date: the two lists are updated at different times.

### Retention (per tab)

```yaml
retention:
  military_days: 30
  watchlist_days: 30
  all_days: 30
  airport_days: 365
```

`airport_days` is how long the takeoffs and landings your receiver saw are
kept (shown on the aircraft page, in the Live map's airport panel and on the
Stats tab's Airports section). Each is one small row, so they are kept
much longer than the sightings they were found in: a year by default.

### Logging

```yaml
logging:
  level: "INFO"   # DEBUG, INFO, WARNING, ERROR
  dir: "logs"     # directory where tracker.log is written
```

`DEBUG` is useful when troubleshooting receiver connectivity or
hexdb.io resolution issues; `INFO` is the sensible default for normal
operation.

### Stats

```yaml
stats:
  enabled: true                # Set false to hide the Stats tab entirely
  refresh_interval: 300        # Auto-refresh every N seconds (0 to disable, otherwise 30-3600)
  track_gap_minutes: 5         # Gap threshold for "longest continuous track"
```

`track_gap_minutes` defines when a sighting series becomes a new
"track". If the receiver doesn't hear from an aircraft for more than
this many minutes, the current track ends. Prevents a brief dawn
sighting plus a reappearance at dusk from being reported as one
22-hour continuous track. Valid range 1–60; typical values 2, 5, 10,
15, or 30 minutes. Additional settings (timezone, card visibility,
new-record alert color, range rose configuration) are easiest to
manage through the web UI's Configuration page.

### Other settings

These keys are all in `config.yaml.example` with comments, and all are
editable on the Configuration page, in the tab named in the last column.

| Key | Default | What it does | Configuration tab |
|---|---|---|---|
| `receiver.poll_interval` | `60` | Seconds between polls of the receiver (5-3600). | Receiver |
| `receiver.no_aircraft_warning` | `auto` | How long the receiver may report no aircraft before the status turns amber: `auto` (3 polls), `0` (never warn), or a number of minutes (1-1440). Other problems still show as before. | Receiver |
| `receiver.track_link_provider` | `airplanes_live` | Which external tracker the "Track ↗" links open: `airplanes_live`, `flightaware`, `flightradar24`, `airnavradar` or `planefinder`. | Receiver |
| `web.allowed_hosts` | `""` | Extra host names you open Aerodrome by, comma-separated (see *Remote access*). | Web server |
| `display.date_format` | `MDY` | Which slash-separated dates Search accepts: `MDY`, `DMY` or `ISO` (ISO dates always work). | Display |
| `display.time_format` | `auto` | `auto` follows the browser's locale, or `12h` / `24h`. | Display |
| `display.show_routes` | `true` | Show each flight's origin and destination. `false` hides them everywhere and stops the lookups for them. | Display |
| `display.wallboard_layout` | `ask` | Default layout for the `/board` wall display: `ask` (a one-time picker on each new screen), `radar`, `board` or `hybrid`. Each screen can still choose its own. | Display |
| `flightaware.api_key` | `""` | Your own FlightAware AeroAPI key, for accurate routes. Blank uses only the free route list. | Display (FlightAware routes) |
| `flightaware.monthly_limit` | `900` | Lookups Aerodrome allows itself per calendar month (UTC), at $0.005 each; `0` turns lookups off. The page shows it as a dollar budget. | Display (FlightAware routes) |
| `flightaware.watchlist_lookups` | `false` | Look up the route when a watchlist or emergency message goes out, so the message shows it. Busy watchlist aircraft can use up a month's lookups quickly. | Display (FlightAware routes) |
| `map.airports` | `major` | Airports on the Live map and the display board: `off`, `major` (major and regional airports) or `all` (also small fields with a paved runway of 3,000 ft or more). Each screen's airport button can change it for that browser. | Map |
| `map.show_range_rings` | `true` | Show the distance rings around your receiver. | Map |
| `map.ring_distances` | `50, 100, 150, 200, 250` | Ring distances, in your distance unit. | Map |
| `map.follow_range_rose` | `false` | Use the Stats range rose's distance bands for the rings instead. | Map |
| `map.starting_view` | `fit_all` | How the radar frames itself when it first opens: `fit_all`, `fixed_zoom` or `fit_rings`. | Map |
| `map.fixed_zoom` | `9` | Zoom level (1-18) used when the starting view is `fixed_zoom`. | Map |
| `map.default_theme` | `auto` | Basemap tiles: `auto` (follows the app's theme), `light` or `dark`. The map's sun/moon toggle overrides it per browser. | Map |
| `map.carto_api_key` | `""` | Free CARTO key; without it the dark basemap is watermarked. Light maps work without one. The Map tab walks you through getting it. | Map |
| `map.type_shapes` | `true` | Draw a per-type aircraft silhouette instead of the generic chevron. | Map |
| `mcp.enabled` | `false` | Let an AI app look things up (see *AI apps* below). | AI apps |
| `mcp.watchlist` | `false` | Let its answers use your watchlist and its labels. | AI apps |
| `military.use_db_flags` | `true` | Also trust the receiver's own military flag. | Military |
| `stats.groups.*` | all `true` | Turns whole Stats sections on or off: `today`, `airports`, `extremes`, `composition`, `patterns`, `history`, `records`, `coverage`. `stats.cards.*` toggles single cards, and `stats.groups_order` sets the order. | Stats |

The **Airports** group on the Stats tab shows the takeoffs and landings your
receiver saw (today, and the busiest airports); how long that history is kept
is `retention.airport_days`.

### AI apps

An AI app such as Claude can look things up in Aerodrome, so you can ask
“What was that low plane around 3 pm?” or “Has N512XY been here before?” It's
off until you tick **Let AI apps connect** under Configuration → AI apps. That
page then shows the steps for Claude Code, Claude Desktop and other apps that
speak MCP (the Model Context Protocol).

- **It only reads.** An app can't change settings, install updates or spend
  your FlightAware lookups.
- **Answers go to the company that runs the AI app.** They say what flew by,
  how far away and in which direction, and which airports are near you, which is
  enough to work out roughly where you are. Your exact location, settings, keys
  and logs are never in an answer. An AI that runs on your own computer keeps it
  all at home.
- **Your watchlist is left out** until you tick the second box.
- **The app has to be on your home network.** Claude's website and phone app
  run elsewhere and can't reach Aerodrome.
- **There's no password**, like the rest of Aerodrome: while it's on, anyone on
  your network can connect an app to it.

If an app can't connect, check that it uses the address the page shows. An
address by name has to be one Aerodrome answers to (`web.allowed_hosts`, see
*Remote access*).

### Data quality filters

ADS-B data is noisy. Transponders misreport, receivers relay indirect
data, and the occasional garbage value sneaks through. Aerodrome
applies these filters and checks to keep bad data from polluting your
records and stats:

- **Type-aware speed and altitude ceilings.** A 696-kt reading on a
  Cessna 172 is garbage — a 172's max cruise is ~120 kt. Aerodrome caps
  each aircraft type at a physically plausible ground speed (e.g. 250 kt
  for light GA singles, 500 kt for other piston aircraft, 650 kt for
  turboprops, 280 kt for helicopters, 700 kt for airliners and large
  military jets, 1500 kt for fighters and unknown types) and altitude
  (50,000 ft for piston aircraft, 45,000 ft for helicopters, 60,000 ft for
  turboprops, airliners, large military jets and business jets, with no
  limit for other jets, balloons, gliders and unknown types). Readings above
  the cap are excluded from the fastest and highest all-time records and
  from Today's fastest and highest. The caps apply only to those; the raw
  value still appears on the Live tab, in Search and on the aircraft's page.
  An aircraft whose type isn't known can still set a wrong highest record,
  because there's nothing to compare it with.

- **Speed spike check.** A wrong speed is usually one reading out of line with
  the aircraft's own track: 467 kt, then 963 kt, then gone. A real speed holds,
  even a jet stream's 660 kt. So a speed only counts toward the fastest record
  and Today's fastest if the aircraft's reading just before or just after it,
  within 3 minutes (or two polls, if you poll more slowly than that), is within
  40 kt. An aircraft heard only once can't set either. This doesn't need to know
  the type, so it covers unknown types too. It's for speed only: wrong altitudes
  often repeat, so the next reading can't be trusted to disagree.

- **TIS-B / MLAT pseudo-target exclusion.** Some receivers (via
  dump1090 or readsb) relay aircraft position data they didn't hear
  directly — it came from ATC or from triangulation across a network.
  These show up with ICAO hex codes prefixed `~` and often have
  noisy altitude or speed values. Aerodrome excludes them from
  all-time records (but still stores them for visibility on the Live
  tab).

- **Retroactive self-heal.** When Aerodrome tightens a filter in a
  future release, a fastest or highest record that violates the new
  rule gets recomputed from the hourly history on next startup, which
  is kept however short your retention is. A bogus record stored under
  looser rules will quietly fix itself, with no notification. Individual
  readings older than your retention are gone, so the spike check can't
  look at them: a stored fastest record from that far back stays until
  it's beaten, and a replacement from that far back has to be close to
  the last speed kept for that hour.

These filters apply to the Stats tab's records and the "Today's
extremes" cards. They do not affect the Live, Watchlist, or Military
tabs — those show what the receiver saw, unfiltered, so you can spot
anomalies yourself.

### Military detection

Customize what counts as "military":

```yaml
military:
  callsign_prefixes:
    - "RCH"       # Air Mobility Command
    - "VV"        # Special Air Mission
    - "NATO"
    - "ARMY"
    - "NAVY"
    - "PAT"
  icao_prefixes:
    - "AE"        # US military block
  special_aircraft:
    "ADFDF9":
      label: "Air Force 1"
      color: "#3b82f6"
    "AE4AE6":
      label: "Air Force 2"
      color: "#22c55e"
```

### Watchlist

Track specific aircraft or entire aircraft types. Add via `config.yaml`
or the web UI:

```yaml
watchlist:
  - tail: "N12345"
    label: "Friend's Cessna"
  - icao: "A1B2C3"
    label: "Cool plane"
  - callsign: "UAL"
    label: "United flights"         # callsigns match by prefix
  - model: "Cirrus"
    label: "Any Cirrus aircraft"    # substring match against type + description
  - model: "G650"
    label: "Any Gulfstream G650"
```

Entry types:

- **`icao`** — exact 6-char hex code (`A1B2C3`). Most reliable since
  ICAO is always broadcast.
- **`tail`** — registration (`N12345`). Resolved to ICAO hex via
  hexdb.io when added.
- **`callsign`** — prefix match (`UAL` matches `UAL123`, `UAL9876`,
  etc.). No wildcards: type the start of the callsign, not `UAL*`
  (a `*` or `?` is refused, since it would never match).
- **`model`** — case-insensitive substring match against the
  aircraft's type code (e.g., `S22T`) and description (e.g.,
  `CIRRUS SR-22 Turbo`). Useful for watching every aircraft of a
  particular make or model. Changes take effect live on the next
  poll cycle.

Clicking the `+` button on any row in Live, Military, or All lets
you pick which identifier to use, including model when the aircraft
broadcasts a type/description.

To change an entry, click its pill on the Watchlist tab. The Edit
window lets you change what it matches by, the identifier and the
label, and shows which aircraft in range it would match right now.
Renaming the label moves the entry's past sightings to the new label,
so its history stays together (unless another entry uses the same
label: then they stay where they are). The pill's `×` removes it.

#### Alerts

Aerodrome can flash the Watchlist tab when a matching aircraft is
seen, so you don't need to keep the tab open to catch activity.
Configure in the web UI (gear → Configuration → Alerts) or directly in
`config.yaml`:

```yaml
watchlist_alerts:
  enabled: true
  trigger: "continuous_dismissable"   # "continuous_dismissable" | "continuous" | "live"
  effect: "pulse_dot"     # "pulse_dot" | "pulse" | "dot" | "flash"
  color: "#f59e0b"
```

- `trigger: "continuous_dismissable"` (the default) flashes any time a
  watchlist aircraft is visible; clicking the Watchlist tab dismisses it
  until the next new sighting. The dismissal survives a page reload.
- `trigger: "continuous"` flashes any time a watchlist aircraft is
  visible, until nothing is in range.
- `trigger: "live"` flashes only while a watchlist aircraft is
  transmitting right now (present in the receiver's live feed). It turns
  off by itself when the aircraft stops transmitting or leaves range, so
  there is nothing to dismiss.
- An older `trigger: "new"` in a config file is still accepted and is
  treated as `continuous_dismissable`; saving from the web UI rewrites it.
- `effect: "pulse_dot"` combines a soft pulse with a notification
  dot (recommended).
- `effect: "flash"` does a 3-second rapid attention-grabbing flash.
- Changes apply live without a service restart.

### Emergency alerts

The Emergencies tab can do the same when a plane in range squawks 7700
(general emergency), 7600 (radio failure) or 7500 (hijack). It's on by
default, in red, and has its own settings beside the watchlist's (gear →
Configuration → Alerts):

```yaml
emergency_alerts:
  enabled: true
  trigger: "continuous_dismissable"   # "continuous_dismissable" | "live" | "continuous"
  effect: "pulse_dot"     # "pulse_dot" | "pulse" | "dot" | "flash"
  color: "#ef4444"
```

- `trigger: "continuous_dismissable"` (the default) alerts from a new
  emergency until you open the tab, for up to a day. Each browser
  remembers what it has shown you.
- `trigger: "live"` alerts only while a plane is on the code.
- `trigger: "continuous"` alerts for a day after each emergency, even
  after you look.
- An emergency that lasted under a minute stops counting once it's over;
  that's usually a pilot dialing past the code.
- Whatever you choose, the tab is red for as long as a plane is on one of
  the codes, like the other tabs that plane is on.

For a message to your phone, turn on **Emergency squawk** on the
Notifications tab (see below).

### Notifications

Push notifications to your phone via [ntfy](https://ntfy.sh) when
notable events happen. Configure from the web UI (gear →
Configuration → Notifications) or directly in `config.yaml`:

```yaml
notifications:
  enabled: true
  url: "https://ntfy.sh/your-unique-topic-here"
  public_url: ""             # where your phone can reach Aerodrome (optional)
  priority: "default"        # min, low, default, high, max
  events:
    receiver_offline: true
    receiver_recovered: true
    watchlist_hit: false     # opt in for noisier events
    new_record: false
    special_aircraft: false
    daily_summary: false     # sent once a day at daily_summary.time
    emergency_squawk: false
    capacity_low: true       # ON by default: the disk is filling up
  cooldown_minutes:
    watchlist_hit: 10        # suppress same-aircraft repeats within 10 min
    special_aircraft: 30
    emergency_squawk: 60
  rate_limit_per_hour: 20    # overall ceiling across all events
  quiet_hours:
    enabled: false
    start: "22:00"
    end: "07:00"
  receiver_offline:
    consecutive_failed_polls: 5   # ~5 min at default 60s poll interval
  daily_summary:
    time: "20:00"            # HH:MM in your time zone; used when the event is on
  capacity:
    enabled: true
    recovery_notification: true
    headroom_threshold: 1.2
    disk_free_floor_mb: 1024
    disk_free_pct_floor: 0.05
```

**`public_url`** is optional: the address your phone uses to reach
Aerodrome, such as `http://192.0.2.10:8000` on your LAN, or a Tailscale or
reverse-proxy address. When it is set, tapping a notification opens the
matching page (a watchlist hit opens the Watchlist tab with the aircraft
highlighted, an emergency opens the Emergencies tab, a receiver-offline
alert opens `/status`), and alerts about an aircraft get a Track button. Leave it blank if your phone
can't reach Aerodrome directly; notifications still arrive, without the tap
action. The web UI also accepts requests addressed to this URL's host name
(see *Remote access*).

**Disk capacity alerts are on by default.** `capacity_low` fires once when
either the projected database size leaves less disk headroom than
`headroom_threshold` (default 1.2, the same ratio as the Status page's
Capacity card), or free disk drops below the larger of
`disk_free_floor_mb` (1024 MB) and `disk_free_pct_floor` (5% of the disk).
A "back to normal" message follows when the condition clears; it has to
improve by 10% beyond the threshold first, so a value hovering at the line
doesn't alert repeatedly. `capacity.recovery_notification: false` turns that
message off, and `capacity.enabled: false` turns the whole check off.

**Two setup paths:**

1. **Public [ntfy.sh](https://ntfy.sh)** — 30-second setup. Pick a
   hard-to-guess topic name (e.g., `aerodrome-<random>`), set the URL
   to `https://ntfy.sh/<your-topic>`, install the ntfy mobile app, and
   subscribe to the same URL. Topic name is your only auth, so keep
   it private. Public ntfy.sh has generous free-tier limits — more
   than enough for personal use.

2. **Self-hosted** — runs on the same host as Aerodrome (any tier-1 distro).
   The Notifications tab has a one-click installer that downloads the
   ntfy binary from GitHub (verified by SHA256), installs it as a
   systemd service, and auto-fills your subscription URL. Default
   port 2586, bind 0.0.0.0 so your phone on the same LAN can
   subscribe directly. For remote access, use
   [an overlay network](#remote-access-optional) rather than
   port-forwarding. The one-click install and upgrade need direct
   internet access from the server: they don't use a proxy.

**The local ntfy server's setup (v3.4.150).** Aerodrome's ntfy runs as an
unprivileged, sandboxed service: a temporary system account of its own
(systemd's `DynamicUser`), a read-only view of the system, and its message
cache in its own private folder, `/var/lib/aerodrome-ntfy` (only root and
ntfy can see it). Its unit and `server.yml` are written together by
Aerodrome's system helper, which checks after each restart that ntfy
answers again: when a settings change or the move fails that check, it
puts the previous files back (an upgrade or a first install that fails it
is reported, and keeps its files). A change cut off part-way — the helper
stopped, or Aerodrome restarted meanwhile — is settled the next time the
helper acts on the server (a save, Upgrade, the permissions refresh): kept
once ntfy answers on it, put back when it doesn't (a first install keeps
its files). An install made before v3.4.150 moves to this
setup when the permissions refresh for that release runs, or the next
time you save its settings in the Notifications tab; until then it keeps
running as root on its older setup (where the helper upgrades it only to
the latest ntfy release). Messages it had cached before the move aren't
carried over.

**How it works: Android vs iOS**

Real-time push from a self-hosted ntfy server works differently on
the two mobile platforms, and it's worth understanding which path
applies to you.

On **Android**, the ntfy app keeps a persistent HTTP streaming
connection open to your self-hosted server. When Aerodrome posts a
message, it travels directly: Aerodrome → your ntfy server → your
phone. No third party involved. This works out of the box as long as
your phone can reach the server (same LAN, Tailscale, or a reverse
proxy). If Android battery optimization is aggressive, you may need
to whitelist the ntfy app so the OS doesn't suspend its background
connection.

On **iOS**, persistent background connections are forbidden by Apple
— apps can only be woken up through APNs (Apple Push Notification
service), and APNs credentials aren't something you can set up
yourself. So the ntfy iOS app relies on a wake-up relay: when a
message arrives at your server, your server pings ntfy.sh with just
the message ID, ntfy.sh dispatches an APNs push to wake up your
phone, and then your phone fetches the full message body directly
from your server. The upstream relay is enabled by default in
Aerodrome's ntfy installer via:

```yaml
upstream-base-url: "https://ntfy.sh"
```

**Privacy note for iOS users:** enabling `upstream-base-url` means
ntfy.sh sees your topic names and message IDs (but NOT message
content — only the server can return the body). For most people this
is an acceptable trade-off for real-time push. If you prefer to
disable it, uncheck "iOS instant-push via ntfy.sh relay" in the
Notifications tab. Your iPhone will still see messages, but only on
manual pull-to-refresh.

**Base URL.** The installer auto-detects your LAN IP and sets it as
the `base-url` in the generated `server.yml`. If detection picks the
wrong interface (common on multi-homed hosts with Docker bridges,
VPNs, or Tailscale), you can edit the Base URL in the Notifications
tab — or use a Tailscale/reverse-proxy URL for remote access.
`base-url` must be reachable from your phone; `http://localhost`
won't work (that would be localhost on the phone, not on the server).
The field accepts only a plain web address — `http://` or `https://`,
a host name or IP, an optional port and path, such as
`http://192.0.2.10:2586` — and says what's wrong with anything else.
If an address saved earlier doesn't pass that check, the field shows
empty with a note under it; enter the address again.

**Settings you add to `server.yml` yourself.** Aerodrome rewrites
`/etc/ntfy/server.yml` from the settings it manages (address, port,
listen address and the iPhone relay) whenever you change the address
or the relay. If you've added your own settings to that file — an
`auth-file`, say — saving from the Notifications tab names them and
asks before removing them; if you cancel, nothing changes. The
permissions refresh doesn't remove them either: it leaves such a server on
its previous setup and prints the one command that finishes the move,
naming the settings it would remove, for example
`sudo /usr/local/libexec/aerodrome/aerodrome-helper ntfy-migrate --drop-custom-keys auth-file`.
Your file is kept as `/etc/ntfy/server.yml.pre-v6` (readable by root only)
whenever a move removes settings.
Aerodrome keeps the listen address only as `0.0.0.0:PORT`,
`127.0.0.1:PORT` or `:PORT`; if you set another one by hand, the
Notifications tab says so when you save — put it back to one of those
first (reinstalling the notification server also resets it).

**What each event fires on:**

- `receiver_offline` — collector fails N consecutive polls (default
  5 ≈ 5 min)
- `receiver_recovered` — receiver comes back after an outage
- `watchlist_hit` — any watchlist aircraft is sighted (per-ICAO
  cooldown applies)
- `new_record` — a new all-time record is set (fastest, highest,
  furthest, etc.)
- `special_aircraft` — an aircraft listed in `military.special_aircraft`
  appears
- `daily_summary` — an end-of-day digest (counts, records, watchlist
  hits), sent at `notifications.daily_summary.time` (default 20:00, in
  your time zone). Off by default.
- `emergency_squawk` — a plane in range squawks 7500, 7600 or 7700. One
  message per emergency, and a new one from the same plane waits for the
  cooldown (60 minutes). One that starts during quiet hours is sent when
  they end, if the plane is still on the code. Off by default, because a
  misconfigured transponder on the ground can sit on 7700 indefinitely.
- `capacity_low` — the disk-capacity alert (see above). **On by default.**

Messages about Aerodrome updates have their own setting,
`updates.github.notify.ntfy` (see *Updating*), shown on both the
Notifications and the Updates tab. Off by default.

**Test your setup** with the "Send test" button on the Notifications
tab. Works even when notifications are disabled, so you can verify
the URL is reachable before committing. The tab also shows a sliding
log of the last 20 notification attempts — sent or suppressed — with
the reason for each suppression (cooldown, rate limit, quiet hours,
etc.), which is the fastest way to debug why a notification didn't
arrive.

If a send fails, watchlist, special-aircraft and emergency alerts wait a
minute before trying the server again, doubling up to 10 minutes. A successful
send or saving your settings ends the wait. Other alerts are always tried.

## Performance diagnostic

Aerodrome stores one sighting for every aircraft in range on every
poll. A home receiver that sees a few thousand different aircraft a
day, polling once a minute, stores well under 100,000 sightings a
day. A far-reaching antenna in very busy airspace, polling every 15
seconds, can store close to a million. At the default 30-day
retention, that's up to ~30 million rows to keep indexed — the kind of
workload where query shape and index coverage start to matter,
especially on a Raspberry Pi with an SD card.

The `/performance` page measures your actual system rather than
letting you guess what's wrong. Open it from the gear menu →
Diagnostics → Performance (or go straight to `/performance`); it produces
a read-only snapshot covering:

- **Storage** — database file path, size including WAL/SHM.
- **Tables** — row counts per table with count-query timing,
  oldest/newest timestamps, and retention span.
- **Indexes** — which indexes exist on which tables.
- **Query timings** — representative queries the UI actually runs,
  covering the unique-aircraft, military and watchlist counts, the
  all-time aircraft total, the Stats tab's heaviest query, an aircraft
  page's lookups and Search. The list changes between releases. Each row is
  color-coded (green < 100 ms, amber 100–1000 ms, red > 1000 ms) and
  click to expand its `EXPLAIN QUERY PLAN`.
- **Disk I/O baseline** — 1 MB sequential read from the database file
  as a sanity check against slow storage.
- **SQLite + system** — version, platform, pragmas (journal_mode,
  page_size, cache_size, etc.).
- **Auto-generated hints** — specific warnings surface when the
  database is over 5 GB, any table is over 10 million rows, a query
  takes longer than 2 seconds, or disk throughput is under 15 MB/s.
  No hints means a healthy system.

Table sizes are not measured by default, because that reads the whole
database file; use the **Measure table sizes** button when you want them.

The Performance page also lists queries that recently took 500 ms or more,
so you can see what made a page slow without digging through log files.

A "Copy diagnostic report" button produces a plaintext dump suitable
for pasting into a GitHub issue. On plain-HTTP deployments (where the
browser blocks the modern clipboard API) a fallback modal shows the
report in a selectable textarea so you can copy it manually.

See `docs/PERFORMANCE.md` for tuning guidance — hardware
recommendations by activity level, retention-tuning options, and a
reference table for expected query timings at common row counts.

## Backup and restore

The Configuration page has a **Full backup** section that produces a
complete disaster-recovery zip in one click. It contains:

- `config.yaml` — all settings.
- `aircraft_history.db` — the full sighting database, snapshotted
  safely via SQLite's online backup API so the copy is consistent
  even while the service is actively writing new sightings.
- ntfy server config (if you're running a local ntfy server).
- A manifest with version, timestamp, and file sizes.

To restore to a fresh Aerodrome install: install the target version
on the new host, open the Configuration page, go to the Backup & Restore tab,
find **Restore from a full backup**, choose the zip and click
**Restore & restart**. Aerodrome checks the
backup, then restarts and switches to it (see *What a restore checks*
below). Your history and settings come back as they were — except
this machine's web address, port, database location and log folder,
which are kept — and a local ntfy server's settings come back as
described next.

For a local ntfy server, restore carries over only the settings
Aerodrome manages — address, port, listen address and the iPhone
relay — and installs ntfy first if this machine doesn't have it yet.
Anything else in the backup's `server.yml` is left out, and the
restore summary lists those settings by name. If the ntfy config on
this machine has settings you added by hand, or a listen address
Aerodrome doesn't keep, restore leaves it unchanged and saves the
backup's copy next to the install as
`ntfy-server.yml.from-backup.<timestamp>` (readable only by the
account Aerodrome runs as) for you to compare.

The zip is portable across hosts — you can back up on a Raspberry Pi
and restore onto an x86 box (or vice versa), as long as the target
is running the same Aerodrome version or a newer one. Different
Aerodrome versions handle config auto-migration the same way they
do on an in-place upgrade, and an older backup's database is upgraded
at the restart like any older database.

**Disk space.** Building a backup needs about twice the database's
size free (a consistent copy of the database plus the zip), plus
256 MB; a backup that wouldn't fit is refused instead of filling the
disk. A browser download is built in `<install_dir>/.backups/.tmp` and
its file is removed before the download starts, so a cancelled or
dropped download never leaves a database-sized file behind. Only one
backup download, server-side backup, restore or update runs at a time;
the others say what's running.

**Uploads.** A restore upload and an update upload are received into
`<install_dir>/.backups/.tmp` on the install's own disk instead of the
system temp folder (which is memory on some systems). A restore upload
needs about three times its size free there, plus the database's size
and 256 MB: the received file, its staged copy, and the room the
restore itself needs. One large upload is received at a time: a second
one, an upload while another maintenance task runs, or one that
wouldn't fit on the disk is refused straight away — before anything is
stored — with a message saying why. An upload that stops arriving for
two minutes (the browser's computer went to sleep, Wi-Fi dropped) is
cancelled, so it can't block the next one. A restore upload must be a
single backup file. Anything left in `.backups/.tmp` by a crash is
removed when Aerodrome starts.

**Privacy.** Backup zips hold your config and your database, so they
are created readable by the account Aerodrome runs as only, in a
`.backups/` folder only that account can open. Copy them off the
machine as that account (or with `sudo`). The first time v3.4.148 or
later starts (after an update to it, once the update is confirmed —
about 30 seconds after the new version answers), Aerodrome also makes
an existing `.backups/` folder, the backup zips in it, `config.yaml`
and the copies of it kept next to it
(`config.yaml.bak.<date>`, `.pre-restore` copies,
`ntfy-server.yml.from-backup.<date>`) private where they are readable by
other local accounts, and logs each change. It does this once (recorded
in `.backups/.private-modes-applied`): if you later open a mode up on
purpose — say, so a backup job running as another account can read the
zips — it is kept. Files that belong to another account, a `.backups/`
that is a link to another folder, and the database files are left as
they are.

### What a restore checks, and undoing one (v3.4.149)

**Checked first, switched at the restart.** Before anything changes, the
backup's database is unpacked next to your current one and checked (a
SQLite integrity check, the tables Aerodrome needs, and that it isn't
from a newer Aerodrome), and its `config.yaml` must load and pass the
same checks as a Settings save. Copies of your current database and
`config.yaml` are kept as `.pre-restore` copies (the database's next to
the database, `config.yaml`'s next to `config.yaml`). Nothing you're
running changes until Aerodrome restarts: it then switches to the
restored files before it opens the database, logs the outcome
(`journalctl -u aerodrome`), and shows it in Settings until you dismiss
it. A check that fails is reported with the reason, and nothing changes:

- a damaged or incomplete backup, one that isn't an Aerodrome backup, or
  one a tool re-packed with a compression method (or encryption)
  Aerodrome backups never use — zip it again with standard compression;
- a backup made by a newer Aerodrome — update Aerodrome first, then
  restore;
- not enough free disk space for the restored database, a copy of your
  current one and 256 MB of headroom on the database's disk;
- settings that wouldn't work here (they don't load, aren't UTF-8, are
  improbably large, use YAML anchors or aliases, or fail a Settings
  check). The refusal lists the problems. To restore just the history
  and keep this machine's settings — and its notification server, which
  a database-only restore never changes — choose **Restore database
  only** there.

**This machine's address, port, database location and log folder are
kept.** The backup's `web.host`, `web.port`, `data.db_file` and
`logging.dir` are replaced by this machine's (the restore lists which
ones differed), so a backup from another machine can't leave Aerodrome
listening on an address that doesn't exist here, reading an empty
database somewhere else, or failing to start over a log folder this
machine can't create. Change the port afterwards in Settings if you
want the old one. A `data.db_file` that is a symbolic link to another
disk stays a link: the restore works on the file it points to, on that
disk. If the backup lets the web UI answer to hostnames this machine's
settings didn't (`web.allowed_hosts`, or the host of
`notifications.public_url`), the restore names them.

**If the restored data doesn't load, your previous data comes back.**
When the restored database won't open or can't be upgraded, or
Aerodrome doesn't finish starting twice in a row, it puts the
`.pre-restore` copies back on its own, starts on your previous data and
logs why. (A web address that can't be listened on isn't the restored
data's doing — a restore keeps this machine's address and port — so
that start waits for it like any other start, and the restore finishes
once it can listen.) The copies are *moved* back, so after such
a rollback they no longer appear in the list. Sightings collected
between the restore and the restart aren't in the copies, so they don't
come back. In the rare case that a copy was deleted by hand before the
rollback, Aerodrome logs that it couldn't put the previous data back,
moves the restored database aside (as
`<database>.restore-failed.<date>`) and starts on an empty one, so the
web UI stays up to restore another backup.

**If Aerodrome can't restart itself** (no sudo rule, or a manual run),
the restore stays staged and applies at the next start within an hour:
restart Aerodrome the way you run it — `sudo systemctl restart
aerodrome` on a service install, or `python3 main.py restart` (or stop
and start it) for a manual run. Until
then, saving settings, the watchlist and other maintenance are refused
with "A restore is waiting for the restart", because the restart would
put the backup's settings over them. After an hour the restore is
dropped and nothing changes; restore again if you still want it.
Settings shows the restore as waiting meanwhile; to drop it sooner, use
**Cancel restore** there.

**The notification server's settings** from the backup are applied
right away, once every check has passed, not at the restart (ntfy is
its own service); a rollback, a cancel or the hour running out doesn't
undo them (a cancel says so). A database-only restore leaves this
machine's notification server as it is.

**Undo a restore.** Each pair of `.pre-restore` copies (listed under
**Restore safety snapshots**, by date) can be put back with its **Put
this back** button. It is a restore of those copies —
checked, switched in at the restart, rolled back if it doesn't load —
and a copy of your current data is kept first, so it can be undone the
same way. Putting a copy back doesn't use it up; like every pre-restore
copy, it is kept until three newer ones exist. The pair a waiting
restore would need is never pruned or purged. If `data.db_file` is a
symbolic link, the database's copies are made next to the file it points
to; those earlier versions made next to the link are still listed, put
back, pruned and purged. If your database is kept
outside the install folder, older `.pre-restore` copies next to it —
which versions before 3.4.149 never listed or removed — now appear
under **Restore safety snapshots**, and the first start of 3.4.149
keeps only the newest three (even if that update is later rolled
back).

### Server-side backup (v3.4.0)

The browser-mediated Full backup flow works well for small databases
but becomes impractical above a few GB — the browser becomes the
bottleneck. v3.4.0 introduces a server-side flow that writes the
backup directly to `<install_dir>/.backups/` on the host, then leaves
the off-host transfer to `scp` or `rsync`. This is the right model
for production-scale databases where the history is hundreds of MB
per day and retention is months or years.

**Creating a server-side backup:** open Configuration → Backup &
Restore → Server-side backup → "Create server-side backup". The
backup writes to `<install_dir>/.backups/aerodrome-backup-<timestamp>.zip`
with a sidecar `.sha256` file. It is built under `.backups/.tmp` and
only moved into place once complete, so an interrupted backup never
appears in the list (the next start removes what it left). Uses the same SQLite online-backup API
as the browser flow, so the service keeps running. The UI shows live
progress; on a busy host with 50 GB of history, expect 10–20 minutes.

**Moving the backup off-host:** click the "Copy scp command" button
next to any backup in the list — it copies a templated `scp` command
to your clipboard:

```bash
scp user@aerodrome-host:/opt/aerodrome/.backups/aerodrome-backup-20260512-150658.zip ./
```

Edit the username if needed, then paste-and-run from your laptop or
backup destination. For routine off-host backup, set up rsync from
cron on a separate host:

```bash
# On the backup destination, daily:
rsync -avP user@aerodrome-host:/opt/aerodrome/.backups/ ./aerodrome-backups/
```

**Restoring from a server-side backup:** copy the zip back onto the
host's `.backups/` directory (via scp or `cp` if it's already on the
machine), then in the UI use Configuration → Backup & Restore →
Server-side backup → click **Rescan** so the new file appears in the
Existing server-side backups list, then click **Restore from this**
on its row. The backup is checked, `.pre-restore` copies of your
current data are kept, and Aerodrome restarts to switch to it, same as
any other restore. Browser uploads above 2 GB are rejected with a message
pointing here — for large backups, this is the only working transport.
A restore reads the whole database once to check it: for a multi-GB
database on an SD card that takes a few minutes, and the web UI stays
usable meanwhile.

**Which flow to use:**

| Database size | Recommended flow |
|---|---|
| Under ~500 MB | Browser-mediated Full backup is fastest |
| ~500 MB – 2 GB | Either works; browser upload may need patience |
| Over 2 GB | Server-side backup — browser uploads stop working reliably above this |
| Over 50 GB | Server-side backup + filesystem snapshot considerations |

At very large scale (hundreds of GB), the right pattern shifts again
to filesystem-level snapshots (ZFS, btrfs, LVM) or WAL shipping;
those are out of scope for Aerodrome itself but the server-side
flow gives you the building block.

## Project structure

The main pieces of an install folder. For how they fit together, see
`ARCHITECTURE.md` in the repository; this list is deliberately short.

- `main.py` — entry point (`start`, `stop`, `status`, `restart`).
- `server.py` — the FastAPI web server and API.
- `collector.py` — fetches and classifies ADS-B data and keeps the database
  up to date.
- `notifier.py`, `ntfy_installer.py` — push notifications and the local ntfy
  server's installer.
- `updater.py`, `auto_update.py` — applying updates, rolling back, and
  scheduled automatic updates.
- `release_signature.py` — checks that a release is the signed one.
- `RELEASE-MANIFEST`, `RELEASE-MANIFEST.minisig` — the installed release's
  file list and its signature (not in a git clone).
- `restore_io.py`, `config_io.py` — backup restore and safe config reads and
  writes.
- `schema_migrations.py` — the versioned database schema.
- `privhelper.py` and `scripts/aerodrome-helper` — the only code that uses
  sudo, and the root-owned helper it calls (see *System permissions*).
- `config.yaml` — your settings; `config.yaml.example` — the reference
  defaults, also used to merge new keys in on upgrade.
- `templates/` and `static/` — the web pages and their scripts, styles,
  fonts, airport data and images.
- `install.sh`, `uninstall.sh`, `scripts/bootstrap.sh`,
  `scripts/recover-sudoers.sh` — installing, removing and refreshing system
  permissions.
- `tools/synthetic_feeder/` — the simulator used by demo mode.
- `docs/` — this manual and the other guides.
- `update/` — where a release is staged for the Updates page.
- Created at run time: `venv/`, `logs/`, `.backups/` and the SQLite
  database (`aircraft_history.db` by default).

## Troubleshooting

**The log says the system clock reads earlier than the newest sighting**

A computer with no battery-backed clock, such as most Raspberry Pis, can start
with the wrong time until it reaches a time server. For the first 15 minutes
after a boot, if the clock reads more than a minute earlier than the newest
sighting, Aerodrome waits for it before collecting, for up to 10 minutes, so
new rows don't carry the wrong time. After that it collects with the time it
has. The web UI is up throughout, and the Status page's Collector card says
it's waiting for the clock.

**No aircraft showing up**

- Open the Status page. The Collector card says why nothing is being saved:
  the receiver can't be reached, it reports no aircraft, its data has stopped
  changing (its decoder has probably stopped: Aerodrome doesn't save the same
  data twice), saving failed (a full disk, a locked database), or database
  maintenance is running.
- Check the service is running: `sudo systemctl status aerodrome`
- Verify the receiver is reachable from the server:
  `curl http://YOUR_RECEIVER_IP:8080/data/aircraft.json`
- Check logs: `sudo journalctl -u aerodrome -n 50`

**Can't access the web UI**

- If the browser shows "This address isn't on Aerodrome's allowed list"
  (or an API call returns `host_not_allowed`), you opened Aerodrome by a
  name it doesn't know. Open it by the machine's IP address instead, then
  add the name under Configuration → Web server → Allowed hostnames (see
  *Remote access*). IP addresses, `localhost`, single-word names and
  `*.local`, `*.lan`, `*.home.arpa` and `*.internal` names always work.
- Open the firewall port: `sudo ufw allow 8000/tcp`
- Confirm the service is listening: `ss -tln | grep 8000`

**The installer says Aerodrome is already installed, but its folder is gone**

The install folder was deleted without running `uninstall.sh` first (or an
install stopped part-way and its folder was removed), so the service and its
permission rule are still registered. Remove them, then re-run the installer
(the bootstrap prints the same commands):

```bash
sudo systemctl disable --now aerodrome
sudo rm -f /etc/systemd/system/aerodrome.service /etc/sudoers.d/aerodrome \
           /usr/local/libexec/aerodrome/aerodrome-helper
sudo systemctl daemon-reload
```

On a demo install, do the same for `aerodrome-synthetic-feeder`.

**Watchlist tail number not resolving**

- US tail numbers (N-numbers) are worked out locally and always resolve.
- Other tail numbers are looked up on hexdb.io, so the server needs internet. An entry that can't be matched shows **not found** or **lookup failed** on its chip on the Watchlist tab, and Aerodrome keeps retrying without a restart.
- Use the ICAO hex directly if hexdb.io doesn't know the aircraft.

**Database getting too large**

- Reduce `all_days` in `config.yaml`.
- Cleanup runs automatically every 10 minutes, and at once when you change a retention setting. A big cut is removed in short steps, so Aerodrome keeps collecting and answering while it happens. It took about two minutes per 10 million rows on a fast disk; a slower disk takes longer.
- Removed rows free space inside the database for new data. The file itself doesn't get smaller.

**Performance feels slow**

- Open `/performance` and run the diagnostic. The auto-generated
  hints at the bottom usually point at the culprit (large database,
  slow disk, single hot table). For more detail, see
  `docs/PERFORMANCE.md` or the in-app Performance documentation tab.
