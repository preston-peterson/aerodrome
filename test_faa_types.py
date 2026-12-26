"""v3.4.211: a US plane's type from the FAA registry when the receiver's lookup names
another plane or none. faa_types.py's rule, the generator (scripts/gen_faa_types.py) on
made-up models and a small made-up registry, the collector's write, the one-time fix of
planes already seen, and the types on /api/live, /api/military, the watchlist and Search."""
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

import collector  # noqa: E402
import faa_types  # noqa: E402
import pia  # noqa: E402
from schema_migrations import CURRENT_SCHEMA_VERSION  # noqa: E402
from search import detail_for_aircraft, execute_search, parse_query  # noqa: E402
from test_collector_state import _PollCase  # noqa: E402
from test_pia import _hex  # noqa: E402

REPO = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("gen_faa_types", REPO / "scripts" / "gen_faa_types.py")
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

PIA_HEX = f"{pia._STARTS[0]:06X}"
# Made-up registrations: address → type code.
TYPES = {0xA00001: "RV12", 0xA00005: "LJ45", 0xA00006: "C172", 0xA00010: "C172", pia._STARTS[0]: "C172"}
NAMES = {"RV12": "VAN'S RV-12", "LJ45": "LEARJET 45", "C172": "CESSNA 172 Skyhawk"}
JET = {"t": "GLF4", "desc": "GULFSTREAM G-4"}
BASE = {"flight": "DEMO1 ", "lat": 40.0, "lon": -90.0, "alt_baro": 4000, "gs": 110}


def use_types(case, types=TYPES, built="2026-12-07"):
    """Point faa_types at a made-up faa_types.csv for the rest of the test."""
    path = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))) / "faa_types.csv"
    path.write_text(gen.render(types, {c: NAMES[c] for c in set(types.values())}, built), encoding="utf-8")
    p = mock.patch.object(faa_types, "DATA_PATH", path)
    p.start()
    case.addCleanup(p.stop)
    faa_types._data = None
    case.addCleanup(setattr, faa_types, "_data", None)
    faa_types._doubt.clear()
    case.addCleanup(faa_types._doubt.clear)
    return path


class TestCorrect(unittest.TestCase):

    def setUp(self):
        use_types(self)

    def test_another_plane_becomes_the_faas(self):
        for hx in ("A00001", "a00001"):
            self.assertEqual(faa_types.correct(hx, "GLF4", "GULFSTREAM G-4"), ("RV12", "VAN'S RV-12"))

    def test_no_type_is_filled_in(self):
        self.assertEqual(faa_types.correct("A00010", ""), ("C172", "CESSNA 172 Skyhawk"))
        self.assertEqual(faa_types.correct("A00010", None, None), ("C172", "CESSNA 172 Skyhawk"))

    def test_the_same_type_keeps_the_receivers_wording(self):
        self.assertEqual(faa_types.correct("A00006", "C172", "CESSNA 172S"), ("C172", "CESSNA 172S"))
        self.assertEqual(faa_types.correct("A00006", "C172", ""), ("C172", "CESSNA 172 Skyhawk"))

    def test_a_variant_the_faa_name_also_covers_is_kept(self):
        self.assertEqual(faa_types.correct("A00005", "LJ75", "LEARJET 75"), ("LJ75", "LEARJET 75"))

    def test_only_us_planes_in_the_registry(self):
        for hx in ("4CA001", "A00002", "AE0001", "~A00001", "", None, "junk"):
            with self.subTest(hx=hx):
                self.assertEqual(faa_types.correct(hx, "GLF4", "G-4"), ("GLF4", "G-4"))
                self.assertEqual(faa_types.correct(hx, "", ""), ("", ""))

    def test_never_a_privacy_address(self):
        self.assertIsNone(faa_types.faa_type(PIA_HEX))
        self.assertEqual(faa_types.correct(PIA_HEX, "GLF4", "G-4"), ("GLF4", "G-4"))

    def test_a_plane_built_after_the_registry_copy_keeps_the_receivers(self):
        self.assertEqual(faa_types.correct("A00001", "GLF4", "G-4", "2027")[0], "GLF4")
        for year in (2026, "2025", "junk", None):
            with self.subTest(year=year):
                self.assertEqual(faa_types.correct("A00001", "GLF4", "G-4", year)[0], "RV12")

    def test_a_missing_or_broken_file_leaves_the_receivers(self):
        folder = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        (folder / "broken.csv").write_text("=C172,,CESSNA 172\n1,0\n2,7\n")
        for name in ("absent.csv", "broken.csv"):
            faa_types._data = None
            with self.subTest(name=name), mock.patch.object(faa_types, "DATA_PATH", folder / name), \
                    self.assertLogs("adsb.faa_types", "WARNING"):
                self.assertEqual(faa_types.correct("A00001", "GLF4", "G-4"), ("GLF4", "G-4"))


