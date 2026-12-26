"""How many flights each aircraft has made (v3.4.210): the aircraft_flights table on
a fresh install and an upgrade (schema v24), kept up to date by a real collector
poll, counting what was stored before (exact, from the hourly table, carried on
after a stop, again after a downgrade), and the read paths: Search, the aircraft
page, Military and Watchlist. Aircraft and callsigns are invented.
"""
import json
import os
import random
import sqlite3
import time
import unittest
from unittest import mock

import collector
import flights
import hexdb_resolver
import search
import server
from schema_migrations import CURRENT_SCHEMA_VERSION, _migration_v24_aircraft_flights, apply_schema_migrations
from test_flights import _Db as _FlightsDb

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")

MIN, HOUR, DAY = 60, 3600, 86400


class _Db(_FlightsDb):

    def setUp(self):
        super().setUp()
        flights.reset()
        self.addCleanup(flights.reset)
        collector.ensure_lookup_indexes(self.db)
        for p in (mock.patch.object(hexdb_resolver, "enqueue", return_value=False),
                  mock.patch.object(hexdb_resolver, "start_worker")):
            p.start()
            self.addCleanup(p.stop)

    def q(self, sql, *args):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def poll(self, ts, *aircraft):
        """One real poll at `ts`: (hex, altitude or None[, has a position])."""
        listed = []
        for hx, alt, *placed in aircraft:
            a = {"hex": hx.lower(), "flight": "EXA1", "gs": 300, "t": "B738"}
            if alt is not None:
                a["alt_baro"] = alt
            if not placed or placed[0]:
                a.update(lat=40.0, lon=-90.0)
            listed.append(a)
        payload = {"now": ts, "aircraft": listed}
        resp = mock.Mock(status_code=200, headers={"Content-Type": "application/json"}, text=json.dumps(payload))
        resp.json = lambda: payload
        resp.raise_for_status = lambda: None
        with mock.patch.object(collector.requests, "get", return_value=resp), \
                mock.patch.object(collector.time, "time", return_value=float(ts)), \
                mock.patch.object(collector, "run_due_cleanup"):
            collector.fetch_and_store(self.cfg, collector.build_watchlist_lookup(self.cfg))

    def fill(self):
        for _ in range(200):
            if flights.fill_step(self.db, budget=5):
                return
        self.fail("the count never finished")

    def spans(self, icao):
        return self.q("SELECT started_at, ended_at FROM aircraft_flights WHERE icao = ? ORDER BY started_at", icao)

    def counts(self, *icaos, **kw):
        conn = sqlite3.connect(self.db)
        try:
            return flights.counts(conn, icaos, **kw)
        finally:
            conn.close()

    def forget(self):
        """As if the version before this one had stored everything so far."""
        self.execute("DELETE FROM aircraft_flights WHERE 1 = ?", [(1,)])
        self.execute("DELETE FROM _aerodrome_meta WHERE key = ?", [(flights.META_KEY,)])
        flights.reset()


class TestSchema(_Db):

    def test_a_fresh_install_has_the_table(self):
        self.assertEqual([r[1] for r in self.q("PRAGMA table_info(aircraft_flights)")],
                         ["icao", "started_at", "ended_at", "end_low"])
        self.assertEqual(self.q("SELECT MAX(version) FROM schema_version")[0][0], CURRENT_SCHEMA_VERSION)

    def test_an_upgrade_from_v23_adds_it_and_counts_the_history(self):
        t = self.now - 5 * HOUR
        for k in (0, 1, 2, 120, 121):
            self.poll(t + k * MIN, ("A0F201", 30000))
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE aircraft_flights")
        conn.execute("DELETE FROM schema_version WHERE version >= 24")
        conn.commit()
        result = apply_schema_migrations(conn, "test")
        conn.close()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual((result["starting_version"], result["ending_version"]), (23, CURRENT_SCHEMA_VERSION))
        self.assertIsNone(self.counts("A0F201"), "no number before it's counted")
        self.fill()
        self.assertEqual(self.spans("A0F201"), [(t, t + 2 * MIN), (t + 120 * MIN, t + 121 * MIN)])

    def test_a_rerun_keeps_its_rows(self):
        self.poll(self.now, ("A0F202", 30000))
        conn = sqlite3.connect(self.db)
        _migration_v24_aircraft_flights(conn)
        conn.commit()
        conn.close()
        self.assertEqual(self.spans("A0F202"), [(self.now, self.now)])


