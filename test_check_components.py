"""The release gate that keeps Aerodrome's packages and bundled Leaflet checked for known
security problems (scripts/check_components.py). Nothing here uses the network."""
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("check_components", REPO / "scripts" / "check_components.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

TODAY = date(2027, 3, 31)


def vuln(vid, name, fixed, aliases=(), **kw):
    events = [{"introduced": "0"}] + ([{"fixed": fixed}] if fixed else [])
    return dict({"id": vid, "aliases": list(aliases), "summary": "Made up",
                 "affected": [{"package": {"name": name}, "ranges": [{"type": "ECOSYSTEM", "events": events}]}]}, **kw)


class _Tree(unittest.TestCase):

    def tree(self, lines="alpha>=1.2\nbeta-kit>=0.5\n", leaflet="1.9.4", checked=None, python="(3, 10)"):
        root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        (root / "static/leaflet").mkdir(parents=True)
        (root / "static/leaflet/leaflet.js").write_text(f"/* @preserve\n * Leaflet {leaflet}, a JS library */\n")
        (root / "python_support.py").write_text(f"MINIMUM = {python}\n")
        text = "# Version: 1.0.0\n" + lines
        if checked:
            text += f"# Checked for known security problems on {checked}, list {gate.digest(gate.minimums(text), leaflet)}.\n"
        (root / "requirements.txt").write_text(text)
        return root


class TestGate(_Tree):

    def problems(self, root):
        with contextlib.redirect_stdout(io.StringIO()):
            return gate.problems(root, TODAY)

    def test_a_recent_check_passes_up_to_the_limit(self):
        self.assertEqual(self.problems(self.tree(checked="2027-03-31")), [])
        self.assertEqual(self.problems(self.tree(checked="2027-03-01")), [])

    def test_an_old_or_missing_check_stops_it(self):
        self.assertIn("2027-02-28, 31 days ago", self.problems(self.tree(checked="2027-02-28"))[0])
        self.assertIn("doesn't say when", self.problems(self.tree())[0])

    def test_a_change_since_the_check_stops_it(self):
        for change in (("alpha>=1.2", "alpha>=1.1"), ("beta-kit>=0.5\n", "beta-kit>=0.5\ngamma>=3\n"), ("beta-kit>=0.5\n", "")):
            with self.subTest(change=change):
                root = self.tree(checked="2027-03-31")
                p = root / "requirements.txt"
                p.write_text(p.read_text().replace(*change))
                self.assertIn("changed since they were checked", self.problems(root)[0])
        root = self.tree(checked="2027-03-31")
        (root / "static/leaflet/leaflet.js").write_text("/* Leaflet 1.9.5 */")
        self.assertIn("changed since they were checked", self.problems(root)[0])

    def test_a_line_without_a_minimum_stops_it(self):
        for line in ("alpha", "alpha==1.2", "alpha>=1.2,<2"):
            with self.subTest(line=line):
                self.assertIn(repr(line), self.problems(self.tree(line + "\n"))[0])

    def test_the_real_list_was_checked_as_it_stands(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.problems(REPO, date(2026, 1, 1)), [])

    def test_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(gate, "date", wraps=date) as d:
            d.today.return_value = TODAY
            d.fromisoformat = date.fromisoformat
            self.assertEqual(gate.main([str(self.tree(checked="2027-03-30"))]), 0)
            self.assertEqual(gate.main([str(self.tree(checked="2026-03-30"))]), 1)
            self.assertEqual(gate.main(["--bogus"]), 2)
        self.assertIn("--refresh", out.getvalue())


class TestRefresh(_Tree):

    def refresh(self, root, known=(), indirect=(), needs=None):
        """known: {(package, version or None): [vulns]}"""
        known = dict(known)
        asked = []

        def fetch(url, body=None):
            if "osv.dev" in url:
                asked.append(body)
                return {"vulns": known.get((body["package"]["name"], body.get("version")), [])}
            if "npmjs" in url:
                return {"version": "1.9.4"}
            return {"info": {"version": "9.9", "requires_python": (needs or {}).get(url.split("/pypi/")[1].split("/")[0])}}
        out = io.StringIO()
        with mock.patch.object(gate, "_fetch", fetch), mock.patch.object(gate, "pulled_in", lambda names: list(indirect)), \
                contextlib.redirect_stdout(out):
            rc = gate.refresh(root, TODAY)
        return rc, out.getvalue(), asked

    def test_nothing_known_writes_the_date_and_replaces_the_old_one(self):
        root = self.tree(checked="2026-01-01")
        before = (root / "requirements.txt").read_text()
        rc, out, asked = self.refresh(root)
        self.assertEqual(rc, 0, out)
        after = (root / "requirements.txt").read_text()
        self.assertEqual(after, before.replace("2026-01-01", "2027-03-31"))
        self.assertEqual(self.refresh(self.tree())[0], 0)
        # Only names and versions leave this computer.
        self.assertEqual(asked, [{"package": {"name": "alpha", "ecosystem": "PyPI"}, "version": "1.2"},
                                 {"package": {"name": "beta-kit", "ecosystem": "PyPI"}, "version": "0.5"},
                                 {"package": {"name": "leaflet", "ecosystem": "npm"}, "version": "1.9.4"}])

    def test_a_known_problem_names_the_line_to_write_and_dates_nothing(self):
        root = self.tree()
        before = (root / "requirements.txt").read_text()
        rc, out, _ = self.refresh(root, {("alpha", "1.2"): [vuln("GHSA-a", "alpha", "1.9.1"), vuln("GHSA-b", "alpha", "1.10.0"),
                                                            vuln("PYSEC-1", "alpha", "1.9.1", aliases=["GHSA-a"])]})
        self.assertEqual(rc, 1)
        self.assertIn("alpha: needs the line alpha>=1.10.0", out)      # 1.10 is newer than 1.9
        self.assertNotIn("PYSEC-1", out)                                # the same one under another id
        self.assertEqual((root / "requirements.txt").read_text(), before)

    def test_a_package_others_pull_in_needs_a_line_once_it_ever_had_a_problem(self):
        rc, out, _ = self.refresh(self.tree(), {("deep", None): [vuln("GHSA-d", "deep", "0.16.0")]}, indirect=["calm", "deep"])
        self.assertEqual(rc, 1)
        self.assertIn("deep: needs the line deep>=0.16.0", out)
        self.assertNotIn("calm", out)

    def test_no_fix_yet_and_withdrawn(self):
        rc, out, _ = self.refresh(self.tree(), {("alpha", "1.2"): [vuln("GHSA-a", "alpha", None)]})
        self.assertEqual(rc, 1)
        self.assertIn("alpha 1.2: no fixed version yet", out)
        self.assertEqual(self.refresh(self.tree(), {("alpha", "1.2"): [vuln("GHSA-a", "alpha", "2", withdrawn="2027-01-01")]})[0], 0)

    def test_a_minimum_that_leaves_out_a_supported_python_is_refused(self):
        rc, out, _ = self.refresh(self.tree(), needs={"alpha": ">=3.11"})
        self.assertEqual(rc, 1)
        self.assertIn("alpha 1.2 needs Python 3.11, and Aerodrome still supports 3.10", out)
        self.assertEqual(self.refresh(self.tree(python="(3, 11)"), needs={"alpha": ">=3.11"})[0], 0)

    def test_leaflet_is_checked_too(self):
        rc, out, _ = self.refresh(self.tree(), {("leaflet", "1.9.4"): [vuln("GHSA-l", "leaflet", "1.9.5")]})
        self.assertEqual(rc, 1)
        self.assertIn("leaflet>=1.9.5", out)

    def test_what_the_installed_packages_pull_in(self):
        needs = {"alpha": ["beta-kit>=1", "Gamma_X; python_version < '3.11'", "docs-only; extra == 'docs'"], "beta-kit": None,
                 "gamma-x": ["alpha"]}
        with mock.patch("importlib.metadata.requires", lambda n: needs[n]):
            self.assertEqual(gate.pulled_in(["alpha", "beta-kit"]), ["gamma-x"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
