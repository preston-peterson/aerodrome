"""A history of emergency squawks (3.4.211): each time a plane in range was on
7700, 7600 or 7500, for the Emergencies tab.

One row per emergency in the `emergencies` table: the plane, the code, its first
and last sighting on it, the altitude at both, and the code it changed to, if it
changed while in range. Rows are never pruned, unlike the sightings they come from.

An emergency goes on while the plane keeps the code. A stretch out of range of up
to OUT_OF_RANGE seconds doesn't end it, and neither does another code for up to
RESUME seconds: a pilot who dials away and back has one emergency, not two. A
sighting without a squawk says nothing either way.

on_poll keeps the table up to date inside the collector's transaction. fill_step
reads the emergencies in the sightings stored before that, once, a short slice per
collector loop. How each one ended is worked out when it's read (`listed`), because
a landing is only known some time after.

Standard library + airport_events + flights only.
"""
import json
import logging
import sqlite3
import time

import airport_events
import flights

logger = logging.getLogger("adsb.emergencies")

CODES = {"7700": "General emergency", "7600": "Radio failure", "7500": "Hijack"}
OUT_OF_RANGE = flights.OUT_OF_RANGE
RESUME = 600          # s on another code before the same emergency code is a new one
BRIEF = 60            # s: shorter is usually a pilot dialing past the code
CARRIED_ON = 600      # s in range after the code changed, to say it carried on
TREND_SEC, TREND_FT = 300, 500      # altitude change that reads as climbing or descending
MAX_LISTED = 500

META_KEY = "emergencies_fill"
FILL_BUDGET_SEC = 1.0
FILL_ROWS = 20000     # sightings looked through at a time

_COLS = ("started_at", "icao", "code", "ended_at", "callsign", "start_altitude", "end_altitude",
         "next_squawk", "next_at")
_IN_CODES = "('7700', '7600', '7500')"


def advance(ev, at, squawk, altitude, callsign):
    """One sighting of a plane whose latest emergency is `ev` (None: none). Returns the
    emergencies it changes, the latest one last ([]: nothing)."""
    gap = None if ev is None else at - ev["ended_at"]
    going = ev is not None and ev["next_squawk"] is None and 0 <= gap <= OUT_OF_RANGE
    if squawk in CODES:
        if ev is not None and ev["code"] == squawk and (going or 0 <= gap <= RESUME):
            ev.update(ended_at=at, next_squawk=None, next_at=None, callsign=callsign or ev["callsign"])
            if altitude is not None:
                ev["end_altitude"] = altitude
                if ev["start_altitude"] is None:
                    ev["start_altitude"] = altitude
            return [ev]
        changed = []
        if going:
            ev.update(next_squawk=squawk, next_at=at)
            changed.append(ev)
        return changed + [{"started_at": at, "icao": None if ev is None else ev["icao"], "code": squawk,
                           "ended_at": at, "callsign": callsign or "", "start_altitude": altitude,
                           "end_altitude": altitude, "next_squawk": None, "next_at": None}]
    if squawk and going:
        ev.update(next_squawk=squawk, next_at=at)
        return [ev]
    return []


def _save(conn, icao, events):
    conn.executemany(f"INSERT OR REPLACE INTO emergencies ({', '.join(_COLS)}) VALUES ({', '.join('?' * len(_COLS))})",
                     [[icao if c == "icao" else ev[c] for c in _COLS] for ev in events])


# ---------------------------------------------------------------------------
# Kept up to date: the collector calls this once per poll, inside its transaction
# ---------------------------------------------------------------------------

_live = {"latest": None, "failed": False}     # latest: {icao: its latest emergency}, the recent ones


def reset():
    """Forget the in-memory state (tests)."""
    _live.update(latest=None, failed=False)


def on_poll(conn, sightings, now):
    """sightings: [(icao, squawk, callsign, altitude)] stored by this poll at `now`. Never raises."""
    try:
        latest = _live["latest"]
        if latest is None:
            latest = {}
            for row in conn.execute(f"SELECT {', '.join(_COLS)} FROM emergencies WHERE ended_at >= ? "
                                    "ORDER BY started_at", (now - OUT_OF_RANGE,)):
                latest[row[1]] = dict(zip(_COLS, row))
        for icao, squawk, callsign, altitude in sightings:
            if squawk in CODES or icao in latest:
                changed = advance(latest.get(icao), now, squawk, altitude, (callsign or "").strip())
                if changed:
                    _save(conn, icao, changed)
                    latest[icao] = dict(changed[-1], icao=icao)
        _live["latest"] = {i: ev for i, ev in latest.items() if ev["ended_at"] >= now - OUT_OF_RANGE}
        _live["failed"] = False
    except Exception as e:      # never let this stop a poll from being stored
        if not _live["failed"]:
            logger.warning(f"Recording emergency squawks skipped a poll: {e}", exc_info=True)
        _live.update(latest=None, failed=True)


