"""One aircraft's stored sightings, split into flights (3.4.198), and how many
flights each aircraft has made (3.4.210).

The aircraft page lists them so one flight can be drawn on its own and played
back. A flight is the sightings between two gaps that end one:

  - out of range for more than OUT_OF_RANGE seconds, wherever it was; or
  - out of range for more than LOW_GAP seconds when it was below LOW_FT (or
    reporting itself on the ground) just before or just after: it landed.

Measured on a real receiver's 30 days (67 aircraft, 61,200 positions): an
airliner at the edge of coverage can vanish for 14-24 minutes at cruise and
come back 100-170 nm further on, still the same flight; a light aircraft last
seen low and back 15-30 minutes later has landed and left again. A flat
10-minute rule cut 19 flights in two; a flat 30-minute rule merged 26 pairs;
this rule cut 1 and merged none. Splitting at detected landings instead merged
23 pairs, because many stops are at fields the takeoff/landing detection
doesn't cover, so those events label a flight rather than split it.

Every sighting counts, with a position or not (3.4.210). On a real receiver's
30 days 7.6% of sightings carried none, and leaving them out missed 160 of
2,649 flights: stretches when an aircraft was heard but never said where it was.

The counts shown beside the sightings counts come from the aircraft_flights
table: one small row per flight, never pruned, like seen_aircraft.sighting_count.
on_poll keeps it up to date inside the collector's transaction. fill_step counts
what was stored before that, one aircraft at a time and a short slice per
collector loop: exactly from the sightings still kept, and before those from
sightings_hourly, which is never pruned. A gap inside one clock hour can't be
seen there; on the same data 158 of 160 aircraft still came out the same, and
the total was 2,647 of 2,649. No count is given until it has finished (`counts`
returns None), because a part count would look like the real one.

Standard library + airport_events only.
"""
import json
import logging
import sqlite3
import time
from collections import Counter

import airport_events

logger = logging.getLogger("adsb.flights")

OUT_OF_RANGE = 1800   # s out of range always ends a flight
LOW_GAP = 600         # s out of range ends one when it was low on either side
LOW_FT = 2500         # below this (or no altitude: on the ground) is low
LOOKBACK = 6 * 3600   # s read before a window, so its first flight starts where it began
MAX_FLIGHTS = 500     # newest first; older ones are dropped and `truncated` says so
EVENT_SLACK = 120     # s either side of a flight that its takeoff/landing may fall in

META_KEY = "flights_fill"
FILL_BUDGET_SEC = 1.5     # counting the stored flights, per collector loop
FILL_SLICE_SEC = 0.25     # reading between two short writes
FILL_BATCH = 500          # aircraft looked up at a time


def _low(altitude, placed=True):
    """Below LOW_FT. No altitude means on the ground when it said where it was; an
    aircraft that sent neither could be at any height."""
    return bool(placed) if altitude is None else altitude < LOW_FT


def ends_between(prev, nxt):
    """Whether a flight ends between two consecutive fixes (as `split` takes them)."""
    gap = nxt[0] - prev[0]
    return gap > OUT_OF_RANGE or (gap > LOW_GAP and (_low(prev[1], *prev[3:4]) or _low(nxt[1], *nxt[3:4])))


def split(fixes):
    """Time-ordered (seen_at, altitude[, callsign[, has a position]]) fixes ->
    [(first, last)] index ranges, one per flight, oldest first."""
    out = []
    first = 0
    for i in range(1, len(fixes)):
        if ends_between(fixes[i - 1], fixes[i]):
            out.append((first, i - 1))
            first = i
    if fixes:
        out.append((first, len(fixes) - 1))
    return out


