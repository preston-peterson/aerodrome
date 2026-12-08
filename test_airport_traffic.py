"""The airport filter (v3.4.205): airport_traffic.py's arriving / departed
rules on invented tracks and invented takeoffs and landings, the habits by time
of day, where arrivals are offered, typed codes (ICAO or IATA), the airports the
box suggests, and the API: /api/live?airport=, /api/live/airports and the
airport panel's "Coming in" list. Airports, hexes and callsigns are invented.
"""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")   # get_app() below must never reach GitHub

import airport_events as AE          # noqa: E402
import airport_traffic as AT         # noqa: E402
import collector                     # noqa: E402
import server                        # noqa: E402
from schema_migrations import apply_schema_migrations  # noqa: E402

REPO = Path(__file__).resolve().parent
LAT, LON = 40.0, -90.0
# ZZA1: a busy airport with a north-south runway 18/36 at (40, -90).
# ZZB1: a small field 30 NM east, with a few landings only.
AIRPORTS = [
    {"code": "ZZA1", "cat": "major", "lat": LAT, "lon": LON, "elev": 600, "name": "Example Major",
     "iata": "ZZA", "city": "Exampleville", "runways": [[40.0123, -90.0, 39.9877, -90.0, "18", "36"]]},
    {"code": "ZZB1", "cat": "small", "lat": LAT, "lon": -89.35, "elev": 600, "name": "Example Field",
     "iata": "ZZB", "city": "Sampletown", "runways": [[40.01, -89.35, 39.99, -89.35, "18", "36"]]},
]
NOW = 1794000000            # 21:20 UTC
DAY = 86400


def north(nm, lat=LAT):
    return lat + nm / 60.0


def east(nm, lon=LON, lat=LAT):
    import math
    return lon + nm / (60.0 * math.cos(math.radians(lat)))


def approach(t_last, lon=LON):
    """Six fixes a minute apart, coming up from the south toward runway 36 and descending."""
    legs = [(18, 5800), (15.5, 5000), (13, 4300), (10.5, 3600), (8, 2900), (5.5, 2200)]
    return [(t_last - (5 - i) * 60, north(-d), lon, a) for i, (d, a) in enumerate(legs)]