class TestFlight(unittest.TestCase):
    """When it flies as the FAA's type can't, the FAA's copy is the one that's behind."""

    def setUp(self):
        use_types(self)

    def fly(self, *polls, feed="GLF4", hx="A00001"):
        return [faa_types.observe(hx, feed, kt, ft, collector._engine_class) for kt, ft in polls]

    def test_jet_speed_or_height_leaves_it_to_the_receiver(self):
        for poll in ((470, 24000), (250, 43000)):
            faa_types._doubt.clear()
            with self.subTest(poll=poll), self.assertLogs("adsb.faa_types", "INFO"):
                settled = self.fly(*[poll] * (faa_types.DOUBT_POLLS + 2))
                self.assertEqual(settled.index(True), faa_types.DOUBT_POLLS - 1)
                self.assertEqual(settled.count(True), 1)
                self.assertEqual(faa_types.correct("A00001", "GLF4", "G-4"), ("GLF4", "G-4"))

    def test_a_few_bad_readings_dont(self):
        self.fly(*[(470, 24000)] * (faa_types.DOUBT_POLLS - 1), (110, 3000), *[(470, 24000)] * (faa_types.DOUBT_POLLS - 1))
        self.assertEqual(faa_types.correct("A00001", "GLF4")[0], "RV12")

    def test_flying_like_the_faas_type_says_nothing(self):
        self.assertFalse(any(self.fly(*[(120, 5000), (None, None)] * 20)))
        self.assertEqual(faa_types._doubt, {})

    def test_what_neither_type_flies_says_nothing(self):
        self.assertFalse(any(self.fly(*[(900, 5000)] * 20, feed="P28A")))
        self.assertEqual(faa_types.correct("A00001", "P28A")[0], "RV12")


