"""Privacy ICAO Addresses: the N-number formula, pia.py's lookup, the generator
(scripts/gen_pia.py) on a small made-up registry, and the is_pia flag on the API."""
import csv
import io
import json
import os
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")

import pia  # noqa: E402

REPO = Path(__file__).resolve().parent
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("gen_pia", REPO / "scripts" / "gen_pia.py")
gen_pia = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen_pia)


class TestNNumberFormula(unittest.TestCase):
    def test_known_addresses(self):
        # Ends of the range and the first steps of the letter suffixes; the
        # generator also checks the formula against every registered aircraft.
        for n, code in [("N1", 0xA00001), ("1A", 0xA00002), ("N1AA", 0xA00003), ("N1AB", 0xA00004),
                        ("N1Z", 0xA00241), ("N10", 0xA0025A), ("N487UA", 0xA6045D),
                        ("N9999Z", 0xADF7BD), ("N99999", 0xADF7C7), ("n100kd", gen_pia.n_number_to_icao("100KD"))]:
            with self.subTest(n=n):
                self.assertEqual(gen_pia.n_number_to_icao(n), code)

    def test_not_an_n_number(self):
        for n in ["", None, "N", "N0", "N01", "N123456", "N1I", "N1O", "N1ABC", "N1A2", "N12-4", "N99999Z"]:
            with self.subTest(n=n):
                self.assertIsNone(gen_pia.n_number_to_icao(n))


class TestLookup(unittest.TestCase):
    def test_ranges_are_sorted_disjoint_and_in_the_us_block(self):
        self.assertEqual(len(pia._STARTS), len(pia._ENDS))
        for a, b in zip(pia._STARTS, pia._ENDS):
            self.assertLessEqual(a, b)
        for b, a2 in zip(pia._ENDS, pia._STARTS[1:]):
            self.assertLess(b + 1, a2)          # disjoint and not touching: one range per run
        self.assertGreaterEqual(pia._STARTS[0], gen_pia.FIRST)
        self.assertLessEqual(pia._ENDS[-1], gen_pia.LAST)
        total = sum(b - a + 1 for a, b in zip(pia._STARTS, pia._ENDS))
        self.assertGreater(total, 40_000)
        self.assertRegex(pia.SOURCE_DATE, r"^\d{4}-\d{2}-\d{2}$")

    def test_is_pia(self):
        first, last = pia._STARTS[0], pia._ENDS[-1]
        self.assertTrue(pia.is_pia(f"{first:06X}"))
        self.assertTrue(pia.is_pia(f"{first:06x}"))
        self.assertTrue(pia.is_pia(f" {last:06X} "))
        self.assertFalse(pia.is_pia(f"{first - 1:06X}"))
        self.assertFalse(pia.is_pia(f"{last + 1:06X}"))
        # A gap between two ranges.
        self.assertFalse(pia.is_pia(f"{pia._ENDS[0] + 1:06X}"))

    def test_not_an_address(self):
        first = f"{pia._STARTS[0]:06X}"
        for value in [None, 5, "", "~" + first, first[:3] + "_" + first[4:], "+" + first[1:],
                      first + "0", "GGGGGG", "A0 599"]:
            with self.subTest(value=value):
                self.assertFalse(pia.is_pia(value))


def _registry(master_rows, reserved_rows, when=(2026, 12, 3, 23, 0, 0)):
    """A made-up ReleasableAircraft.zip: the real files' header names, a BOM, padded fields."""
    def table(header, rows):
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\r\n")
        w.writerow(header)
        for row in rows:
            w.writerow([f"{v:<10}" for v in row])
        return "﻿" + out.getvalue()
    tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
    path = os.path.join(tmp, "ReleasableAircraft.zip")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(zipfile.ZipInfo("MASTER.txt", when),
                    table(["N-NUMBER", "NAME", "MODE S CODE HEX", ""], master_rows))
        zf.writestr(zipfile.ZipInfo("RESERVED.txt", when),
                    table(["N-NUMBER", "REGISTRANT", ""], reserved_rows))
    return path


def _hex(n):
    return f"{gen_pia.n_number_to_icao(n):06X}"