class _Db(unittest.TestCase):

    def setUp(self):
        AE.reset()
        AT.reset()
        self.addCleanup(AE.reset)
        self.addCleanup(AT.reset)
        p = mock.patch.object(AE.airports_data, "near", return_value=AIRPORTS)
        p.start()
        self.addCleanup(p.stop)
        self.dir = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = str(self.dir / "history.db")
        collector.init_db(self.db)
        conn = sqlite3.connect(self.db)
        apply_schema_migrations(conn, "test")
        conn.close()
        self.cfg = yaml.safe_load((REPO / "config.yaml.example").read_text())
        self.cfg["data"]["db_file"] = self.db
        self.cfg["watchlist"] = []
        self.cfg["receiver"].update(latitude=LAT, longitude=LON, distance_unit="nmi")
        self.cfg["stats"]["timezone"] = "UTC"
        self.busy_airport()

    def busy_airport(self):
        """150 landings at ZZA1 over the last 30 days (enough for arrivals), 3 at ZZB1."""
        ev = [{"icao": f"B{i:05X}", "kind": "landing", "airport": "ZZA1", "runway": "36",
               "at": NOW - DAY * 29 + i * 16000, "callsign": ""} for i in range(150)]
        ev += [{"icao": f"C{i:05X}", "kind": "landing", "airport": "ZZB1", "runway": "36",
                "at": NOW - DAY * (i + 2), "callsign": ""} for i in range(3)]
        self.record(ev)

    def record(self, events):
        conn = sqlite3.connect(self.db)
        AE.record(conn, events)
        conn.commit()
        conn.close()

    def store(self, icao, callsign, points):
        conn = sqlite3.connect(self.db)
        conn.executemany("INSERT INTO all_sightings (icao, callsign, lat, lon, altitude, seen_at) "
                         "VALUES (?, ?, ?, ?, ?, ?)", [(icao, callsign, la, lo, a, t) for t, la, lo, a in points])
        conn.commit()
        conn.close()

    def habit(self, callsign, airport, minute_offset=20, days=3):
        """`callsign` landed at `airport` on each of the last `days` days, minute_offset after now's time of day."""
        self.record([{"icao": "D00001", "kind": "landing", "airport": airport, "runway": "36",
                      "at": NOW - DAY * d + minute_offset * 60, "callsign": callsign} for d in range(1, days + 1)])

    def statuses(self, code="ZZA1", now=NOW):
        conn = sqlite3.connect(self.db)
        try:
            return AT.statuses(conn, self.cfg, code, now=now, db_key=self.db)
        finally:
            conn.close()

    def scene(self):
        """The invented traffic around ZZA1 right now."""
        self.store("A00001", "EXA101", approach(NOW - 30))                                   # on approach
        self.habit("EXA202", "ZZA1")
        self.store("A00002", "EXA202", [(NOW - (4 - i) * 60, north(70 - 4 * i), LON, 20000) for i in range(5)])
        self.record([{"icao": "A00003", "kind": "takeoff", "airport": "ZZA1", "runway": "36", "at": NOW - 400,
                      "callsign": "EXA303"}])
        self.store("A00003", "EXA303", [(NOW - 400 + i * 60, north(1 + 2.5 * i), LON, 800 + 1500 * i) for i in range(6)])
        self.store("A00004", "EXA404",                                                      # high, passing by
                   [(NOW - (5 - i) * 60, north(5), east(20 - 8 * i), 35000) for i in range(6)])
        self.store("A00005", "EXA505", approach(NOW - 30 - 400))                             # came in and landed
        self.store("A00005", "EXA505", [(NOW - 60, north(-0.5), LON, 700)])
        self.record([{"icao": "A00005", "kind": "landing", "airport": "ZZA1", "runway": "36", "at": NOW - 50,
                      "callsign": "EXA505"}])
        self.habit("EXA606", "ZZB1")                                                         # usually lands elsewhere
        self.store("A00006", "EXA606", [(NOW - (4 - i) * 60, north(70 - 4 * i), LON, 20000) for i in range(5)])
        self.store("A00007", "EXA707", approach(NOW - 900))                                  # gone 15 min ago
        self.record([{"icao": "A00008", "kind": "takeoff", "airport": "ZZA1", "runway": "18", "at": NOW - 600,
                      "callsign": "DEMO8"}])                                                 # a circuit: back too soon
        self.store("A00008", "DEMO8", approach(NOW - 30))


class TestHabits(unittest.TestCase):

    def test_airline_flights_by_callsign_anything_else_by_aircraft(self):
        self.assertEqual(AT.habit_key("a1b2c3", "EXA101 "), ("cs", "EXA101"))
        self.assertEqual(AT.habit_key("a1b2c3", "N123AB"), ("ac", "A1B2C3"))
        self.assertEqual(AT.habit_key("a1b2c3", ""), ("ac", "A1B2C3"))

    def test_the_time_of_day_window(self):
        at = lambda *mins: [("ZZA1", m) for m in mins]
        self.assertEqual(AT.habit_airport(at(600, 610), 600), "ZZA1")
        self.assertEqual(AT.habit_airport(at(600 + 120, 600 - 30), 600), "ZZA1")    # the window's edges
        self.assertIsNone(AT.habit_airport(at(600 + 121, 600 - 31), 600))
        self.assertIsNone(AT.habit_airport(at(610), 600))                            # once isn't a habit
        self.assertEqual(AT.habit_airport(at(10, 1430), 1420), "ZZA1")               # across midnight
        self.assertIsNone(AT.habit_airport(at(600, 605) + [("ZZB1", 610)], 600))     # 2 of 3 is under 70 %
        self.assertEqual(AT.habit_airport(at(600, 601, 602) + [("ZZB1", 610)], 600), "ZZA1")
        self.assertIsNone(AT.habit_airport([], 600))