def aircraft_flights(conn, config, icao, since=None):
    """The aircraft's flights that end at or after `since` (None: all kept),
    newest first: {"flights": [...], "truncated": bool}. Each flight:
    start, end, sightings, fixes (those with a position; 0: nothing to draw),
    callsign (its most used), max_alt, longest_gap (s), and its
    takeoffs/landings (touch-and-goes folded as on the aircraft page)."""
    lo = 0 if since is None else max(0, int(since) - LOOKBACK)
    rows = conn.execute(
        "SELECT seen_at, altitude, callsign, lat IS NOT NULL AND lon IS NOT NULL "
        "FROM all_sightings WHERE icao = ? AND seen_at >= ? "
        "ORDER BY seen_at", (icao, lo)).fetchall()
    rows = [(t, a if isinstance(a, (int, float)) else None, c, p) for t, a, c, p in rows]
    flights = []
    for first, last in split(rows):
        part = rows[first:last + 1]
        if since is not None and part[-1][0] < since:
            continue
        signs = Counter((r[2] or "").strip() for r in part if (r[2] or "").strip())
        alts = [r[1] for r in part if r[1] is not None]
        flights.append({
            "start": part[0][0], "end": part[-1][0],
            "sightings": len(part), "fixes": sum(1 for r in part if r[3]),
            "callsign": signs.most_common(1)[0][0] if signs else "",
            "max_alt": max(alts) if alts else None,
            "longest_gap": max((b[0] - a[0] for a, b in zip(part, part[1:])), default=0),
            "events": [],
        })
    flights.reverse()
    truncated = len(flights) > MAX_FLIGHTS
    flights = flights[:MAX_FLIGHTS]
    if flights:
        _attach_events(conn, config, icao, flights)
    return {"flights": flights, "truncated": truncated}


def _attach_events(conn, config, icao, flights):
    """Give each flight (newest first) the takeoffs and landings inside it."""
    oldest = flights[-1]["start"] - EVENT_SLACK
    try:
        rows = conn.execute("SELECT kind, airport, runway, at, callsign FROM airport_events "
                            "WHERE icao = ? AND at >= ? ORDER BY at DESC", (icao, oldest)).fetchall()
    except sqlite3.OperationalError as e:  # no airport_events table yet
        if "no such table" in str(e):
            return
        raise
    names = airport_events._names(config) if rows else {}
    for item in airport_events._group(rows):
        for f in flights:
            if f["start"] - EVENT_SLACK <= item["at"] <= f["end"] + EVENT_SLACK:
                item.pop("callsign", None)
                item["name"] = names.get(item["airport"], "")
                f["events"].insert(0, item)    # oldest first within a flight
                break


# ---------------------------------------------------------------------------
# The count, kept up to date: the collector calls this once per poll, inside
# its transaction
# ---------------------------------------------------------------------------

_live = {"checked": False, "failed": False}


def reset():
    """Forget the in-memory state (tests)."""
    _live.update(checked=False, failed=False)


def on_poll(conn, points, now):
    """points: [(icao, callsign, lat, lon, altitude)] stored by this poll at `now`.
    Carries on each aircraft's flight, or starts its next one. Never raises."""
    try:
        if not _live["checked"]:
            _recount_if_missed(conn, now)
            _live["checked"] = True
        for icao, _callsign, lat, lon, alt in points:
            low = _low(alt, lat is not None and lon is not None)
            row = conn.execute(
                "SELECT started_at, ended_at, end_low FROM aircraft_flights "
                "WHERE icao = ? AND started_at <= ? ORDER BY started_at DESC LIMIT 1", (icao, now)).fetchone()
            gap = None if row is None else now - row[1]
            if gap is None or gap > OUT_OF_RANGE or (gap > LOW_GAP and (row[2] or low)):
                conn.execute("INSERT OR IGNORE INTO aircraft_flights (icao, started_at, ended_at, end_low) "
                             "VALUES (?, ?, ?, ?)", (icao, now, now, int(low)))
            elif gap >= 0:      # below 0: the clock went back, into a flight already counted
                conn.execute("UPDATE aircraft_flights SET ended_at = ?, end_low = ? "
                             "WHERE icao = ? AND started_at = ?", (now, int(low), icao, row[0]))
        _live["failed"] = False
    except Exception as e:      # never let this stop a poll from being stored
        if not _live["failed"]:
            logger.warning(f"Counting flights skipped a poll: {e}", exc_info=True)
        _live["failed"] = True


