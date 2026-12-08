"""Arriving at or departing from one airport, right now (3.4.205).

Drives the Live map's airport filter, the airport panel's "Coming in" list and
the display board's ?airport=. Everything comes from what the receiver itself
recorded: the takeoffs and landings in airport_events and the positions the
collector stores in all_sightings (about one a minute). Nothing is looked up.

  departed   a takeoff from the airport was recorded during the aircraft's
             current visit (its positions, with no gap over GAP);
  approach   during the visit it was seen closing on the airport, descending,
             pointed at it within POINT_DEG, within APPROACH_NM and below
             APPROACH_FT;
  expected   this flight (an airline callsign) or this aircraft (any other
             callsign) landed at the airport at about this time of day on
             earlier days: at least HABIT_MIN of its landings in the last
             HABIT_DAYS days fell between HABIT_BEFORE before and HABIT_AFTER
             after this time of day, HABIT_SHARE of them at this airport; and it
             is closing on the airport within HABIT_NM.

Once a rule fires during a visit the aircraft keeps that status for the rest of
the visit, approach outranking expected; a landing recorded after that ends it.
After a takeoff from the airport, arrival rules wait RETURN_SEC (a plane coming
back, like a training flight).

These are the rules measured before this was built: 14 days of one receiver's
history replayed, habits learned from the months before. At its two busy
airports 97 % of the arrivals were caught, a median 18 minutes ahead, and 78 %
and 60 % of the aircraft marked arriving landed there; most of the rest were
last seen low on final (landings below the antenna's view) or landed at the
other busy airport 25 NM away. At small fields with a landing or two a day,
under 4 in 10 were right, so arrivals are offered only where at least
MIN_LANDINGS landings were recorded in the last 30 days. Departures are
offered everywhere.

Standard library + airport_events / tzwindow only.
"""
import math
import re
import threading
import time
from collections import Counter, defaultdict

import airport_events
import tzwindow

GAP = airport_events.GAP          # s without a position ends a visit
MIN_SPACING = airport_events.MIN_SPACING
LOOKBACK = 3 * 3600               # how far back a visit is read
LOOK = 3                          # points back for "closing" and "descending"
CLOSING_NM = 1.0                  # nearer by this much than LOOK points ago
DESC_FT = 300                     # lower by this much than LOOK points ago
APPROACH_NM = 20
APPROACH_FT = 6000
POINT_DEG = 12
HABIT_NM = 120
HABIT_DAYS = 60
HABIT_BEFORE = 30                 # minutes before this time of day
HABIT_AFTER = 120                 # minutes after it
HABIT_MIN = 2
HABIT_SHARE = 0.7
RETURN_SEC = 1800
MIN_LANDINGS = 150                # in the last 30 days, for arrivals to be offered
HABIT_TTL = 900                   # s between rebuilds of the habits
CACHE_TTL = 15                    # s an airport's statuses are reused (positions come once a minute)
AIRLINE = re.compile(r"^[A-Z]{3}\d{1,4}[A-Z]?$")
STATES = ("approach", "expected", "departed")

_lock = threading.Lock()
_habits = {"built": 0.0, "db": None, "by_key": {}}
_cache = {}


def reset():
    """Forget the habits and cached answers (tests; a restored database)."""
    with _lock:
        _habits.update(built=0.0, db=None, by_key={})
        _cache.clear()