class TestStatuses(_Db):

    def test_the_scene_around_the_busy_airport(self):
        self.scene()
        sts, ok, n = self.statuses()
        self.assertTrue(ok)
        self.assertEqual(n, 150 + 3 + 1)            # the seeded ones, EXA202's three and A00005's
        self.assertEqual({k: v["state"] for k, v in sts.items()},
                         {"A00001": "approach", "A00002": "expected", "A00003": "departed", "A00008": "departed"})
        self.assertEqual((sts["A00003"]["at"], sts["A00003"]["runway"]), (NOW - 400, "36"))
        self.assertEqual(sts["A00001"]["callsign"], "EXA101")
        self.assertEqual(sts["A00001"]["last"][0], NOW - 30)

    def test_a_small_field_offers_departures_only(self):
        self.store("A00011", "DEMO11", approach(NOW - 30, lon=-89.35))
        self.record([{"icao": "A00012", "kind": "takeoff", "airport": "ZZB1", "runway": "36", "at": NOW - 300,
                      "callsign": "DEMO12"}])
        self.store("A00012", "DEMO12", [(NOW - 300 + i * 60, north(1 + 2 * i), -89.35, 800 + 1000 * i) for i in range(5)])
        sts, ok, n = self.statuses("ZZB1")
        self.assertFalse(ok)
        self.assertEqual(n, 3)
        self.assertEqual({k: v["state"] for k, v in sts.items()}, {"A00012": "departed"})

    def test_approach_needs_a_descent_and_pointing_at_the_field(self):
        level = [(t, la, lo, 4000) for t, la, lo, _a in approach(NOW - 30)]
        self.store("A00021", "EXA121", level)                                  # level: not descending
        off = [(t, la, east(4), a) for t, la, _lo, a in approach(NOW - 30)]
        self.store("A00022", "EXA122", off)                                    # parallel, 4 NM to the side
        self.assertEqual(self.statuses()[0], {})

    def test_too_few_fixes_says_nothing_yet(self):
        self.store("A00031", "EXA131", approach(NOW - 30)[-3:])
        self.assertEqual(self.statuses()[0], {})

    def test_a_landing_elsewhere_ends_a_departure(self):
        self.record([{"icao": "A00041", "kind": "takeoff", "airport": "ZZA1", "runway": "36", "at": NOW - 500},
                     {"icao": "A00041", "kind": "landing", "airport": "ZZB1", "runway": "36", "at": NOW - 100}])
        self.store("A00041", "DEMO41", [(NOW - 500 + i * 60, north(1), east(3 * i), 1500) for i in range(8)])
        self.assertEqual(self.statuses()[0], {})

    def test_answers_are_reused_for_a_few_seconds(self):
        self.scene()
        first = self.statuses()
        self.store("A00051", "EXA151", approach(NOW - 20))
        self.assertIs(self.statuses(now=NOW + AT.CACHE_TTL - 1), first)
        later = self.statuses(now=NOW + AT.CACHE_TTL)
        self.assertIsNot(later, first)


class TestCodesAndOptions(_Db):

    def test_resolve_icao_or_iata(self):
        self.assertEqual(AT.resolve(self.cfg, "zza1")["code"], "ZZA1")
        self.assertEqual(AT.resolve(self.cfg, " ZZA ")["code"], "ZZA1")
        for junk in ("", "Z", "ZZA1;DROP", "QQQQ", None):
            with self.subTest(junk=junk):
                self.assertIsNone(AT.resolve(self.cfg, junk))
        self.assertIsNone(AT.resolve(dict(self.cfg, receiver={}), "ZZA1"))      # no receiver position

    def test_options_busiest_first_with_where_arrivals_are_offered(self):
        conn = sqlite3.connect(self.db)
        try:
            opts = AT.options(conn, self.cfg, now=NOW)
        finally:
            conn.close()
        self.assertEqual([(o["code"], o["landings"], o["arrivals"]) for o in opts], [("ZZA1", 150, True), ("ZZB1", 3, False)])
        self.assertEqual(opts[0]["iata"], "ZZA")


