"""v3.4.211: the history of emergency squawks. emergencies.py's rule for one emergency,
what the collector writes, the fill from sightings already stored, how each one ended
(/api/emergencies), and schema v25 on a fresh install and an upgrade."""
import json
import os
import sqlite3
import time
import unittest
from unittest import mock

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")

import collector  # noqa: E402
import emergencies  # noqa: E402
import flights  # noqa: E402
from schema_migrations import CURRENT_SCHEMA_VERSION, _migration_v25_emergencies, apply_schema_migrations  # noqa: E402
from test_collector_state import _PollCase  # noqa: E402

# An address no country's register has, so nothing real is looked up for it.
PLANE = {"hex": "c0f00d", "flight": "DEMO1 ", "lat": 40.0, "lon": -90.0, "alt_baro": 12000, "gs": 300}
HEX = "C0F00D"


def run(*sightings, icao=HEX):
    """The emergencies in made-up sightings (seconds, squawk[, altitude[, callsign]])."""
    out = []
    for at, squawk, *rest in sightings:
        altitude, callsign = (rest + [9000, "DEMO1"][len(rest):])
        changed = emergencies.advance(out[-1] if out else None, at, squawk, altitude, callsign)
        if changed and (not out or changed[-1] is not out[-1]):
            out.append(changed[-1])
    return [(e["code"], e["started_at"], e["ended_at"], e["next_squawk"]) for e in out]


class TestRule(unittest.TestCase):

    def test_a_normal_code_ends_it(self):
        self.assertEqual(run((0, "1200"), (60, "7700"), (120, "7700"), (180, "1200"), (240, "1200")),
                         [("7700", 60, 120, "1200")])

    def test_leaving_range_leaves_the_code_open(self):
        self.assertEqual(run((0, "7600"), (60, "7600")), [("7600", 0, 60, None)])

    def test_a_gap_in_range_doesnt_split_it_and_a_long_one_does(self):
        gap = emergencies.OUT_OF_RANGE
        self.assertEqual(run((0, "7700"), (gap, "7700")), [("7700", 0, gap, None)])
        self.assertEqual(len(run((0, "7700"), (gap + 1, "7700"))), 2)
        # Back an hour later on a normal code: that isn't how it ended.
        self.assertEqual(run((0, "7700"), (3600, "1200")), [("7700", 0, 0, None)])

    def test_dialing_away_and_back_is_one(self):
        self.assertEqual(run((0, "7700"), (60, "1200"), (300, "7700"), (360, "7700")), [("7700", 0, 360, None)])
        self.assertEqual(len(run((0, "7700"), (60, "1200"), (emergencies.RESUME + 1, "7700"))), 2)

    def test_another_emergency_code_is_its_own(self):
        self.assertEqual(run((0, "7600"), (60, "7700"), (120, "1200")), [("7600", 0, 0, "7700"), ("7700", 60, 60, "1200")])

    def test_a_missing_squawk_says_nothing(self):
        self.assertEqual(run((0, "7700"), (60, ""), (120, "7700")), [("7700", 0, 120, None)])

    def test_altitude_and_callsign_fill_in_when_they_arrive(self):
        ev = emergencies.advance(None, 0, "7700", None, "")[-1]
        emergencies.advance(ev, 60, "7700", 9000, "DEMO1")
        emergencies.advance(ev, 120, "7700", 7000, "")
        emergencies.advance(ev, 180, "7700", None, "")
        self.assertEqual((ev["start_altitude"], ev["end_altitude"], ev["callsign"]), (9000, 7000, "DEMO1"))