# ---------------------------------------------------------------------------
# The ones already in the stored sightings (the collector loop calls this)
# ---------------------------------------------------------------------------

def _state(conn):
    try:
        row = conn.execute("SELECT value FROM _aerodrome_meta WHERE key = ?", (META_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except (sqlite3.OperationalError, ValueError):      # no meta table yet, or unreadable
        return None


def _save_state(conn, state):
    conn.execute("CREATE TABLE IF NOT EXISTS _aerodrome_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
                 (META_KEY, json.dumps(state, separators=(",", ":"))))


def stored_emergencies(conn, icao):
    """One plane's emergencies in the sightings still kept, oldest first."""
    out = []
    for at, squawk, altitude, callsign in conn.execute(
            "SELECT seen_at, squawk, altitude, callsign FROM all_sightings WHERE icao = ? ORDER BY seen_at", (icao,)):
        if out or squawk in CODES:
            changed = advance(out[-1] if out else None, at, squawk or "", altitude, (callsign or "").strip())
            if changed and (not out or changed[-1] is not out[-1]):
                out.append(changed[-1])
    return out


def fill_step(db_path, budget=FILL_BUDGET_SEC, open_conn=None):
    """Read the emergencies in the stored sightings, for up to `budget` seconds: first which
    planes had one, a slice of rows at a time, then those planes' sightings. Returns True
    when there is nothing (left) to do. It runs on the collector's thread between polls,
    so no sighting arrives meanwhile. Never raises."""
    conn = None
    try:
        conn = open_conn(db_path) if open_conn else sqlite3.connect(db_path, timeout=30)
        state = _state(conn)
        if state is None:
            first, last = conn.execute("SELECT MIN(id), MAX(id) FROM all_sightings").fetchone()
            since = conn.execute("SELECT MIN(seen_at) FROM all_sightings").fetchone()[0]
            state = {"from": first or 0, "next": first or 0, "last": last or 0, "planes": [], "done": False,
                     "since": since or int(time.time())}
        if state["done"]:
            return True
        deadline = time.monotonic() + budget
        while state["next"] <= state["last"] and state["last"]:
            end = state["next"] + FILL_ROWS
            found = conn.execute("SELECT DISTINCT icao FROM all_sightings WHERE id >= ? AND id < ? "
                                 f"AND squawk IN {_IN_CODES}", (state["next"], end)).fetchall()
            state.update(next=end, planes=sorted({*state["planes"], *(r[0] for r in found)}))
            if time.monotonic() >= deadline:
                _save_state(conn, state)
                conn.commit()
                return False
        while state["planes"]:
            icao = state["planes"].pop()
            events = stored_emergencies(conn, icao)
            if events:      # the ones on_poll saw since the update are among them
                conn.execute("DELETE FROM emergencies WHERE icao = ? AND ended_at >= ?", (icao, events[0]["started_at"]))
                _save(conn, icao, events)
            _save_state(conn, state)
            conn.commit()
            if time.monotonic() >= deadline and state["planes"]:
                return False
        state["done"] = True
        _save_state(conn, state)
        conn.commit()
        _live["latest"] = None
        logger.info("Emergency squawks read from the stored sightings: "
                    f"{conn.execute('SELECT COUNT(*) FROM emergencies').fetchone()[0]} found")
        return True
    except Exception as e:
        logger.warning(f"Reading the stored emergency squawks paused: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def fill_status(conn):
    """{"done", "pct", "since": the oldest sighting looked at (None: not started)} for the tab."""
    state = _state(conn)
    if state is None:
        return {"done": False, "pct": 0, "since": None}
    span = max(1, state["last"] - state["from"] + 1)
    pct = 100 if state["done"] else min(99, 100 * (state["next"] - state["from"]) // span)
    return {"done": state["done"], "pct": pct, "since": state["since"]}


# ---------------------------------------------------------------------------
# Reading the list
# ---------------------------------------------------------------------------

def _fresh(config):
    """s since the last sighting on the code that still count as being on it now."""
    return max(120, 3 * int(config.get("receiver", {}).get("poll_interval") or 60))


def summary(conn, config, now):
    """For the tab's count and alert, without the list: {"count": the rows the tab shows (the brief
    ones are left out), "latest_at": when the newest of them started, "last_at": the latest sighting
    of any of them on its code}. The times are None when there are none."""
    count, latest_at, last_at = conn.execute(
        "SELECT COUNT(*), MAX(started_at), MAX(ended_at) FROM (SELECT started_at, ended_at, next_squawk "
        "FROM emergencies ORDER BY started_at DESC, icao LIMIT ?) "
        "WHERE ended_at - started_at >= ? OR (next_squawk IS NULL AND ended_at >= ?)",
        (MAX_LISTED, BRIEF, now - _fresh(config))).fetchone()
    return {"count": count, "latest_at": latest_at, "last_at": last_at}


def listed(conn, config, now, limit=MAX_LISTED):
    """{"emergencies": newest first, "total", "fill"}. Each has the table's columns and
    `meaning`, `duration` (s), `active` (on the code in the last few polls), `brief`, `trend`
    (while active), `landed` ({airport, name, runway, at} or None), `in_range`, `carried_on`
    (still in range CARRIED_ON after the code changed, then left), `replay` (its sightings are
    still kept, with positions), and the plane's type and registration."""
    fresh = _fresh(config)
    rows = [dict(zip(_COLS, r)) for r in conn.execute(
        f"SELECT {', '.join(_COLS)} FROM emergencies ORDER BY started_at DESC, icao LIMIT ?", (limit,))]
    total = conn.execute("SELECT COUNT(*) FROM emergencies").fetchone()[0]
    names = airport_events._names(config) if rows else {}
    for ev in rows:
        icao, start, end = ev["icao"], ev["started_at"], ev["ended_at"]
        flight = conn.execute("SELECT MAX(started_at), ended_at FROM aircraft_flights WHERE icao = ? AND started_at <= ?",
                              (icao, end)).fetchone()      # the one it ended in
        last = max(end, ev["next_at"] or 0, flight[1] or 0)
        plane = conn.execute("SELECT aircraft_type, aircraft_type_desc, registration FROM seen_aircraft WHERE icao = ?",
                             (icao,)).fetchone() or ("", "", "")
        landing = conn.execute(
            "SELECT airport, runway, at FROM airport_events WHERE icao = ? AND kind = 'landing' AND at BETWEEN ? AND ? "
            "ORDER BY at LIMIT 1", (icao, start, last + flights.EVENT_SLACK)).fetchone()
        ev.update(
            meaning=CODES[ev["code"]], duration=end - start,
            active=ev["next_squawk"] is None and now - end <= fresh, in_range=now - last <= fresh,
            aircraft_type=plane[0] or "", type_desc=plane[1] or "", registration=plane[2] or "",
            landed=landing and {"airport": landing[0], "name": names.get(landing[0], ""), "runway": landing[1] or "",
                                "at": landing[2]},
            replay=conn.execute("SELECT 1 FROM all_sightings WHERE icao = ? AND seen_at BETWEEN ? AND ? "
                                "AND lat IS NOT NULL LIMIT 1", (icao, start, end)).fetchone() is not None)
        ev["brief"] = ev["duration"] < BRIEF and not ev["active"]
        ev["carried_on"] = bool(ev["next_at"]) and not ev["in_range"] and last - ev["next_at"] >= CARRIED_ON
        ev["trend"] = _trend(conn, icao, end) if ev["active"] else None
    return {"emergencies": rows, "total": total, "fill": fill_status(conn)}


def _trend(conn, icao, at):
    """"climbing", "descending" or "level" over the last few minutes; None when it can't be told."""
    alts = [r[0] for r in conn.execute(
        "SELECT altitude FROM all_sightings WHERE icao = ? AND seen_at BETWEEN ? AND ? AND altitude IS NOT NULL "
        "ORDER BY seen_at", (icao, at - TREND_SEC, at))]
    if len(alts) < 2:
        return None
    change = alts[-1] - alts[0]
    return "climbing" if change >= TREND_FT else "descending" if change <= -TREND_FT else "level"
