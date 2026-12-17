"""v3.4.206: how old a plane is. aircraft_age.py's lookups (the FAA file, the
feed's year, PIA), the generator (scripts/gen_faa_years.py) on a small made-up
registry, schema v23 (seen_aircraft.year_built and its one-time fill), the
collector's write, and the fields on /api/live, the aircraft page and Search."""
import csv
import importlib.util
import io
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")

import aircraft_age  # noqa: E402
import pia  # noqa: E402
from schema_migrations import CURRENT_SCHEMA_VERSION, _migration_v23_year_built, apply_schema_migrations  # noqa: E402
from search import detail_for_aircraft, execute_search, parse_query  # noqa: E402
from test_collector_state import PLANE, _PollCase  # noqa: E402
from test_pia import _hex, _registry  # noqa: E402  (_registry: a made-up registry for --check)

REPO = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("gen_faa_years", REPO / "scripts" / "gen_faa_years.py")
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

PIA_HEX = f"{pia._STARTS[0]:06X}"
THIS_YEAR = time.localtime().tm_year
# Made-up FAA records: address → (year, airworthiness date).
RECORDS = {
    0xA00001: (1998, 19990314),
    0xA00005: (1967, None),
    0xA00010: (None, 20150601),
    0xA00011: (2001, 20150601),
    pia._STARTS[0]: (1990, 19900101),          # never served: a PIA address has no year
}


def use_records(case, records=RECORDS, built="2026-12-07"):
    """Point aircraft_age at a made-up faa_years.csv for the rest of the test."""
    path = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))) / "faa_years.csv"
    path.write_text(gen.render(records, built))
    p = mock.patch.object(aircraft_age, "DATA_PATH", path)
    p.start()
    case.addCleanup(p.stop)
    aircraft_age._data = None
    case.addCleanup(setattr, aircraft_age, "_data", None)
    return path


class TestLookup(unittest.TestCase):

    def setUp(self):
        use_records(self)

    def test_faa_record(self):
        self.assertEqual(aircraft_age.faa_record("A00001"), (1998, "1999-03-14"))
        self.assertEqual(aircraft_age.faa_record("a00001 "), (1998, "1999-03-14"))
        self.assertEqual(aircraft_age.faa_record("A00005"), (1967, None))
        self.assertEqual(aircraft_age.faa_record("A00010"), (None, "2015-06-01"))
        for code in ("A00002", "A00000", "4CA001", "ADF7C8", PIA_HEX, "", None, "XYZ123", "~A00001", 7):
            with self.subTest(code=code):
                self.assertEqual(aircraft_age.faa_record(code), (None, None))
        self.assertEqual(aircraft_age.source_date(), "2026-12-07")

    def test_feed_year(self):
        for value, want in ((2004, 2004), ("2004", 2004), (" 1967 ", 1967), (THIS_YEAR + 1, THIS_YEAR + 1),
                            (THIS_YEAR + 2, None), (1902, None), (1903, 1903), ("04", None), ("20a4", None),
                            ("", None), (None, None), (True, None), (2004.0, None), (["2004"], None)):
            with self.subTest(value=value):
                self.assertEqual(aircraft_age.feed_year(value), want)

    def test_build_year_prefers_the_faa_and_never_marks_a_pia(self):
        self.assertEqual(aircraft_age.build_year("A00001", "2001"), 1998)    # FAA wins for a US plane
        self.assertEqual(aircraft_age.build_year("A00010", "2012"), 2012)    # FAA has no year: the feed's
        self.assertEqual(aircraft_age.build_year("4CA001", 2004), 2004)      # not US: the feed's
        self.assertIsNone(aircraft_age.build_year("4CA001"))
        self.assertIsNone(aircraft_age.build_year(PIA_HEX, "2004"))
        self.assertIsNone(aircraft_age.build_year("~4CA001", "2004"))

    def test_a_missing_file_leaves_the_feed(self):
        aircraft_age._data = None
        with mock.patch.object(aircraft_age, "DATA_PATH", REPO / "no-such-faa-years.csv"), \
                self.assertLogs("adsb.aircraft_age", "WARNING"):
            self.assertEqual(aircraft_age.faa_record("A00001"), (None, None))
            self.assertEqual(aircraft_age.build_year("A00001", 2001), 2001)