@unittest.skipUnless(gen.DOC_PATH.exists(), "local DOC 8643 cache not here")
class TestGenerator(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.doc = gen.index(gen.load_doc8643())

    def test_models(self):
        jet, prop, turboprop, heli = ("5", "2"), ("1", "1"), ("2", "1"), ("3", "1")
        for maker, model, engine, want in (
                ("VANS AIRCRAFT INC", "RV-12IS", prop, "RV12"), ("CESSNA", "172R", prop, "C172"),
                ("CESSNA", "172RG", prop, "C72R"), ("CESSNA", "182T", prop, "C182"),
                ("PIPER", "PA-28-181", prop, "P28A"), ("PIPER", "PA-28R-201", prop, "P28R"),
                ("ROBINSON HELICOPTER COMPANY", "R44 II", ("1", "1"), "R44"),
                ("BOEING", "737-823", jet, "B738"), ("BOEING", "737-8", jet, "B38M"), ("AIRBUS", "A321-271N", jet, "A21N"),
                ("EMBRAER S A", "ERJ 170-200 LR", jet, "E75L"), ("BOMBARDIER INC", "CL-600-2B16", jet, "CL60"),
                ("CESSNA", "680A", jet, "C68A"), ("PILATUS AIRCRAFT LTD", "PC-12/47E", turboprop, "PC12")):
            with self.subTest(model=model):
                self.assertEqual(gen.type_for(maker, model, *engine, self.doc)[0], want)

    def test_left_out_when_unsure(self):
        for maker, model, engine in (("SMITH JOHN", "RAVEN SPECIAL", ("1", "1")),        # a home-built of its own
                                     ("CESSNA", "172R", ("5", "2")),                      # not a twin jet
                                     ("CESSNA", "9999", ("1", "1")), ("", "", ("", ""))):
            with self.subTest(model=model):
                self.assertEqual(gen.type_for(maker, model, *engine, self.doc), (None, None))

    def registry(self, master, models):
        """A made-up ReleasableAircraft.zip with the real files' column names, a BOM, padded fields."""
        def table(head, rows):
            out = io.StringIO()
            w = csv.writer(out, lineterminator="\r\n")
            w.writerow(head)
            for row in rows:
                w.writerow([f"{v:<10}" for v in row])
            return "\ufeff" + out.getvalue()
        path = os.path.join(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")), "ReleasableAircraft.zip")
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(zipfile.ZipInfo("MASTER.txt", (2026, 12, 3, 23, 0, 0)),
                        table(["N-NUMBER", "MFR MDL CODE", "NAME", "MODE S CODE HEX", ""], master))
            zf.writestr(zipfile.ZipInfo("ACFTREF.txt", (2026, 12, 3, 23, 0, 0)),
                        table(["CODE", "MFR", "MODEL", "TYPE-ENG", "NO-ENG", ""], models))
        return path

    MODELS = [["1", "VANS AIRCRAFT INC", "RV-12IS", "1", "01", ""], ["2", "CESSNA", "172S", "1", "01", ""],
              ["3", "SMITH JOHN", "RAVEN SPECIAL", "1", "01", ""]]
    MASTER = [["1", "1", "OWNER A", _hex("1"), ""], ["1A", "2", "OWNER B", _hex("1A"), ""],
              ["1B", "3", "OWNER C", _hex("1B"), ""], ["1C", "2", "OWNER D", "", ""], ["1D", "9", "OWNER E", _hex("1D"), ""]]

    def test_registry_to_file_and_back(self):
        aircraft, names, seen, built = gen.read_registry(self.registry(self.MASTER, self.MODELS), self.doc, min_rows=1)
        self.assertEqual(built, "2026-12-03")
        self.assertEqual(aircraft, {int(_hex("1"), 16): "RV12", int(_hex("1A"), 16): "C172"})
        text = gen.render(aircraft, names, built)
        self.assertEqual(text, gen.render(dict(reversed(list(aircraft.items()))), names, built))
        self.assertNotIn("OWNER", text)
        path = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))) / "faa_types.csv"
        path.write_text(text, encoding="utf-8")
        self.addCleanup(setattr, faa_types, "_data", None)
        faa_types._data = None
        with mock.patch.object(faa_types, "DATA_PATH", path):
            self.assertEqual(faa_types.correct(_hex("1"), "GLF4", "G-4"), ("RV12", "VAN'S RV-12"))
            self.assertIn("2026-12-03", faa_types.source())

    def test_a_formula_mismatch_or_too_few_rows_writes_nothing(self):
        with self.assertRaises(SystemExit) as cm:
            gen.read_registry(self.registry([["1", "1", "A", _hex("1A"), ""]], self.MODELS), self.doc, min_rows=1)
        self.assertIn("formula", str(cm.exception))
        with self.assertRaises(SystemExit):
            gen.read_registry(self.registry(self.MASTER, self.MODELS), self.doc, min_rows=50)

    def test_check_mode(self):
        out = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))) / "faa_types.csv"
        with mock.patch.object(gen, "read_registry", return_value=(TYPES, NAMES, {}, "2026-12-07")):
            args = ["--zip", "made-up.zip", "--out", str(out)]
            self.assertEqual([gen.main(args + ["--check"]), gen.main(args), gen.main(args + ["--check"])], [1, 0, 0])


class TestCommittedFile(unittest.TestCase):

    def test_well_formed(self):
        text = (REPO / "faa_types.csv").read_text(encoding="utf-8")
        types = [line for line in text.splitlines() if line.startswith("=")]
        planes = [line for line in text.splitlines() if line[:1] not in "=#"]
        self.assertTrue(all(re.fullmatch(r"=[A-Z0-9]{2,4},([A-Z0-9]{2,4}( [A-Z0-9]{2,4})*)?,[^,]{4,60}", t) for t in types),
                        [t for t in types if not re.fullmatch(r"=[A-Z0-9]{2,4},[A-Z0-9 ]*,[^,]{4,60}", t)])
        self.assertTrue(all(re.fullmatch(r"\d*,\d*", p) for p in planes))
        self.assertGreater(len(planes), 200_000)
        addrs, kinds, loaded, source = faa_types._load()
        self.assertEqual((len(addrs), len(loaded)), (len(planes), len(types)))
        self.assertTrue(all(a < b for a, b in zip(addrs, addrs[1:])))
        self.assertRegex(source, r"registry of \d{4}-\d\d-\d\d")

    def test_same_registry_as_the_build_years(self):
        built = [re.search(r"registry of (\d{4}-\d\d-\d\d)", (REPO / f).read_text(encoding="utf-8")).group(1)
                 for f in ("faa_types.csv", "faa_years.csv")]
        self.assertEqual(built[0], built[1])


