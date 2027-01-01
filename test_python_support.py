"""python_support.py: the oldest Python Aerodrome runs on, and the updater's refusal of a
release that needs a newer one."""
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

import python_support as ps
import updater

REPO = Path(__file__).resolve().parent


class TestPythonSupport(unittest.TestCase):

    def release(self, text=None):
        root = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        if text is not None:
            (root / "python_support.py").write_text(text)
        return root

    def test_the_minimum_is_read_without_running_the_release(self):
        self.assertEqual(updater.release_minimum_python(REPO), ps.MINIMUM)
        self.assertEqual(updater.release_minimum_python(self.release('raise SystemExit("ran")\nMINIMUM = (3, 12)   # new\n')), (3, 12))
        for text in (None, "", "MINIMUM = None\n", "# MINIMUM = (3, 99)\n"):
            self.assertIsNone(updater.release_minimum_python(self.release(text)))

    def test_status(self):
        s = ps.status(date(2026, 10, 31), (3, 10))
        self.assertEqual((s["version"], s["support_ends"], s["support_ended"]), ("3.10", "2026-10-31", False))
        self.assertTrue(ps.status(date(2026, 11, 1), (3, 10))["support_ended"])
        self.assertTrue(s["too_old_for_next"])
        self.assertFalse(ps.status(date(2027, 1, 1), (3, 11))["too_old_for_next"])
        unknown = ps.status(date(2027, 1, 1), (3, 99))
        self.assertEqual((unknown["support_ends"], unknown["support_ended"], unknown["too_old_for_next"]), (None, False, False))

    def test_every_supported_python_has_an_end_date(self):
        for minor in range(ps.MINIMUM[1], 15):
            self.assertIn((3, minor), ps.SUPPORT_ENDS)

    def test_the_updater_refuses_a_release_this_python_cant_run(self):
        new = self.release("MINIMUM = (3, 11)\n")
        with self.assertRaises(updater.ApplyError) as e:
            updater.check_python(new, "9.9.9", running=(3, 10))
        self.assertEqual((e.exception.code, e.exception.http_status), ("python_too_old", 409))
        self.assertIn("Aerodrome 9.9.9 needs Python 3.11 or newer, and this computer runs it on Python 3.10", e.exception.message)
        updater.check_python(new, "9.9.9", running=(3, 11))
        updater.check_python(self.release(), "9.9.9", running=(3, 10))        # says nothing: as before


if __name__ == "__main__":
    unittest.main(verbosity=2)