class TestGenerator(unittest.TestCase):

    HEAD = ["N-NUMBER", "YEAR MFR", "NAME", "AIR WORTH DATE", "MODE S CODE HEX", ""]

    def build(self, master, **kw):
        """A made-up ReleasableAircraft.zip with MASTER.txt's real column names, a BOM, padded fields."""
        path = os.path.join(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")), "ReleasableAircraft.zip")
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\r\n")
        w.writerow(self.HEAD)
        for row in master:
            w.writerow([f"{v:<10}" for v in row])
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(zipfile.ZipInfo("MASTER.txt", (2026, 12, 3, 23, 0, 0)), "﻿" + out.getvalue())
        return gen.aircraft_years(path, min_rows=kw.get("min_rows", 1))

    def test_keeps_year_and_date_never_a_name(self):
        master = [["1", "1998", "OWNER A", "19990314", _hex("1"), ""],
                  ["1A", "    ", "OWNER B", "20150601", _hex("1A"), ""],
                  ["1B", "1967", "OWNER C", "        ", _hex("1B"), ""],
                  ["1C", "", "OWNER D", "", _hex("1C"), ""],                       # neither: left out
                  ["1D", "1850", "OWNER E", "20261301", _hex("1D"), ""],           # junk year and date
                  ["1E", "2028", "OWNER F", "20261204", _hex("1E"), ""],           # after the registry
                  ["1F", "2027", "OWNER G", "20261203", _hex("1F"), ""],           # next year's model: kept
                  ["2", "1980", "OWNER H", "19800101", "", ""]]                    # no address: skipped
        records, built = self.build(master)
        self.assertEqual(built, "2026-12-03")
        self.assertEqual(records, {int(_hex("1"), 16): (1998, 19990314), int(_hex("1A"), 16): (None, 20150601),
                                   int(_hex("1B"), 16): (1967, None), int(_hex("1F"), 16): (2027, 20261203)})
        text = gen.render(records, built)
        self.assertNotIn("OWNER", text)
        body = [line for line in text.splitlines() if not line.startswith("#")]
        self.assertTrue(all(re.fullmatch(r"\d+,(\d{4})?,(\d{8})?", line) for line in body), body)

    def test_a_formula_mismatch_or_a_repeat_writes_nothing(self):
        with self.assertRaises(SystemExit) as cm:
            self.build([["1", "1998", "OWNER A", "19990314", _hex("1A"), ""]])
        self.assertIn("formula", str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            self.build([["1", "1998", "A", "", _hex("1"), ""], ["1", "1999", "B", "", _hex("1"), ""]])
        self.assertIn("twice", str(cm.exception))

    def test_too_few_rows_writes_nothing(self):
        with self.assertRaises(SystemExit):
            self.build([["1", "1998", "OWNER A", "19990314", _hex("1"), ""]], min_rows=2)

    def test_render_is_deterministic_and_reads_back(self):
        text = gen.render(RECORDS, "2026-12-07")
        self.assertEqual(text, gen.render(dict(reversed(list(RECORDS.items()))), "2026-12-07"))
        use_records(self)
        for code, (y, d) in RECORDS.items():
            if code == pia._STARTS[0]:
                continue
            want = (y, f"{d // 10000:04d}-{d // 100 % 100:02d}-{d % 100:02d}" if d else None)
            self.assertEqual(aircraft_age.faa_record(f"{code:06X}"), want)

    def test_check_mode(self):
        path = _registry([], [])
        out = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))) / "faa_years.csv"
        with mock.patch.object(gen, "aircraft_years", return_value=(RECORDS, "2026-12-07")):
            self.assertEqual(gen.main(["--zip", path, "--out", str(out), "--check"]), 1)
            self.assertEqual(gen.main(["--zip", path, "--out", str(out)]), 0)
            self.assertEqual(gen.main(["--zip", path, "--out", str(out), "--check"]), 0)