class TestPolls(_Db):

    def test_each_poll_carries_the_flight_on_and_a_long_gap_starts_the_next(self):
        t = self.now - DAY
        for k in range(5):
            self.poll(t + k * 30, ("A0F211", 30000), ("A0F212", 30000))
        self.poll(t + 24 * MIN, ("A0F211", 31000))             # out of range at cruise: still the same
        self.poll(t + 24 * MIN + 31 * MIN, ("A0F211", 31000))
        self.assertEqual(self.spans("A0F211"), [(t, t + 24 * MIN), (t + 55 * MIN, t + 55 * MIN)])
        self.assertEqual(self.spans("A0F212"), [(t, t + 120)])

    def test_a_landing_ends_it_after_ten_minutes(self):
        t = self.now - DAY
        self.poll(t, ("A0F213", 1200))
        self.poll(t + 11 * MIN, ("A0F213", 1300))
        self.poll(t + 20 * MIN, ("A0F213", 9000))              # 9 min: the same one
        self.assertEqual(self.spans("A0F213"), [(t, t), (t + 11 * MIN, t + 20 * MIN)])

    def test_heard_without_a_position_counts_and_an_unknown_height_is_not_the_ground(self):
        t = self.now - DAY
        self.poll(t, ("A0F214", None, False))
        self.poll(t + 15 * MIN, ("A0F214", None, False))
        self.assertEqual(self.spans("A0F214"), [(t, t + 15 * MIN)])

    def test_a_clock_that_went_back_changes_nothing_already_counted(self):
        t = self.now - DAY
        self.poll(t, ("A0F215", 30000))
        self.poll(t + 5 * MIN, ("A0F215", 30000))
        self.poll(t + 2 * MIN, ("A0F215", 30000))
        self.assertEqual(self.spans("A0F215"), [(t, t + 5 * MIN)])

    def test_an_error_never_stops_the_poll(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE aircraft_flights")
        conn.commit()
        conn.close()
        with self.assertLogs("adsb.flights", "WARNING") as logged:
            self.poll(self.now, ("A0F216", 30000))
            self.poll(self.now + 30, ("A0F216", 30000))
        self.assertEqual(self.q("SELECT COUNT(*) FROM all_sightings")[0][0], 2)
        self.assertEqual(len(logged.records), 1, "said once, not every poll")


class TestCountingTheHistory(_Db):

    def random_history(self, seed, icaos=6):
        """Polls over a few days with gaps of every kind, stored by the real collector."""
        rng = random.Random(seed)
        state = {f"A0F3{n:02X}": 0 for n in range(icaos)}
        t = self.now - 3 * DAY
        while t < self.now - HOUR:
            seen = []
            for icao in state:
                if state[icao] <= t:
                    seen.append((icao, rng.choice([None, 900, 2400, 2600, 9000, 34000]), rng.random() > 0.15))
                    if rng.random() < 0.3:
                        state[icao] = t + rng.choice([8, 12, 20, 29, 30, 31, 45, 400, 900]) * MIN
            if seen:
                self.poll(t, *seen)
            t += 2 * MIN
        return list(state)

    def test_the_count_afterwards_matches_the_one_kept_poll_by_poll_and_the_list(self):
        icaos = self.random_history(1)
        live = {i: self.spans(i) for i in icaos}
        self.assertGreater(sum(map(len, live.values())), 40)
        self.forget()
        self.fill()
        for icao in icaos:
            self.assertEqual(self.spans(icao), live[icao], icao)
            listed = self.flights_ep(icao, window="all")["flights"]
            self.assertEqual(sorted((f["start"], f["end"]) for f in listed), live[icao], icao)
        self.assertEqual(self.counts(*icaos), {i: len(live[i]) for i in icaos})

    def test_older_than_the_sightings_kept_comes_from_the_hourly_table(self):
        t = (self.now - 40 * DAY) // HOUR * HOUR
        for start in (t, t + 5 * HOUR, t + 2 * DAY, t + 39 * DAY):
            for k in range(20):                                # each crosses into the next hour
                self.poll(start + 50 * MIN + k * MIN, ("A0F321", 30000))
        live = self.spans("A0F321")
        self.assertEqual(len(live), 4)
        self.execute("DELETE FROM all_sightings WHERE seen_at < ?", [(t + 5 * HOUR + 58 * MIN,)])   # pruned mid-flight
        self.forget()
        self.fill()
        self.assertEqual(self.spans("A0F321"), live)

    def test_without_the_lookup_index_the_hourly_table_gives_them_all(self):
        t = (self.now - 2 * DAY) // HOUR * HOUR
        for k in (0, 10, 20, 300, 310):
            self.poll(t + k * MIN, ("A0F322", 30000))
        live = self.spans("A0F322")
        conn = sqlite3.connect(self.db)
        conn.execute("DROP INDEX idx_all_icao_seen")
        conn.commit()
        conn.close()
        self.forget()
        self.fill()
        self.assertEqual(self.spans("A0F322"), live)

    def test_it_carries_on_where_it_stopped_and_gives_no_number_until_the_end(self):
        t = self.now - 2 * DAY
        icaos = [f"A0F4{n:02X}" for n in range(12)]
        for k in (0, 1, 90, 91):
            self.poll(t + k * MIN, *[(i, 30000) for i in icaos])
        live = {i: self.spans(i) for i in icaos}
        self.forget()
        with mock.patch.object(flights, "FILL_SLICE_SEC", -1), mock.patch.object(flights, "FILL_BATCH", 5):
            self.assertFalse(flights.fill_step(self.db, budget=0))
            self.assertFalse(flights.fill_step(self.db, budget=0))
            conn = sqlite3.connect(self.db)
            status = flights.fill_status(conn)
            conn.close()
            self.assertEqual(status, {"state": "running", "pct": 16})
            self.assertIsNone(self.counts(*icaos))
            flights.reset()                                    # a restart
            self.poll(t + 92 * MIN, *[(i, 30000) for i in icaos])      # polls go on meanwhile
            while not flights.fill_step(self.db, budget=0):
                pass
        for icao in icaos:
            self.assertEqual(self.spans(icao), [live[icao][0], (t + 90 * MIN, t + 92 * MIN)], icao)

    def test_a_flight_going_on_during_the_upgrade_is_one_flight(self):
        t = self.now - HOUR
        for k in range(10):
            self.poll(t + k * MIN, ("A0F323", 1500))
        self.forget()
        self.poll(t + 10 * MIN, ("A0F323", 1500))              # the first poll after it
        self.fill()
        self.poll(t + 19 * MIN, ("A0F323", 1500))
        self.poll(t + 30 * MIN, ("A0F323", 1500))              # low, 11 min: the next one
        self.assertEqual(self.spans("A0F323"), [(t, t + 19 * MIN), (t + 30 * MIN, t + 30 * MIN)])

    def test_sightings_stored_by_an_older_version_in_between_are_counted_again(self):
        t = self.now - DAY
        self.poll(t, ("A0F324", 30000))
        self.fill()
        self.assertEqual(self.counts("A0F324"), {"A0F324": 1})
        with mock.patch.object(flights, "on_poll"):            # 3.4.209 for a while
            self.poll(t + 2 * HOUR, ("A0F324", 30000))
        flights.reset()
        self.poll(t + 5 * HOUR, ("A0F324", 30000))
        self.assertIsNone(self.counts("A0F324"), "short by one, so not shown")
        self.fill()
        self.assertEqual(self.counts("A0F324"), {"A0F324": 3})

    def test_an_ordinary_restart_counts_nothing_again(self):
        self.poll(self.now - HOUR, ("A0F325", 30000))
        self.fill()
        flights.reset()
        self.poll(self.now, ("A0F325", 30000))
        self.assertEqual(self.counts("A0F325"), {"A0F325": 2})

    def test_a_failure_is_logged_and_tried_again(self):
        self.poll(self.now, ("A0F326", 30000))
        self.forget()
        with mock.patch.object(flights, "stored_flights", side_effect=sqlite3.OperationalError("disk I/O error")), \
                self.assertLogs("adsb.flights", "WARNING"):
            self.assertFalse(flights.fill_step(self.db))
        self.fill()
        self.assertEqual(self.counts("A0F326"), {"A0F326": 1})


class TestReading(_Db):

    def setUp(self):
        super().setUp()
        self.eps = {r.path: r.endpoint for r in server.get_app(self.cfg, os.devnull).routes if hasattr(r, "endpoint")}

    def test_search_gives_all_flights_and_those_in_a_date_range(self):
        for days in (20, 9, 9.5, 2):
            self.poll(int(self.now - days * DAY), ("A0F401", 30000))
        self.fill()
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        parsed = search.parse_query("A0F401")
        (row,) = search.execute_search(conn, parsed)["rows"]
        self.assertEqual((row["sighting_count"], row["flight_count"]), (4, 4))
        self.assertNotIn("window_flights", row)
        parsed["time_range"] = (self.now - 10 * DAY, self.now - 5 * DAY)
        (row,) = search.execute_search(conn, parsed)["rows"]
        self.assertEqual((row["flight_count"], row["window_flights"]), (4, 2))

    def test_a_flight_across_the_edge_of_the_range_is_in_it(self):
        t = self.now - DAY
        for k in range(10):
            self.poll(t + k * MIN, ("A0F402", 30000))
        self.fill()
        self.assertEqual(self.counts("A0F402", t0=t + 5 * MIN, t1=t + HOUR), {"A0F402": 1})
        self.assertEqual(self.counts("A0F402", t0=t - HOUR, t1=t), {}, "the end isn't part of it")
        self.assertEqual(self.counts("A0F402", t0=t + 10 * MIN, t1=t + HOUR), {})

    def test_the_aircraft_page_gets_the_number_or_how_far_the_count_is(self):
        for k in (0, 1, 200):
            self.poll(self.now - DAY + k * MIN, ("A0F403", 30000))
        got = self.eps["/api/aircraft/{icao}"]("A0F403")
        self.assertEqual((got["sighting_count"], got["flight_count"], got["flight_count_pct"]), (3, None, 0))
        self.fill()
        got = self.eps["/api/aircraft/{icao}"]("A0F403")
        self.assertEqual((got["sighting_count"], got["flight_count"], got["flight_count_pct"]), (3, 2, 100))

    def test_military_counts_the_flights_in_its_own_window(self):
        self.cfg["retention"]["military_days"] = 7
        for days in (30, 3, 1):
            self.poll(self.now - days * DAY, ("AE0F01", 30000))
        (row,) = self.eps["/api/military"]()["aircraft"]
        self.assertIsNone(row["latest"]["flight_count"])
        self.fill()
        (row,) = self.eps["/api/military"]()["aircraft"]
        self.assertEqual((row["latest"]["sighting_count"], row["latest"]["flight_count"]), (2, 2))

    def test_watchlist_counts_only_flights_since_it_was_added(self):
        for days in (6, 5):
            self.poll(self.now - days * DAY, ("A0F404", 30000))
        self.cfg["watchlist"] = [{"icao": "A0F404", "label": "Example"}]
        for days in (3, 1):
            self.poll(self.now - days * DAY, ("A0F404", 30000))
        self.fill()
        (row,) = self.eps["/api/watchlist"]()["aircraft"]
        self.assertEqual((row["latest"]["sighting_count"], row["latest"]["flight_count"]), (2, 2))
        self.assertEqual(self.counts("A0F404"), {"A0F404": 4})

    def test_a_list_can_only_name_its_own_tables(self):
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        with self.assertRaises(ValueError):
            flights.counts_listed(conn, "all_sightings; --", ["A0F404"], 0)

    def test_the_list_shows_a_stretch_without_any_position(self):
        t = self.now - 5 * HOUR
        self.poll(t, ("A0F405", 30000, False))
        self.poll(t + 2 * HOUR, ("A0F405", 30000))
        newest, oldest = self.flights_ep("A0F405", window="24h")["flights"]
        self.assertEqual([(f["sightings"], f["fixes"]) for f in (newest, oldest)], [(1, 1), (1, 0)])

    def test_more_aircraft_than_one_query_can_name(self):
        icaos = [f"B{n:05X}" for n in range(1203)]
        self.execute("INSERT INTO aircraft_flights (icao, started_at, ended_at) VALUES (?, ?, ?)",
                     [(i, 1, 2) for i in icaos])
        self.fill()
        self.execute("INSERT OR IGNORE INTO aircraft_flights (icao, started_at, ended_at) VALUES (?, ?, ?)",
                     [(i, 1, 2) for i in icaos])
        self.assertEqual(self.counts(*icaos), dict.fromkeys(icaos, 1))


if __name__ == "__main__":
    unittest.main()