def _recount_if_missed(conn, now):
    """On the first poll after a start: if the last stored sighting isn't in any
    flight, something stored sightings without counting flights (an older version,
    after a downgrade), so the history is counted again."""
    state = _state(conn)
    if not state or not state.get("done"):
        return
    last = conn.execute("SELECT icao, seen_at FROM all_sightings WHERE seen_at < ? "
                        "ORDER BY seen_at DESC LIMIT 1", (now,)).fetchone()
    if last and not conn.execute("SELECT 1 FROM aircraft_flights WHERE icao = ? AND started_at <= ? "
                                 "AND ended_at >= ?", (last[0], last[1], last[1])).fetchone():
        logger.info("Some sightings were stored without counting their flights; counting the history again")
        _save_state(conn, _new_state(conn))


# ---------------------------------------------------------------------------
# Counting what was already stored (the collector loop calls this)
# ---------------------------------------------------------------------------

def _state(conn):
    try:
        row = conn.execute("SELECT value FROM _aerodrome_meta WHERE key = ?", (META_KEY,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except (sqlite3.OperationalError, ValueError):      # no meta table yet, or unreadable
        return None


def _save_state(conn, state):
    conn.execute("CREATE TABLE IF NOT EXISTS _aerodrome_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT OR REPLACE INTO _aerodrome_meta (key, value) VALUES (?, ?)",
                 (META_KEY, json.dumps(state, separators=(",", ":"))))


def _new_state(conn):
    total = conn.execute("SELECT COUNT(*) FROM seen_aircraft").fetchone()[0]
    return {"cursor": "", "counted": 0, "total": total, "done": False, "started_at": int(time.time())}


def stored_flights(conn, icao, exact=True):
    """One aircraft's flights from everything stored: [(start, end, low at the end)],
    oldest first. `exact` reads each sighting still kept, which needs
    idx_all_icao_seen (without it every aircraft would cost a full scan); otherwise
    the hourly table gives them all."""
    spans = []      # [start, end, function: was it low at the end]

    def add(first, last, low_first, low_last):
        # The heights are functions: only a gap of 10 to 30 minutes needs them,
        # and each reads the table.
        if spans:
            gap = first - spans[-1][1]
            if gap <= LOW_GAP or (gap <= OUT_OF_RANGE and not spans[-1][2]() and not low_first()):
                spans[-1][1] = max(last, spans[-1][1])
                spans[-1][2] = low_last
                return
        spans.append([first, last, low_last])

    def low_at(ts):
        def read():
            row = conn.execute(
                "SELECT altitude, lat IS NOT NULL AND lon IS NOT NULL FROM all_sightings "
                "INDEXED BY idx_all_icao_seen WHERE icao = ? AND seen_at = ? LIMIT 1", (icao, ts)).fetchone()
            return row is not None and _low(*row)
        return read

    kept_from = None
    if exact:
        kept_from = conn.execute("SELECT MIN(seen_at) FROM all_sightings INDEXED BY idx_all_icao_seen "
                                 "WHERE icao = ?", (icao,)).fetchone()[0]
    before = kept_from if kept_from is not None else 1 << 62
    for first, last, alt in conn.execute(
            "SELECT first_seen_at, last_seen_at, last_altitude FROM sightings_hourly "
            "WHERE icao = ? AND first_seen_at < ? ORDER BY hour_bucket", (icao, before)):
        low = alt is not None and alt < LOW_FT
        add(first, min(last, before), lambda: False, lambda low=low: low)
    if kept_from is not None:
        first = last = kept_from
        for (ts,) in conn.execute("SELECT seen_at FROM all_sightings INDEXED BY idx_all_icao_seen "
                                  "WHERE icao = ? ORDER BY seen_at", (icao,)):
            if ts - last > LOW_GAP:
                add(first, last, low_at(first), low_at(last))
                first = ts
            last = ts
        add(first, last, low_at(first), low_at(last))
    # Only the newest flight can still go on, so only its height at the end matters.
    newest = len(spans) - 1
    return [(start, end, int(low()) if i == newest else 0) for i, (start, end, low) in enumerate(spans)]


def fill_step(db_path, budget=FILL_BUDGET_SEC, open_conn=None):
    """Count the flights already stored, for up to `budget` seconds. Returns True
    when there is nothing (left) to do. It runs on the collector's thread between
    polls, so no sighting arrives while an aircraft is being counted; each aircraft
    it has done is saved with the place it got to. Never raises."""
    conn = None
    try:
        conn = open_conn(db_path) if open_conn else sqlite3.connect(db_path, timeout=30)
        state = _state(conn) or _new_state(conn)
        if state.get("done"):
            return True
        exact = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' "
                             "AND name = 'idx_all_icao_seen'").fetchone() is not None
        deadline = time.monotonic() + budget
        while True:
            icaos = [r[0] for r in conn.execute(
                "SELECT icao FROM seen_aircraft WHERE icao > ? ORDER BY icao LIMIT ?", (state["cursor"], FILL_BATCH))]
            found = []
            pause = time.monotonic() + FILL_SLICE_SEC
            for icao in icaos:
                found.append((icao, stored_flights(conn, icao, exact)))
                if time.monotonic() >= pause:
                    break
            conn.executemany("DELETE FROM aircraft_flights WHERE icao = ?", [(icao,) for icao, _ in found])
            conn.executemany("INSERT INTO aircraft_flights (icao, started_at, ended_at, end_low) VALUES (?, ?, ?, ?)",
                             [(icao, *span) for icao, spans in found for span in spans])
            if found:
                state["cursor"] = found[-1][0]
                state["counted"] += len(found)
            if len(found) == len(icaos) < FILL_BATCH:
                state.update(done=True, finished_at=int(time.time()))
            _save_state(conn, state)
            conn.commit()
            if state["done"]:
                logger.info(f"Flights counted from the stored sightings of {state['counted']} aircraft")
                return True
            if time.monotonic() >= deadline:
                return False
    except Exception as e:
        logger.warning(f"Counting the stored flights paused: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def fill_status(conn):
    """{"state": "waiting" | "running" | "done", "pct": 0-100} for the pages."""
    state = _state(conn)
    if state is None:
        return {"state": "waiting", "pct": 0}
    if state.get("done"):
        return {"state": "done", "pct": 100}
    return {"state": "running", "pct": min(99, int(100 * state.get("counted", 0) / max(1, state.get("total", 0))))}


# ---------------------------------------------------------------------------
# Reading the counts
# ---------------------------------------------------------------------------

def counts(conn, icaos, t0=None, t1=None):
    """{icao: flights}: all of them, or those in range at some time in [t0, t1).
    None until the stored history has been counted."""
    if fill_status(conn)["state"] != "done":
        return None
    when, bounds = "", []
    if t0 is not None:
        when, bounds = " AND started_at < ? AND ended_at >= ?", [int(t1), int(t0)]
    return _per_aircraft(conn, icaos, "SELECT icao, COUNT(*) FROM aircraft_flights "
                         f"WHERE icao IN (%s){when} GROUP BY icao", bounds)


def counts_listed(conn, table, icaos, since):
    """{icao: flights} for the Military and Watchlist tabs, whose sightings counts
    cover their own table from `since` on. So only flights with a sighting in that
    table count: an aircraft added to the watchlist last week has last week's.
    None until the stored history has been counted."""
    if table not in ("military_sightings", "watchlist_sightings"):
        raise ValueError(f"not a list's table: {table}")
    if fill_status(conn)["state"] != "done":
        return None
    return _per_aircraft(conn, icaos, "SELECT f.icao, COUNT(*) FROM aircraft_flights f "
                         "WHERE f.icao IN (%s) AND f.ended_at >= ? "
                         f"AND EXISTS (SELECT 1 FROM {table} s WHERE s.icao = f.icao "
                         "AND s.seen_at BETWEEN MAX(f.started_at, ?) AND f.ended_at) "
                         "GROUP BY f.icao", [int(since), int(since)])


def _per_aircraft(conn, icaos, sql, params):
    icaos, out = list(icaos), {}
    try:
        for i in range(0, len(icaos), 500):     # stay under SQLite's variable cap
            part = icaos[i:i + 500]
            out.update((r[0], r[1]) for r in conn.execute(sql % ",".join("?" * len(part)), part + params))
    except sqlite3.OperationalError as e:       # no aircraft_flights table yet
        if "no such table" not in str(e):
            raise
        return None
    return out