def _bearing(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _angdiff(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


def habit_key(icao, callsign):
    """Airline flights keep their habits by callsign (the same flight every day,
    whichever aircraft flies it); anything else by aircraft (a home field)."""
    cs = (callsign or "").strip().upper()
    return ("cs", cs) if AIRLINE.match(cs) else ("ac", (icao or "").upper())


def _minute(ts, tz):
    t = tzwindow.local_dt(ts, tz)
    return t.hour * 60 + t.minute


def _load_habits(conn, now, tz, db_key):
    with _lock:
        if _habits["db"] == db_key and now - _habits["built"] < HABIT_TTL:
            return _habits["by_key"]
    by_key = defaultdict(list)
    for icao, callsign, airport, at in conn.execute(
            "SELECT icao, callsign, airport, at FROM airport_events WHERE kind = 'landing' AND at >= ?",
            (now - HABIT_DAYS * 86400,)):
        by_key[habit_key(icao, callsign)].append((airport, _minute(at, tz)))
    by_key = dict(by_key)
    with _lock:
        _habits.update(built=now, db=db_key, by_key=by_key)
    return by_key


def habit_airport(landings, minute):
    """The airport these landings say this flight usually lands at around this
    minute of the day, or None. landings: [(airport, minute_of_day)]."""
    c = Counter()
    for airport, m in landings or ():
        d = (m - minute) % 1440
        if d <= HABIT_AFTER or d >= 1440 - HABIT_BEFORE:
            c[airport] += 1
    if not c:
        return None
    airport, n = c.most_common(1)[0]
    return airport if n >= HABIT_MIN and n / sum(c.values()) >= HABIT_SHARE else None


def _thin(points):
    out = []
    for p in points:
        if not out or p[0] - out[-1][0] >= MIN_SPACING:
            out.append(p)
    return out


def _visits(conn, now):
    """{icao: (callsign, [(ts, lat, lon, alt), ...])} for the aircraft whose
    current visit is still going: positions cut at the last gap over GAP."""
    by = defaultdict(list)
    calls = defaultdict(Counter)
    for icao, callsign, lat, lon, alt, ts in conn.execute(
            "SELECT icao, callsign, lat, lon, altitude, seen_at FROM all_sightings "
            "WHERE seen_at >= ? ORDER BY seen_at", (now - LOOKBACK,)):
        if lat is None or lon is None:
            continue
        pts = by[icao]
        if pts and ts - pts[-1][0] > GAP:
            pts.clear()
            calls[icao].clear()
        pts.append((ts, lat, lon, alt))
        if (callsign or "").strip():
            calls[icao][callsign.strip()] += 1
    out = {}
    for icao, pts in by.items():
        if pts and now - pts[-1][0] <= GAP:
            cs = calls[icao].most_common(1)
            out[icao] = (cs[0][0] if cs else "", _thin(pts))
    return out


def _events(conn, since):
    ev = defaultdict(list)
    for icao, kind, airport, runway, at in conn.execute(
            "SELECT icao, kind, airport, runway, at FROM airport_events WHERE at >= ? ORDER BY at", (since,)):
        ev[icao].append((kind, airport, runway, at))
    return ev


def _arrival(pts, airport, key_landings, tz, after):
    """(state, since) for an aircraft's visit against one airport, or None."""
    ax, ay = airport["lat"], airport["lon"]
    first = {}
    for i in range(LOOK, len(pts)):
        p, back, prev = pts[i], pts[i - LOOK], pts[i - 1]
        if p[0] < after:
            continue
        d_now = airport_events.nm(p[1], p[2], ax, ay)
        closing = airport_events.nm(back[1], back[2], ax, ay) - d_now >= CLOSING_NM
        if not closing:
            continue
        if "expected" not in first and d_now <= HABIT_NM and key_landings \
                and habit_airport(key_landings, _minute(p[0], tz)) == airport["code"]:
            first["expected"] = p[0]
        if "approach" not in first and d_now <= APPROACH_NM and p[3] is not None and p[3] <= APPROACH_FT \
                and back[3] is not None and back[3] - p[3] >= DESC_FT and (prev[1], prev[2]) != (p[1], p[2]) \
                and _angdiff(_bearing(prev[1], prev[2], p[1], p[2]), _bearing(p[1], p[2], ax, ay)) <= POINT_DEG:
            first["approach"] = p[0]
        if "approach" in first:
            break
    if "approach" in first:
        return "approach", min(first.values())
    if "expected" in first:
        return "expected", first["expected"]
    return None


def landings_30d(conn, code, now):
    return conn.execute("SELECT COUNT(*) FROM airport_events WHERE airport = ? AND kind = 'landing' AND at >= ?",
                        (code, now - 30 * 86400)).fetchone()[0]


def statuses(conn, config, code, now=None, db_key=None):
    """{icao: {"state", "since", ["at", "runway"]}} for the aircraft in view
    arriving at or departing from `code` (an airport near the receiver), and
    whether arrivals are offered there: (statuses, arrivals_ok, landings_30d).
    Cached CACHE_TTL seconds per airport."""
    now = int(now if now is not None else time.time())
    ck = (db_key, code)
    with _lock:
        hit = _cache.get(ck)
        if hit and now - hit[0] < CACHE_TTL and hit[0] <= now:
            return hit[1]
    index = airport_events.index_for(config)
    airport = index.by_code.get(code) if index else None
    if airport is None:
        return {}, False, 0
    tz = tzwindow.resolve_tz(config)
    n_land = landings_30d(conn, code, now)
    arrivals_ok = n_land >= MIN_LANDINGS
    habits = _load_habits(conn, now, tz, db_key) if arrivals_ok else {}
    visits = _visits(conn, now)
    events = _events(conn, now - LOOKBACK - GAP)
    out = {}
    for icao, (callsign, pts) in visits.items():
        start = pts[0][0] if pts else now
        mine = [e for e in events.get(icao, ()) if e[3] >= start - 300]
        dep = next((e for e in reversed(mine) if e[0] == "takeoff" and e[1] == code), None)
        st = None
        if arrivals_ok and len(pts) > LOOK:
            after = dep[3] + RETURN_SEC if dep else 0
            got = _arrival(pts, airport, habits.get(habit_key(icao, callsign)), tz, after)
            if got and not any(e[0] == "landing" and e[3] >= got[1] for e in mine):
                st = {"state": got[0], "since": got[1]}
        if st is None and dep and not any(e[0] == "landing" and e[3] > dep[3] for e in mine):
            st = {"state": "departed", "since": dep[3], "at": dep[3], "runway": dep[2] or ""}
        if st:
            st["last"] = pts[-1] if pts else None
            st["callsign"] = callsign
            out[icao] = st
    result = (out, arrivals_ok, n_land)
    with _lock:
        if len(_cache) > 32:
            _cache.clear()
        _cache[ck] = (now, result)
    return result


def resolve(config, code):
    """The airport near the receiver a typed code means (ICAO, or IATA when no
    ICAO matches), or None."""
    key = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,7}", key):
        return None
    index = airport_events.index_for(config)
    if not index:
        return None
    if key in index.by_code:
        return index.by_code[key]
    hits = [a for a in index.by_code.values() if a["iata"] == key]
    order = {"major": 0, "regional": 1, "small": 2}
    return sorted(hits, key=lambda a: order.get(a["cat"], 3))[0] if hits else None


def describe(airport, arrivals_ok, n_land):
    return {"found": True, "code": airport["code"], "iata": airport["iata"], "name": airport["name"],
            "lat": airport["lat"], "lon": airport["lon"],
            "arrivals": bool(arrivals_ok), "landings_30d": int(n_land), "min_landings": MIN_LANDINGS}


def options(conn, config, now=None):
    """The airports the filter can offer, busiest first: every airport near the
    receiver with a takeoff or landing recorded in the last 30 days."""
    now = int(now if now is not None else time.time())
    index = airport_events.index_for(config)
    if not index:
        return []
    counts = defaultdict(Counter)
    for airport, kind, n in conn.execute(
            "SELECT airport, kind, COUNT(*) FROM airport_events WHERE at >= ? GROUP BY airport, kind",
            (now - 30 * 86400,)):
        counts[airport][kind] += n
    out = []
    for code, c in counts.items():
        a = index.by_code.get(code)
        if a is None:
            continue
        out.append({"code": code, "iata": a["iata"], "name": a["name"], "city": a["city"],
                    "landings": c["landing"], "takeoffs": c["takeoff"],
                    "arrivals": c["landing"] >= MIN_LANDINGS})
    out.sort(key=lambda o: (-(o["landings"] + o["takeoffs"]), o["code"]))
    return out