class TestCommittedFile(unittest.TestCase):

    def test_well_formed(self):
        text = (REPO / "faa_years.csv").read_text(encoding="ascii")
        head = [line for line in text.splitlines() if line.startswith("#")]
        body = [line for line in text.splitlines() if not line.startswith("#")]
        self.assertEqual(text, gen.HEADER + head[-1] + "\n" + "\n".join(body) + "\n")
        m = re.fullmatch(r"# Built from the registry of (\d{4}-\d{2}-\d{2}): ([\d,]+) aircraft\.", head[-1])
        self.assertTrue(m, head[-1])
        self.assertEqual(int(m.group(2).replace(",", "")), len(body))
        self.assertGreater(len(body), 100_000)
        addr = gen.BASE
        for line in body:
            gap, y, d = re.fullmatch(r"(\d+),(\d{4})?,(\d{8})?", line).groups()
            self.assertTrue(int(gap) >= 1 and (y or d), line)
            addr += int(gap)
        self.assertLessEqual(addr, aircraft_age.US_LAST)


class TestMigration(_PollCase):

    def q(self, sql, *args):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def test_a_fresh_install_has_the_column(self):
        self.assertIn("year_built", {r[1] for r in self.q("PRAGMA table_info(seen_aircraft)")})
        self.assertEqual(self.q("SELECT MAX(version) FROM schema_version")[0][0], CURRENT_SCHEMA_VERSION)

    def test_an_upgrade_from_v22_adds_it_and_fills_us_planes(self):
        use_records(self)
        conn = sqlite3.connect(self.db)
        conn.execute("ALTER TABLE seen_aircraft DROP COLUMN year_built")
        conn.execute("DELETE FROM schema_version WHERE version >= 23")
        for icao in ("A00001", "A00010", "A00002", "4CA001", PIA_HEX):
            conn.execute("INSERT INTO seen_aircraft (icao, first_seen_at, registered_owner) "
                         "VALUES (?, 1, 'Example Air')", (icao,))
        conn.commit()
        result = apply_schema_migrations(conn, "test")
        conn.close()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual((result["starting_version"], result["ending_version"]), (22, CURRENT_SCHEMA_VERSION))
        self.assertEqual(dict(self.q("SELECT icao, year_built FROM seen_aircraft")),
                         {"A00001": 1998, "A00010": None, "A00002": None, "4CA001": None, PIA_HEX: None})
        self.assertEqual(self.q("SELECT COUNT(*) FROM seen_aircraft WHERE registered_owner = 'Example Air'"),
                         [(5,)])

    def test_a_rerun_is_a_no_op_and_keeps_a_year(self):
        use_records(self)
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO seen_aircraft (icao, first_seen_at, year_built) VALUES ('A00001', 1, 1950)")
        _migration_v23_year_built(conn)
        _migration_v23_year_built(conn)
        conn.commit()
        conn.close()
        self.assertEqual(self.q("SELECT year_built FROM seen_aircraft WHERE icao = 'A00001'"), [(1950,)])


class TestWritePath(_PollCase):

    def year(self, icao):
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute("SELECT year_built FROM seen_aircraft WHERE icao = ?", (icao,)).fetchall()
        finally:
            conn.close()
        return rows[0][0] if rows else "absent"

    def test_the_year_is_stored_and_kept(self):
        use_records(self)
        abroad = dict(PLANE, hex="4ca001", flight="DEMO2 ")
        self.poll([dict(PLANE, year="2001"), dict(abroad, year="2004"), dict(PLANE, hex=PIA_HEX.lower(), year="2004")])
        self.assertEqual(self.year("A00001"), 1998)          # the FAA's, not the feed's
        self.assertEqual(self.year("4CA001"), 2004)
        self.assertIsNone(self.year(PIA_HEX))
        self.poll([PLANE, abroad])                            # a poll without a year keeps it
        self.assertEqual((self.year("A00001"), self.year("4CA001")), (1998, 2004))
        self.poll([dict(abroad, year=2005)])                  # a corrected year replaces it
        self.assertEqual(self.year("4CA001"), 2005)

    def test_a_feed_without_one_stores_nothing(self):
        use_records(self, {})
        self.poll([PLANE])
        self.assertIsNone(self.year("A00001"))