class TestGenerator(unittest.TestCase):
    def build(self, master, reserved):
        return gen_pia.privacy_addresses(_registry(master, reserved), min_registered=1, min_reserved=1)

    def test_held_by_the_program_office_only_and_never_a_registered_address(self):
        master = [["1AB", "OWNER A", _hex("1AB"), ""], ["200", "OWNER B", _hex("200"), ""]]
        reserved = [["1AA", "SBS PRGM OFC", ""], ["1AC", "SBS PRGM OFC", ""], ["1AD", "SBS PROGRAM OFFICE", ""],
                    ["1AE", "sbs prgm ofc", ""],
                    ["200", "SBS PRGM OFC", ""],                      # registered → left out
                    ["300", "SOMEONE ELSE", ""],                      # not the program office
                    ["0BAD", "SBS PRGM OFC", ""]]                     # not an N-number
        addresses, built = self.build(master, reserved)
        self.assertEqual(addresses, sorted(int(_hex(n), 16) for n in ["1AA", "1AC", "1AD", "1AE"]))
        self.assertEqual(built, "2026-12-03")

    def test_a_formula_mismatch_writes_nothing(self):
        master = [["1AB", "OWNER A", _hex("1AC"), ""]]
        with self.assertRaises(SystemExit) as cm:
            self.build(master, [["1AA", "SBS PRGM OFC", ""]])
        self.assertIn("formula", str(cm.exception))

    def test_too_few_rows_writes_nothing(self):
        path = _registry([["1AB", "OWNER A", _hex("1AB"), ""]], [["1AA", "SBS PRGM OFC", ""]])
        with self.assertRaises(SystemExit):
            gen_pia.privacy_addresses(path, min_registered=2, min_reserved=1)
        with self.assertRaises(SystemExit):
            gen_pia.privacy_addresses(path, min_registered=1, min_reserved=2)

    def test_render_runs_and_is_deterministic(self):
        codes = [0xA00003, 0xA00004, 0xA00005, 0xA00010, 0xA00012, 0xA00013]
        text = gen_pia.render(codes, "2026-12-03")
        self.assertEqual(text, gen_pia.render(list(codes), "2026-12-03"))
        self.assertIn("A00003-A00005 A00010 A00012-A00013", text)
        ns = {}
        exec(compile(text, "pia_rendered.py", "exec"), ns)
        for code in range(0xA00001, 0xA00016):
            self.assertEqual(ns["is_pia"](f"{code:06X}"), code in codes, f"{code:06X}")
        self.assertEqual(ns["SOURCE_DATE"], "2026-12-03")

    def test_committed_file_is_what_the_generator_writes(self):
        # Same header, footer and range layout as a fresh render of its own addresses.
        addresses = [c for a, b in zip(pia._STARTS, pia._ENDS) for c in range(a, b + 1)]
        self.assertEqual((REPO / "pia.py").read_text(), gen_pia.render(addresses, pia.SOURCE_DATE))


class TestApiFlag(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server
        cfg = yaml.safe_load((REPO / "config.yaml.example").read_text())
        cfg["data"]["db_file"] = ":memory:"
        cfg["watchlist"] = []
        app = server.get_app(cfg, os.devnull)
        cls.get_live = staticmethod(next(r.endpoint for r in app.routes
                                         if getattr(r, "path", "") == "/api/live"))

    def test_annotate(self):
        listed = f"{pia._STARTS[0]:06X}"
        a = self.server._annotate_pia
        self.assertTrue(a({"icao": listed})["is_pia"])
        self.assertTrue(a({"icao": listed.lower()})["is_pia"])
        self.assertFalse(a({"icao": "A00001"})["is_pia"])
        self.assertFalse(a({})["is_pia"])
        self.assertTrue(a({"icao": "A00001"}, 4)["is_pia"])        # dbFlags bit 2 = PIA
        self.assertTrue(a({"icao": "A00001"}, 4 | 8)["is_pia"])
        self.assertFalse(a({"icao": "A00001"}, 8)["is_pia"])       # LADD alone
        self.assertFalse(a({"icao": "A00001"}, 1)["is_pia"])       # military alone
        self.assertFalse(a({"icao": "A00001"}, "4")["is_pia"])
        self.assertFalse(a({"icao": "A00001"}, True)["is_pia"])

    def test_live(self):
        listed = f"{pia._STARTS[0]:06x}"
        base = {"flight": "DEMO1 ", "lat": 40.0, "lon": -90.0, "alt_baro": 12000, "gs": 300}
        feed = {"now": 0, "aircraft": [dict(base, hex=listed), dict(base, hex="a00001"),
                                       dict(base, hex="a00002", dbFlags=4), dict(base, hex="a00003", dbFlags=8)]}
        resp = mock.Mock(status_code=200, headers={"Content-Type": "application/json"})
        resp.text = json.dumps(feed)
        resp.json = lambda: feed
        resp.raise_for_status = lambda: None
        with mock.patch.object(self.server.req, "get", return_value=resp):
            out = self.get_live()
        flags = {a["icao"]: a["is_pia"] for a in out["aircraft"]}
        self.assertEqual(flags, {listed.upper(): True, "A00001": False, "A00002": True, "A00003": False})

    def test_every_row_annotator_also_marks_pia(self):
        # The list, search and aircraft-page endpoints annotate rows with
        # _annotate_military; each of those rows gets is_pia right after.
        lines = (REPO / "server.py").read_text().splitlines()
        sites = [i for i, line in enumerate(lines) if re.match(r"\s*_annotate_military\(\w+\)$", line)]
        self.assertGreaterEqual(len(sites), 4)
        for i in sites:
            var = re.search(r"\((\w+)\)", lines[i]).group(1)
            self.assertEqual(lines[i + 1].strip(), f"_annotate_pia({var})", f"server.py:{i + 2}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