class TestApi(_Db):

    def setUp(self):
        super().setUp()
        cfg_path = self.dir / "config.yaml"
        cfg_path.write_text(yaml.safe_dump(self.cfg, sort_keys=False))
        self.app = server.get_app(self.cfg, str(cfg_path))

    def endpoint(self, path):
        return next(r.endpoint for r in self.app.routes if getattr(r, "path", "") == path)

    def live(self, **kw):
        base = {"flight": "", "alt_baro": 3000, "gs": 150, "track": 0}
        feed = {"now": NOW, "aircraft": [dict(base, hex="a00001", flight="EXA101", lat=north(-5.5), lon=LON),
                                         dict(base, hex="a00003", flight="EXA303", lat=north(13.5), lon=LON),
                                         dict(base, hex="a00004", flight="EXA404", lat=north(5), lon=east(-20))]}
        resp = mock.Mock(status_code=200, headers={"Content-Type": "application/json"})
        resp.text = json.dumps(feed)
        resp.json = lambda: feed
        resp.raise_for_status = lambda: None
        with mock.patch.object(server.req, "get", return_value=resp), \
                mock.patch.object(AT.time, "time", return_value=NOW):
            return self.endpoint("/api/live")(**kw)

    def test_live_marks_the_airports_traffic(self):
        self.scene()
        out = self.live(airport="zza")
        self.assertEqual({k: out["airport"][k] for k in ("found", "code", "iata", "name", "arrivals", "landings_30d")},
                         {"found": True, "code": "ZZA1", "iata": "ZZA", "name": "Example Major", "arrivals": True,
                          "landings_30d": 154})
        st = {a["icao"]: a["airport_status"] for a in out["aircraft"]}
        self.assertEqual(st["A00001"]["state"], "approach")
        self.assertAlmostEqual(st["A00001"]["distance"], 5.5, delta=0.2)     # from the live position, in nmi
        self.assertNotIn("last", st["A00001"])
        self.assertNotIn("callsign", st["A00001"])
        self.assertEqual((st["A00003"]["state"], st["A00003"]["runway"]), ("departed", "36"))
        self.assertIsNone(st["A00004"])

    def test_live_without_or_with_an_unknown_airport(self):
        out = self.live()
        self.assertNotIn("airport", out)
        self.assertTrue(all("airport_status" not in a for a in out["aircraft"]))
        out = self.live(airport="QQQQ")
        self.assertEqual(out["airport"], {"found": False, "code": "QQQQ"})
        self.assertEqual(len(out["aircraft"]), 3)
        self.assertEqual(self.live(airport="<b>x")["airport"]["code"], "BX")

    def test_the_box_suggestions(self):
        with mock.patch.object(AT.time, "time", return_value=NOW):
            j = self.endpoint("/api/live/airports")()
        self.assertEqual([a["code"] for a in j["airports"]], ["ZZA1", "ZZB1"])
        self.assertEqual(j["min_landings"], AT.MIN_LANDINGS)

    def test_the_panels_coming_in_list(self):
        self.scene()
        with mock.patch.object(AT.time, "time", return_value=NOW), \
                mock.patch.object(server.time, "time", return_value=NOW):
            j = self.endpoint("/api/airports/{code}/summary")(code="ZZA1")
        self.assertTrue(j["arrivals"])
        self.assertEqual([(c["icao"], c["callsign"], c["state"]) for c in j["coming_in"]],
                         [("A00001", "EXA101", "approach"), ("A00002", "EXA202", "expected")])
        self.assertAlmostEqual(j["coming_in"][0]["distance"], 5.5, delta=0.2)   # its last stored fix
        self.assertEqual(j["coming_in"][0]["altitude"], 2200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