class _Case(_PollCase):

    def setUp(self):
        super().setUp()
        for mod in (emergencies, flights):
            mod.reset()
            self.addCleanup(mod.reset)

    def q(self, sql, *args):
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(sql, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def poll(self, aircraft, now="tick", **extra):
        """One real poll, 15 s after the last, with the collector's clock set to match."""
        at = self.clock + 15
        with mock.patch.object(collector.time, "time", return_value=at):
            super().poll(aircraft, now, **extra)

    def kept(self):
        return self.q("SELECT icao, code, started_at, ended_at, next_squawk FROM emergencies ORDER BY started_at, icao")

    def fly(self, *squawks, **fields):
        for i, sq in enumerate(squawks):
            self.poll([dict(PLANE, squawk=sq, lon=-90 + i / 20, **fields)])

    def listed(self, now=None):
        conn = sqlite3.connect(self.db)
        try:
            return emergencies.listed(conn, self.cfg, int(now or self.clock))
        finally:
            conn.close()

    def fill(self):
        for _ in range(50):
            if emergencies.fill_step(self.db):
                return
        self.fail("the fill never finished")


class TestCollector(_Case):

    def test_written_as_it_happens(self):
        self.fly("1200", "7700", "7700", "2417")
        t = int(self.clock)
        self.assertEqual(self.kept(), [(HEX, "7700", t - 30, t - 15, "2417")])

    def test_a_restart_carries_on(self):
        self.fly("7700", "7700")
        emergencies.reset()
        self.fly("7700", "1200")
        self.assertEqual([(r[3] - r[2], r[4]) for r in self.kept()], [(30, "1200")])

    def test_ordinary_traffic_writes_nothing(self):
        self.fly("1200", "2417", "")
        self.assertEqual(self.kept(), [])

    def test_a_failure_never_stops_the_poll(self):
        self.q("DROP TABLE emergencies")
        with self.assertLogs("adsb.emergencies", "WARNING") as logs:
            self.fly("7700", "7700")
        self.assertEqual((len(logs.output), self.rows()), (1, 2))


class TestFill(_Case):

    def test_the_stored_sightings_give_the_same_list(self):
        self.fly("1200", "7700", "7700", "1200")
        self.poll([dict(PLANE, hex="c0f00e", squawk="7600")])
        self.fly("7500")
        live = self.kept()
        self.assertEqual(len(live), 3)
        self.q("DELETE FROM emergencies")
        with mock.patch.object(emergencies, "FILL_ROWS", 2):
            self.fill()
        self.assertEqual(self.kept(), live)
        self.fly("7500", "1200")                    # the open one carries on after it
        self.assertEqual(len(self.kept()), 3)

    def test_it_pauses_and_carries_on(self):
        self.fly("7700", "1200", "1200", "1200")
        self.q("DELETE FROM emergencies")
        with mock.patch.object(emergencies, "FILL_ROWS", 1):
            self.assertFalse(emergencies.fill_step(self.db, budget=0))
            self.assertFalse(self.listed()["fill"]["done"])
            self.fill()
        self.assertEqual(len(self.kept()), 1)
        self.assertEqual(self.listed()["fill"], {"done": True, "pct": 100, "since": int(self.clock) - 45})

    def test_a_new_install_is_done_at_once_and_older_rows_stay(self):
        self.assertTrue(emergencies.fill_step(self.db))
        self.assertAlmostEqual(self.listed()["fill"]["since"], time.time(), delta=60)
        self.fly("7700")
        self.q("DELETE FROM all_sightings")         # retention: the history outlives the sightings
        self.assertTrue(emergencies.fill_step(self.db))
        self.assertEqual(len(self.kept()), 1)

    def test_never_raises(self):
        with self.assertLogs("adsb.emergencies", "WARNING"):
            self.assertFalse(emergencies.fill_step(self.db, open_conn=mock.Mock(side_effect=sqlite3.OperationalError("locked"))))


class TestHowItEnded(_Case):

    def one(self, now=None):
        found = self.listed(now)["emergencies"]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_while_it_happens(self):
        self.poll([dict(PLANE, squawk="7700", alt_baro=30000)])
        self.poll([dict(PLANE, squawk="7700", alt_baro=26000, lon=-90.1)])
        e = self.one()
        self.assertEqual((e["active"], e["brief"], e["trend"], e["in_range"], e["meaning"]),
                         (True, False, "descending", True, "General emergency"))
        self.assertEqual((e["start_altitude"], e["end_altitude"]), (30000, 26000))

    def test_left_range_on_it(self):
        self.fly(*["7700"] * 6)
        e = self.one(self.clock + 3600)
        self.assertEqual((e["active"], e["in_range"], e["next_squawk"], e["landed"], e["brief"], e["replay"]),
                         (False, False, None, None, False, True))

    def test_short_ones_are_marked(self):
        self.fly("7700", "1200")
        self.assertTrue(self.one()["brief"])

    def test_went_back_and_carried_on(self):
        self.fly("7700", "7700", "1200")
        self.assertFalse(self.one(self.clock + 3600)["carried_on"])
        for _ in range(45):
            self.fly("1200")
        self.assertTrue(self.one()["in_range"])
        self.assertFalse(self.one()["carried_on"])
        self.assertTrue(self.one(self.clock + 3600)["carried_on"])

    def test_landed_in_the_same_flight_only(self):
        self.fly(*["7700"] * 5)
        end = int(self.clock)
        add = "INSERT INTO airport_events (kind, airport, runway, at, icao, callsign) VALUES ('landing', 'KDEM', '36', ?, ?, 'DEMO1')"
        self.q(add, end + 7200, HEX)
        self.assertIsNone(self.one(end + 9000)["landed"])
        self.q(add, end + 30, HEX)
        self.assertEqual(self.one(end + 9000)["landed"], {"airport": "KDEM", "name": "", "runway": "36", "at": end + 30})

    def test_replay_only_while_the_sightings_are_kept(self):
        self.fly("7700")
        self.q("DELETE FROM all_sightings")
        self.assertFalse(self.one()["replay"])

    def test_the_api(self):
        import server
        self.fly("7700", "7700")
        self.poll([dict(PLANE, hex="ae0f0f", flight="DEMO2 ", squawk="7600")])
        app = server.get_app(self.cfg, os.devnull)
        out = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/emergencies")()
        json.dumps(out)
        self.assertEqual([e["icao"] for e in out["emergencies"]], ["AE0F0F", HEX])      # newest first
        self.assertEqual([e["is_military"] for e in out["emergencies"]], [True, False])
        self.assertEqual((out["total"], out["codes"]["7500"]), (2, "Hijack"))


class TestCollectorLoop(_Case):

    def test_the_loop_runs_the_upgrade_steps(self):
        """main.py's own loop: the one-time type fix (faa_types.py) and the read of stored emergencies."""
        import faa_types
        import main
        from test_faa_types import use_types
        use_types(self)
        self.fly("7700", "7700", "1200")
        self.q("DELETE FROM emergencies")
        self.q("INSERT INTO seen_aircraft (icao, first_seen_at, aircraft_type) VALUES ('A00001', 1, 'GLF4')")
        emergencies.reset()
        stop = mock.Mock()
        stop.is_set.side_effect = [False, True, True, True]
        with mock.patch.object(main, "wait_for_plausible_clock"), mock.patch.object(main, "fetch_and_store"):
            main.run_collector(self.cfg, stop)
        self.assertEqual([r[1] for r in self.kept()], ["7700"])
        self.assertEqual(self.q("SELECT aircraft_type FROM seen_aircraft WHERE icao = 'A00001'"), [("RV12",)])
        self.assertTrue(faa_types.source())


class TestMigration(_Case):

    def test_fresh_install(self):
        self.assertEqual(self.q("SELECT MAX(version) FROM schema_version")[0][0], CURRENT_SCHEMA_VERSION)
        self.assertEqual(self.kept(), [])

    def test_an_upgrade_from_v24_finds_the_past_ones(self):
        self.fly("7700", "7700", "1200")
        self.q("DROP TABLE emergencies")
        self.q("DELETE FROM schema_version WHERE version >= 25")
        conn = sqlite3.connect(self.db)
        result = apply_schema_migrations(conn, "test")
        conn.close()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual((result["starting_version"], result["ending_version"]), (24, CURRENT_SCHEMA_VERSION))
        emergencies.reset()
        self.fill()
        self.assertEqual([(r[1], r[4]) for r in self.kept()], [("7700", "1200")])

    def test_a_rerun_keeps_the_rows(self):
        self.fly("7700")
        conn = sqlite3.connect(self.db)
        _migration_v25_emergencies(conn)
        conn.commit()
        conn.close()
        self.assertEqual(len(self.kept()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
