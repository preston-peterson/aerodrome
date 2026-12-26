"""The release gate that keeps the lists built from the FAA registry recent
(scripts/check_faa_data.py), and its one-download refresh."""
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("check_faa_data", REPO / "scripts" / "check_faa_data.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

TODAY = date(2027, 3, 31)


class TestGate(unittest.TestCase):

    def tree(self, **ages):
        root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        for name in gate.LISTS:
            built = TODAY - timedelta(days=ages.get(name.split(".")[0], 5))
            word = " file" if name == "pia.py" else ""
            (root / name).write_text(f'"""Made up."""\n# Built from the registry{word} of {built}: 3 aircraft.\n1,,\n')
        return root

    def problems(self, root):
        with contextlib.redirect_stdout(io.StringIO()):
            return gate.problems(root, TODAY)

    def test_recent_lists_pass_up_to_the_limit(self):
        self.assertEqual(self.problems(self.tree()), [])
        self.assertEqual(self.problems(self.tree(faa_types=gate.MAX_AGE, pia=0)), [])

    def test_one_old_list_stops_it_and_is_named(self):
        for name in gate.LISTS:
            with self.subTest(name=name):
                found = self.problems(self.tree(**{name.split(".")[0]: gate.MAX_AGE + 1}))
                self.assertEqual(len(found), 1)
                self.assertIn(f"{name}: built from the registry of 2027-02-28, 31 days ago", found[0])

    def test_a_missing_or_undated_list_stops_it(self):
        root = self.tree()
        (root / "pia.py").unlink()
        (root / "faa_years.csv").write_text("1,,\n")
        self.assertEqual([p.split(":")[0] for p in self.problems(root)], ["faa_years.csv", "pia.py"])

    def test_the_real_lists_carry_a_date_it_can_read(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.problems(REPO, date(2026, 1, 1)), [])

    def test_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(gate, "date", wraps=date) as d:
            d.today.return_value = TODAY
            d.fromisoformat = date.fromisoformat
            self.assertEqual(gate.main([str(self.tree())]), 0)
            self.assertEqual(gate.main([str(self.tree(pia=99))]), 1)
            self.assertEqual(gate.main(["--bogus"]), 2)
        self.assertIn("--refresh", out.getvalue())

    def test_refresh_downloads_once_and_rebuilds_all_three(self):
        import sys
        gens = {n: mock.Mock(**{"main.return_value": 0}) for n in ("gen_pia", "gen_faa_years", "gen_faa_types")}
        gens["gen_faa_years"].download.return_value = "made-up.zip"
        gens["gen_faa_types"].DOC_PATH = REPO / "VERSION"
        with mock.patch.dict(sys.modules, gens), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(["--refresh"]), 0)
        self.assertEqual(gens["gen_faa_years"].download.call_count, 1)
        for name, gen in gens.items():
            with self.subTest(name=name):
                gen.main.assert_called_once_with(["--zip", "made-up.zip"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