class _TypesCase(_PollCase):

    def setUp(self):
        super().setUp()
        use_types(self)

    def q(self, sql, *args):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def seen(self, icao):
        return self.q("SELECT aircraft_type, aircraft_type_desc, category FROM seen_aircraft WHERE icao = ?", icao)[0]


class TestWritePath(_TypesCase):

    def test_the_corrected_type_is_stored(self):
        self.poll([dict(BASE, hex="a00001", **JET), dict(BASE, hex="a00010"), dict(BASE, hex="4ca001", **JET)])
        self.assertEqual(self.seen("A00001"), ("RV12", "VAN'S RV-12", "general_aviation"))
        self.assertEqual(self.seen("A00010"), ("C172", "CESSNA 172 Skyhawk", "general_aviation"))
        self.assertEqual(self.seen("4CA001")[:2], ("GLF4", "GULFSTREAM G-4"))
        self.assertEqual(dict(self.q("SELECT icao, aircraft_type FROM all_sightings")),
                         {"A00001": "RV12", "A00010": "C172", "4CA001": "GLF4"})

    def test_a_watched_model_matches_the_real_plane(self):
        self.cfg["watchlist"] = [{"model": "RV-12", "label": "Example"}]
        lookup = collector.build_watchlist_lookup(self.cfg)
        self.assertEqual(collector.match_watchlist(dict(BASE, hex="a00001", **JET), lookup), "Example")
        self.cfg["watchlist"][0]["model"] = "GLF4"
        lookup = collector.build_watchlist_lookup(self.cfg)
        self.assertFalse(collector.match_watchlist(dict(BASE, hex="a00001", **JET), lookup))

    def test_flying_like_a_jet_settles_it_and_a_restart_remembers(self):
        fast = dict(BASE, hex="a00001", alt_baro=41000, gs=470, **JET)
        for i in range(faa_types.DOUBT_POLLS):
            self.assertEqual(faa_types.correct("A00001", "GLF4")[0], "RV12")
            self.poll([dict(fast, lon=-90 + i / 10)])
        self.assertEqual(self.seen("A00001")[:2], ("GLF4", "GULFSTREAM G-4"))
        faa_types._doubt.clear()                               # a restart
        faa_types.start(self.db, sqlite3.connect)
        # The first start with this file runs the whole correction; the next one remembers.
        self.assertEqual(json.loads(self.q("SELECT value FROM _aerodrome_meta WHERE key = ?",
                                           faa_types.META_KEY)[0][0])["doubted"], ["A00001"])
        self.assertEqual(faa_types.correct("A00001", "GLF4")[0], "GLF4")

    def test_hexdbs_type_is_corrected_too(self):
        self.poll([dict(BASE, hex="a00001", t="C172")])
        collector._TYPE_CODE_CACHE["A00001"] = "GLF4"
        self.addCleanup(collector._TYPE_CODE_CACHE.clear)
        self.assertEqual(collector.type_and_desc({"hex": "a00001"}), ("RV12", "VAN'S RV-12"))