class TestReadPath(_PollCase):

    def setUp(self):
        super().setUp()
        use_records(self)
        conn = sqlite3.connect(self.db)
        now = int(time.time())
        for icao, year in (("A00001", 1998), ("4CA001", 2004), ("4CA002", None), ("A00011", 2001), (PIA_HEX, None)):
            conn.execute("INSERT INTO seen_aircraft (icao, first_seen_at, last_seen_at, sighting_count, year_built) "
                         "VALUES (?, ?, ?, 1, ?)", (icao, now - 60, now, year))
        conn.commit()
        conn.close()

    def detail(self, icao):
        conn = sqlite3.connect(self.db)
        try:
            d = detail_for_aircraft(conn, icao)
        finally:
            conn.close()
        return d["year_built"], d["in_service_since"]

    def test_the_aircraft_page_fields(self):
        self.assertEqual(self.detail("A00001"), (1998, "1999-03-14"))
        self.assertEqual(self.detail("A00011"), (2001, "2015-06-01"))
        self.assertEqual(self.detail("4CA001"), (2004, None))
        self.assertEqual(self.detail("4CA002"), (None, None))
        self.assertEqual(self.detail(PIA_HEX), (None, None))

    def test_a_year_stored_before_the_address_became_a_pia_is_hidden(self):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE seen_aircraft SET year_built = 1990 WHERE icao = ?", (PIA_HEX,))
        conn.commit()
        try:
            rows = execute_search(conn, parse_query(""))["rows"]
        finally:
            conn.close()
        self.assertEqual(self.detail(PIA_HEX), (None, None))
        self.assertEqual([r["year_built"] for r in rows if r["icao"] == PIA_HEX], [None])

    def test_search_sorts_by_it_with_unknown_last(self):
        conn = sqlite3.connect(self.db)
        try:
            asc = execute_search(conn, parse_query(""), order="built")
            desc = execute_search(conn, parse_query(""), order="built", direction="desc")
        finally:
            conn.close()
        self.assertEqual([r["icao"] for r in asc["rows"]][:3], ["A00001", "A00011", "4CA001"])
        self.assertEqual([r["year_built"] for r in asc["rows"]], [1998, 2001, 2004, None, None])
        self.assertEqual([r["year_built"] for r in desc["rows"]], [2004, 2001, 1998, None, None])


class TestLiveApi(unittest.TestCase):

    def test_live_carries_the_year(self):
        use_records(self)
        import server
        cfg = yaml.safe_load((REPO / "config.yaml.example").read_text())
        cfg["data"]["db_file"] = ":memory:"
        cfg["watchlist"] = []
        app = server.get_app(cfg, os.devnull)
        get_live = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/live")
        base = {"flight": "DEMO1 ", "lat": 40.0, "lon": -90.0, "alt_baro": 12000, "gs": 300}
        feed = {"now": 0, "aircraft": [dict(base, hex="a00001", year="2001"), dict(base, hex="4ca001", year=2004),
                                       dict(base, hex="4ca002"), dict(base, hex=PIA_HEX.lower(), year="2004")]}
        resp = mock.Mock(status_code=200, headers={"Content-Type": "application/json"})
        resp.text = json.dumps(feed)
        resp.json = lambda: feed
        resp.raise_for_status = lambda: None
        with mock.patch.object(server.req, "get", return_value=resp):
            out = get_live()
        self.assertEqual({a["icao"]: a["year_built"] for a in out["aircraft"]},
                         {"A00001": 1998, "4CA001": 2004, "4CA002": None, PIA_HEX: None})


if __name__ == "__main__":
    unittest.main(verbosity=2)