class TestHistory(_TypesCase):

    def setUp(self):
        super().setUp()
        conn = sqlite3.connect(self.db)
        now = int(time.time())
        for icao, code, desc, cat in (("A00001", "GLF4", "GULFSTREAM G-4", "general_aviation"),
                                      ("A00005", "LJ75", "LEARJET 75", "general_aviation"),
                                      ("A00006", "R44", "ROBINSON R-44", "helicopter"),
                                      ("A00010", None, None, "military"), ("4CA001", "GLF4", "G-4", "general_aviation"),
                                      (PIA_HEX, "GLF4", "G-4", "general_aviation")):
            conn.execute("INSERT INTO seen_aircraft (icao, first_seen_at, last_seen_at, sighting_count, aircraft_type, "
                         "aircraft_type_desc, category, fts_dirty) VALUES (?, ?, ?, 1, ?, ?, ?, 0)",
                         (icao, now - 60, now, code, desc, cat))
        conn.commit()
        conn.close()

    def dirty(self):
        return {r[0] for r in self.q("SELECT icao FROM seen_aircraft WHERE fts_dirty = 1")}

    def test_planes_already_seen_are_corrected_once(self):
        with self.assertLogs("adsb.faa_types", "INFO") as logs:
            faa_types.start(self.db, sqlite3.connect)
        self.assertIn("3 US-registered", logs.output[0])
        self.assertEqual(self.seen("A00001"), ("RV12", "VAN'S RV-12", "general_aviation"))
        self.assertEqual(self.seen("A00005")[0], "LJ75")
        self.assertEqual(self.seen("A00006"), ("C172", "CESSNA 172 Skyhawk", "general_aviation"))   # no longer a helicopter
        self.assertEqual(self.seen("A00010"), ("C172", "CESSNA 172 Skyhawk", "military"))
        self.assertEqual((self.seen("4CA001")[0], self.seen(PIA_HEX)[0]), ("GLF4", "GLF4"))
        self.assertEqual(self.dirty(), {"A00001", "A00006", "A00010"})
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        conn.execute("UPDATE seen_aircraft SET fts_dirty = 0")
        conn.execute("UPDATE seen_aircraft SET aircraft_type = 'GLF4' WHERE icao = 'A00001'")
        self.assertEqual(faa_types.refresh_history(conn), 0)                    # the same file: nothing to do
        conn.commit()
        use_types(self, {**TYPES, 0xA00001: "C172"}, built="2027-03-01")  # a newer registry
        self.assertEqual(faa_types.refresh_history(conn), 1)
        conn.commit()
        self.assertEqual(self.seen("A00001")[0], "C172")

    def test_the_page_and_search_show_it(self):
        faa_types.start(self.db, sqlite3.connect)
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        collector._flush_dirty_to_fts(conn)
        self.assertEqual(detail_for_aircraft(conn, "A00001")["aircraft_type_desc"], "VAN'S RV-12")
        self.assertEqual([r["icao"] for r in execute_search(conn, parse_query("RV12"))["rows"]], ["A00001"])
        self.assertNotIn("A00001", [r["icao"] for r in execute_search(conn, parse_query("GLF4"))["rows"]])

    def test_no_file_changes_nothing_and_never_raises(self):
        with mock.patch.object(faa_types, "source", return_value=""):
            faa_types.start(self.db, sqlite3.connect)
        with self.assertLogs("adsb.faa_types", "WARNING"):
            faa_types.start(self.db, mock.Mock(side_effect=sqlite3.OperationalError("locked")))
        self.assertEqual(self.seen("A00001")[0], "GLF4")

    def test_the_schema_is_unchanged(self):
        self.assertEqual(self.q("SELECT MAX(version) FROM schema_version")[0][0], CURRENT_SCHEMA_VERSION)


class TestApi(_TypesCase):

    def endpoint(self, path):
        import server
        app = server.get_app(self.cfg, os.devnull)
        return next(r.endpoint for r in app.routes if getattr(r, "path", "") == path)

    def test_live(self):
        import server
        feed = {"now": 0, "aircraft": [dict(BASE, hex="a00001", **JET), dict(BASE, hex="a00010"),
                                       dict(BASE, hex="4ca001", **JET)]}
        resp = mock.Mock(status_code=200, headers={"Content-Type": "application/json"}, text=json.dumps(feed))
        resp.json = lambda: feed
        get_live = self.endpoint("/api/live")
        with mock.patch.object(server.req, "get", return_value=resp):
            out = get_live()
        self.assertEqual({a["icao"]: (a["aircraft_type"], a["type_desc"]) for a in out["aircraft"]},
                         {"A00001": ("RV12", "VAN'S RV-12"), "A00010": ("C172", "CESSNA 172 Skyhawk"),
                          "4CA001": ("GLF4", "GULFSTREAM G-4")})

    def test_a_sighting_stored_before_the_fix(self):
        conn = sqlite3.connect(self.db)
        now = int(time.time())
        for table, label in (("military_sightings", "special_label"), ("watchlist_sightings", "watchlist_label")):
            conn.execute(f"INSERT INTO {table} (icao, callsign, aircraft_type, type_desc, seen_at, {label}) "
                         "VALUES ('A00001', 'DEMO1', 'GLF4', 'GULFSTREAM G-4', ?, 'Example')", (now,))
        conn.commit()
        conn.close()
        for path in ("/api/military", "/api/watchlist"):
            with self.subTest(path=path):
                latest = self.endpoint(path)()["aircraft"][0]["latest"]
                self.assertEqual((latest["aircraft_type"], latest["type_desc"]), ("RV12", "VAN'S RV-12"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
