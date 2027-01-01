"""The real pages in real Chromium, with every server answer scripted, so a
request can be made to hang, fail, or arrive late.

Usage: python3 -m unittest test_frontend_browser
(FRONTEND_ROOT=<dir holding templates/ and static/> points it at another copy).

Needs playwright and a Chromium from requirements-dev.txt; skipped without them,
and with AERODROME_SKIP_SLOW_TESTS=1. No server runs and nothing leaves the
machine: every request is answered here or refused.
"""
import copy
import glob
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(os.environ.get("FRONTEND_ROOT") or Path(__file__).resolve().parent)
BASE = "http://aerodrome.test"
HOLD = object()
PAGES = {"/": "index.html", "/board": "board.html", "/status": "status.html",
         "/updates": "updates.html", "/config": "config.html",
         "/performance": "performance.html"}


def _chrome():
    found = sorted(glob.glob(os.path.expanduser(
        "~/.cache/ms-playwright/chromium_headless_shell-*/"
        "chrome-headless-shell-linux64/chrome-headless-shell")))
    return found[-1] if found else None


def _aircraft(n):
    return {"aircraft": [
        {"icao": f"A{i:05d}", "callsign": f"DEMO{i}", "altitude": 12000, "speed": 300,
         "lat": 40.0 + i / 100, "lon": -90.0, "track": 90}
        for i in range(1, n + 1)],
        "receiver": {"lat": 40.0, "lon": -90.0, "distance_unit": "mi"},
        "last_updated": 1700000000}


def _status(**extra):
    ok = {"ok": True}
    answer = {"overall_ok": True, "severity": "ok", "failing": [], "version": "0.0.0",
              "update_available": False, "timestamp": 1700000000,
              "components": {"receiver": ok, "database": ok, "collector": ok,
                             "webserver": ok, "hexdb_resolver": ok},
              "system": {"load_average": {"15m": 0.1}, "cpu_cores": 4}}
    answer.update(extra)
    return answer


def _perf(table_sizes=None, size_bytes=2_800_000_000):
    """A /api/perf/diagnostics answer. Sizes are only in it when the run
    measured them (v3.4.171); the database is a 2.6 GB one, which is what the
    page's estimate of the cost is worked out from."""
    return {"ok": True, "generated_at": 1781539200, "aerodrome_version": "0.0.0",
            "sqlite_version": "3.46.1", "python_version": "3.12.0",
            "platform": {"system": "Linux", "machine": "x86_64", "processor": "x86_64",
                         "release": "6.6.0"},
            "storage": {"db_file": "/opt/aerodrome/data/history.db",
                        "size_bytes": size_bytes, "size_human": "2.6 GB"},
            "table_sizes": table_sizes,
            "tables": [{"name": "all_sightings", "rows": 1200, "count_ms": 4.0,
                        "size_bytes": 2_411_724 if table_sizes else None},
                       {"name": "seen_aircraft", "rows": 40, "count_ms": 0.4}],
            "indexes": [{"name": "idx_all_seen_icao", "table": "all_sightings"}],
            "queries": [], "hints": [], "pragmas": {}, "io_baseline": {},
            "include_legacy": False, "legacy_probes_skipped": 1}


class Site:
    """Answers everything the page asks for. `api` maps a path (or a path prefix
    ending in *) to a dict, a list, (status, text), or a function of the request
    returning one of those or HOLD."""

    def __init__(self, page):
        self.page = page
        self.api = {}
        self.calls = []
        self.held = []
        self.down = False
        self.finished = []
        page.route("**/*", self._route)

    def _answer_for(self, path):
        if path in self.api:
            return self.api[path]
        for key in sorted(self.api, key=len, reverse=True):
            if key.endswith("*") and path.startswith(key[:-1]):
                return self.api[key]
        return {"ok": True}

    def _route(self, route):
        req = route.request
        url = urlparse(req.url)
        if url.netloc != "aerodrome.test" or self.down:
            route.abort("connectionrefused")
            return
        path = url.path
        if path.startswith("/static/"):
            route.fulfill(path=str(ROOT / path.lstrip("/")))
        elif path.startswith("/api/"):
            self.calls.append((path, parse_qs(url.query)))
            answer = self._answer_for(path)
            if callable(answer):
                answer = answer(req)
            if answer is HOLD:
                self.held.append(route)
            else:
                self._fulfill(route, answer)
        elif path in PAGES or path.startswith(("/aircraft/", "/airport/")):
            name = PAGES.get(path) or ("airport.html" if path.startswith("/airport/") else "aircraft.html")
            # The server adds the time helpers to every page it sends.
            html = (ROOT / "templates" / name).read_text().replace(
                "</head>", '<script src="/static/timefmt.js"></script></head>', 1)
            route.fulfill(status=200, content_type="text/html", body=html)
        else:
            route.abort("connectionrefused")

    def _fulfill(self, route, answer):
        try:
            if isinstance(answer, tuple):
                route.fulfill(status=answer[0], content_type="text/html", body=answer[1])
            else:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(answer))
        except Exception:
            pass    # the page gave up on this request already

    def release(self, answer):
        """Answer every held request with `answer`, or a function of the request."""
        held, self.held = self.held, []
        for route in held:
            self._fulfill(route, answer(route.request) if callable(answer) else answer)

    def count(self, path):
        return sum(1 for p, _ in self.calls if p == path)


@unittest.skipIf(sync_playwright is None or _chrome() is None, "needs playwright and Chromium")
@unittest.skipIf(os.environ.get("AERODROME_SKIP_SLOW_TESTS") == "1", "slow")
class BrowserCase(unittest.TestCase):
    TIMEZONE = "America/Chicago"
    # Noon, so the board's 4 a.m. reload stays out of the way unless a test wants it.
    START = "2026-06-15T12:00:00-05:00"

    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(executable_path=_chrome())

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.context = self.browser.new_context(timezone_id=self.TIMEZONE, service_workers="block")
        self.page = self.context.new_page()
        self.page.set_default_timeout(15000)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.site = Site(self.page)
        self.page.clock.install(time=self.START)

    def tearDown(self):
        self.context.close()

    def open(self, path, settle=300):
        self.page.goto(BASE + path, wait_until="domcontentloaded")
        self.page.wait_for_timeout(settle)

    def advance(self, ms, step=1000):
        """Move the page's clock on, giving requests a moment after each step."""
        for _ in range(max(1, ms // step)):
            self.page.clock.run_for(step)
            self.page.wait_for_timeout(4)

    def text(self, selector):
        return self.page.inner_text(selector)


class TestBoardNeverLiesAboutBeingLive(BrowserCase):

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(2)
        self.open("/board?mode=board")
        self.advance(1000)
        self.assertEqual(self.word(), "LIVE")

    def word(self):
        return self.page.evaluate("document.querySelector('[data-rxword]').textContent")

    def banner(self):
        return self.page.evaluate("document.getElementById('lostBanner').style.display")

    def test_a_request_that_never_answers_shows_no_signal(self):
        self.site.api["/api/live"] = lambda req: HOLD
        self.advance(40000)
        self.assertEqual(self.word(), "NO SIGNAL")
        self.assertEqual(self.banner(), "block")

    def test_it_recovers_after_a_request_that_never_answered(self):
        self.site.api["/api/live"] = lambda req: HOLD
        self.advance(40000)
        self.site.api["/api/live"] = _aircraft(3)
        self.advance(70000)
        self.assertEqual(self.word(), "LIVE")
        self.assertEqual(self.banner(), "none")

    def test_a_long_outage_doesnt_land_on_a_browser_error_page(self):
        self.site.down = True
        self.advance(1200000, step=5000)
        self.assertTrue(self.page.url.startswith(BASE), self.page.url)
        self.assertEqual(self.word(), "NO SIGNAL")
        self.site.down = False
        self.advance(120000, step=5000)
        self.assertTrue(self.page.url.startswith(BASE), self.page.url)
        self.assertEqual(self.word(), "LIVE")

    def test_the_daily_reload_waits_for_the_server(self):
        self.site.down = True
        self.page.clock.fast_forward("16:00:30")       # next day, 04:00:30
        self.advance(5000)
        self.assertTrue(self.page.url.startswith(BASE), self.page.url)
        self.site.down = False
        navigated = []
        self.page.on("framenavigated", lambda f: navigated.append(f.url))
        self.advance(40000)
        self.assertTrue(navigated, "the reload happens once the server answers")
        self.assertTrue(self.page.url.startswith(BASE), self.page.url)

    def test_a_lookup_that_failed_is_tried_again_soon(self):
        path = "/api/aircraft/A00009/photo"
        self.site.api[path] = (500, "boom")
        self.page.evaluate("photoFor('A00009')")
        self.advance(1000)
        self.assertEqual(self.site.count(path), 1)
        self.site.api[path] = {"found": True, "thumbnail_url": "/x.jpg"}
        self.advance(200000, step=5000)
        self.page.evaluate("photoFor('A00009')")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.site.count(path), 2)
        self.assertEqual(self.page.evaluate("photoFor('A00009')"), {"url": "/x.jpg"})

    def test_a_lookup_with_no_answer_is_tried_again_later(self):
        path = "/api/aircraft/A00009/enrich"
        self.site.api[path] = {"registered_owner": "", "owner": "", "registration": ""}
        self.page.evaluate("ownerFor('A00009')")
        self.advance(1000)
        self.site.api[path] = {"registered_owner": "Example Aviation", "owner": "Example Aviation",
                               "registration": "N1EX"}
        self.advance(600000, step=5000)
        self.page.evaluate("ownerFor('A00009')")
        self.advance(1000)
        self.assertEqual(self.site.count(path), 1, "not asked again after 10 minutes")
        self.advance(1500000, step=5000)
        self.page.evaluate("ownerFor('A00009')")
        self.advance(1000)
        self.assertEqual(self.site.count(path), 2, "asked again after 35 minutes")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate("ownerFor('A00009')"), "Example Aviation")

    def test_a_route_changes_when_the_flight_does(self):
        path = "/api/callsign/DEMO7/route"
        leg = lambda a, b: {"found": True, "current_leg": {
            "origin_icao": a, "origin_name": a, "dest_icao": b, "dest_name": b}}
        self.site.api[path] = leg("KAAA", "KBBB")
        ask = "routeFor({callsign: 'DEMO7', lat: 40, lon: -90})"
        self.page.evaluate(ask)
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate(ask)["stops"][0]["icao"], "KAAA")
        self.site.api[path] = leg("KBBB", "KCCC")
        self.advance(1900000, step=5000)
        # While it asks again, the old answer stays on screen.
        self.assertEqual(self.page.evaluate(ask)["stops"][0]["icao"], "KAAA")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.page.evaluate(ask)["stops"][0]["icao"], "KBBB")


class TestLiveTick(BrowserCase):

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.open("/")
        self.advance(1000)

    def count_shown(self):
        return self.text("#cLive")

    def test_a_broken_status_doesnt_freeze_the_list(self):
        self.site.api["/api/status"] = (500, "<html>boom</html>")
        self.site.api["/api/live"] = _aircraft(2)
        self.advance(6000)
        self.assertEqual(self.count_shown(), "2")

    def test_a_status_that_never_answers_doesnt_freeze_the_list(self):
        self.site.api["/api/status"] = lambda req: HOLD
        self.site.api["/api/live"] = _aircraft(2)
        self.advance(6000)
        self.assertEqual(self.count_shown(), "2")

    def test_slow_answers_dont_stack_up(self):
        self.site.api["/api/live"] = lambda req: HOLD
        before = self.site.count("/api/live")
        self.advance(14000)
        self.assertLessEqual(self.site.count("/api/live") - before, 1)

    def test_a_request_that_never_answers_is_given_up_on(self):
        self.site.api["/api/live"] = lambda req: HOLD
        self.advance(21000)
        self.assertIn("off", self.page.get_attribute("#healthDot", "class"))
        self.site.api["/api/live"] = _aircraft(4)
        self.advance(11000)
        self.assertEqual(self.count_shown(), "4")
        self.assertNotIn("off", self.page.get_attribute("#healthDot", "class"))

    def test_status_is_asked_for_on_its_own_schedule(self):
        before = self.site.count("/api/status")
        self.advance(60000)
        # This page's own poll every 30 s; the banner rides it (it was 17 once).
        self.assertLessEqual(self.site.count("/api/status") - before, 5)

    def test_the_list_keeps_what_it_had_when_live_fails(self):
        self.site.api["/api/live"] = (500, "boom")
        self.advance(6000)
        self.assertEqual(self.count_shown(), "1")


class TestEmergenciesTab(BrowserCase):
    """v3.4.211: the Emergencies tab. Red only while one is happening; each row says how it ended."""

    T0 = 1781542800     # the page's clock: 2026-06-15 12:00 in Chicago

    def one(self, icao, code, ago, lasted, **more):
        e = {"icao": icao, "code": code, "meaning": {"7700": "General emergency", "7600": "Radio failure"}[code],
             "started_at": self.T0 - ago, "ended_at": self.T0 - ago + lasted, "duration": lasted, "callsign": "DEMO1",
             "start_altitude": 9000, "end_altitude": 9000, "next_squawk": None, "next_at": None, "landed": None,
             "active": False, "brief": lasted < 60, "in_range": False, "carried_on": False, "trend": None, "replay": True,
             "type_desc": "EXAMPLE <b>100</b>", "aircraft_type": "EX10", "registration": "", "is_military": False, "is_pia": False}
        return {**e, **more}

    def show(self, *rows, live=0, done=True):
        self.site.api["/api/live"] = _aircraft(2)
        for ac in self.site.api["/api/live"]["aircraft"][:live]:
            ac["squawk"] = "7700"
        self.site.api["/api/status"] = _status()
        self.site.api["/api/emergencies"] = {
            "emergencies": list(rows), "total": len(rows), "fill": {"done": done, "pct": 100 if done else 40, "since": self.T0 - 90 * 86400},
            "codes": {"7700": "General emergency", "7600": "Radio failure", "7500": "Hijack"}, "last_updated": self.T0}
        self.open("/")
        self.advance(1000)
        self.page.click(".tab[data-t=emergencies]")
        self.advance(500, 100)

    def ends(self):
        return self.page.eval_on_selector_all("#bEmerg .em-end", "els => els.map(e => e.textContent)")

    def test_how_each_one_ended(self):
        self.show(self.one("C0F001", "7700", 420, 420, active=True, in_range=True, trend="descending", end_altitude=4000),
                  self.one("C0F002", "7700", 9000, 600),
                  self.one("C0F003", "7600", 90000, 1200, landed={"airport": "KDEM", "name": "Demo Field", "runway": "36", "at": self.T0 - 88000}),
                  self.one("C0F004", "7700", 180000, 600, next_squawk="2417", next_at=self.T0 - 179000, carried_on=True),
                  self.one("C0F005", "7600", 280000, 600, next_squawk="7700", next_at=self.T0 - 279000), live=1)
        ends = self.ends()
        self.assertEqual(ends[:2], ["Still in range and descending", "Left range still on 7700"])
        self.assertRegex(ends[2], r"^Landed at Demo Field \(KDEM\), runway 36, at \d+:\d\d")
        self.assertEqual(ends[3:], ["Went back to 2417, then carried on out of range", "Changed to 7700"])
        self.assertIn("5 emergencies since Mar 17, 2026", self.text("#emStats"))
        self.assertIn("1 happening now", self.text("#emStats"))
        self.assertIn("ground", self.text("#bEmerg .row-card:nth-child(3) .em-alt"))
        self.assertEqual(self.page.get_attribute("#bEmerg .row-card:nth-child(2) .em-play a", "href"),
                         f"/aircraft/C0F002?flight={self.T0 - 9000}")
        self.assertIn("EXAMPLE <b>100</b>", self.text("#bEmerg .em-desc"))     # shown as text, not markup
        self.assertEqual(self.errors, [])

    def test_red_only_while_one_is_happening(self):
        tab = ".tab[data-t=emergencies]"
        self.show(self.one("C0F002", "7700", 9000, 600), live=1)
        self.assertIn("has-emergency", self.page.get_attribute(tab, "class"))
        self.assertEqual(self.text("#cEmerg"), "1")
        self.site.api["/api/live"] = _aircraft(2)
        self.advance(61000)
        self.assertNotIn("has-emergency", self.page.get_attribute(tab, "class"))
        self.assertEqual(self.text("#cEmerg"), "1")                           # the count is the list's
        self.assertEqual(self.page.locator(f"{tab} .emergency-dot").count(), 0)
        self.assertEqual(len(self.ends()), 1)                                 # the history stays

    def test_codes_and_the_short_ones(self):
        self.show(self.one("C0F002", "7700", 9000, 600), self.one("C0F003", "7600", 9900, 600),
                  self.one("C0F004", "7600", 9990, 0, next_squawk="1200", next_at=self.T0 - 9975))
        self.assertEqual(len(self.ends()), 2)
        self.assertIn("1 more lasted under a minute", self.text("#emBrief"))
        self.page.click("#emBrief button")
        self.assertEqual(len(self.ends()), 3)
        self.page.click("#emBar .preset:nth-child(3)")
        self.assertEqual(len(self.ends()), 2)
        self.page.click("#emBar .preset:nth-child(4)")
        self.assertIn("None with this code", self.text("#bEmerg"))
        self.assertEqual(self.errors, [])

    def test_before_the_first_one_and_when_it_cant_load(self):
        self.show()
        self.assertIn("No emergencies so far", self.text("#bEmerg"))
        self.assertIn("Watching since Mar 17, 2026", self.text("#bEmerg"))
        self.site.api["/api/emergencies"] = (500, "broken")
        self.page.click(".tab[data-t=emergencies]")
        self.advance(500, 100)
        self.assertIn("No emergencies so far", self.text("#bEmerg"))           # keeps what it had
        self.assertEqual(self.errors, [])

    def test_fits_every_width(self):
        for width in (390, 741, 768, 820, 901, 1101, 1280):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 800})
                self.show(self.one("C0F001", "7700", 420, 420, active=True, in_range=True), self.one("C0F002", "7700", 9000, 600), live=1)
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
                self.assertEqual(self.page.is_visible("#emHead"), width > 740)

    def test_export(self):
        self.show(self.one("C0F002", "7700", 9000, 600), self.one("C0F004", "7600", 9990, 0, next_squawk="1200", next_at=self.T0 - 9975))
        for item, rows in ((1, 1), (2, 2)):
            self.page.click("#emExport button")
            with self.page.expect_download() as got:
                self.page.click(f"#expMenu-emergencies .export-item:nth-child({item})")
            lines = Path(got.value.path()).read_text().strip().split("\n")
            self.assertTrue(lines[0].startswith("started_utc,"))
            self.assertEqual(len(lines) - 1, rows)
        self.assertIn("Left range still on 7700", lines[1])


class TestEmergencyTabAlert(BrowserCase):
    """v3.4.215: the Emergencies tab counts the rows it lists, and alerts like the Watchlist tab."""

    T0 = TestEmergenciesTab.T0
    TAB = ".tab[data-t=emergencies]"

    def start(self, ago=3600, lasted=600, live=0, count=10, **cfg):
        self.site.api["/api/status"] = _status()
        self.site.api["/api/ui-config"] = {"emergency_alerts": dict(
            {"enabled": True, "trigger": "continuous_dismissable", "effect": "pulse_dot", "color": "#ef4444"}, **cfg)}
        self.say(ago, lasted, live, count)
        self.open("/")
        self.advance(1000)

    def say(self, ago=3600, lasted=600, live=0, count=10):
        at = None if ago is None else self.T0 - ago
        self.site.api["/api/emergencies/summary"] = {
            "count": count, "latest_at": at, "last_at": at and at + lasted, "last_updated": self.T0}
        self.site.api["/api/emergencies"] = {
            "emergencies": [TestEmergenciesTab.one(self, "C0F001", "7700", ago, lasted)] if at else [],
            "total": count, "fill": {"done": True, "pct": 100, "since": self.T0 - 90 * 86400},
            "codes": {"7700": "General emergency", "7600": "Radio failure", "7500": "Hijack"}, "last_updated": self.T0}
        self.site.api["/api/live"] = _aircraft(2)
        for ac in self.site.api["/api/live"]["aircraft"][:live]:
            ac["squawk"] = "7700"

    def go(self, tab):
        self.page.click(f".tab[data-t={tab}]")
        self.advance(500, 100)

    def look(self):
        """What the tab shows: its alert class, red or not, and the dot that means "right now"."""
        cls = self.page.get_attribute(self.TAB, "class").split()
        return (next((c for c in cls if c.startswith("wa-")), None), "has-emergency" in cls,
                self.page.locator(f"{self.TAB} .emergency-dot").count())

    def test_the_count_is_always_there(self):
        self.start(ago=None, count=0)
        self.assertEqual((self.text("#cEmerg"), self.look()), ("0", (None, False, 0)))
        self.say(ago=9 * 86400, count=10)
        self.advance(61000)
        self.assertEqual((self.text("#cEmerg"), self.look()), ("10", (None, False, 0)))    # an old one doesn't alert

    def test_until_you_open_the_tab(self):
        self.start()
        self.assertEqual(self.look(), ("wa-pulse-dot", False, 0))
        self.go("emergencies")
        self.assertEqual(self.look(), (None, False, 0))
        self.go("live")
        self.assertEqual(self.look(), (None, False, 0))
        self.advance(61000)
        self.assertEqual(self.look(), (None, False, 0))
        self.open("/")                                                 # remembered over a reload
        self.advance(1000)
        self.assertEqual(self.look(), (None, False, 0))
        self.say(ago=60, count=11)                                     # a new one
        self.advance(61000)
        self.assertEqual((self.text("#cEmerg"), self.look()), ("11", ("wa-pulse-dot", False, 0)))
        self.assertEqual(self.errors, [])

    def test_one_that_arrives_while_youre_on_the_tab_counts_as_seen(self):
        self.start()
        self.go("emergencies")
        self.say(ago=60)
        self.advance(61000)
        self.go("live")
        self.assertIsNone(self.look()[0])

    def test_happening_now(self):
        self.start(ago=300, lasted=300, live=1)
        for _ in range(2):
            self.assertEqual(self.look(), ("wa-pulse-dot", True, 0))   # one dot, not two, and it stays so
            self.page.evaluate("_emTabState()")
        self.go("emergencies")
        self.assertEqual(self.look(), (None, True, 1))
        self.go("live")
        self.assertEqual(self.look(), (None, True, 1))                 # looked at, still going on

    def test_only_while_its_happening(self):
        self.start(trigger="live", live=1)
        self.assertEqual(self.look()[0], "wa-pulse-dot")
        self.say(live=0)
        self.advance(6000)
        self.assertEqual(self.look(), (None, False, 0))

    def test_for_a_day_even_after_you_look(self):
        self.start(trigger="continuous", ago=80000, lasted=600)
        self.go("emergencies")
        self.assertIsNone(self.look()[0])
        self.go("live")
        self.assertEqual(self.look()[0], "wa-pulse-dot")
        self.say(ago=88000, lasted=600)
        self.advance(61000)
        self.assertIsNone(self.look()[0])

    def test_effect_color_and_off(self):
        for effect, cls in (("pulse", "wa-pulse"), ("dot", "wa-dot"), ("flash", "wa-flash")):
            with self.subTest(effect=effect):
                self.start(effect=effect, color="#00aaff")
                self.assertEqual(self.look()[0], cls)
                self.assertIn("#00aaff", self.page.get_attribute(self.TAB, "style"))
        self.start(enabled=False)
        self.assertEqual(self.look(), (None, False, 0))
        self.start(enabled=False, live=1)
        self.assertEqual(self.look(), (None, True, 1))                 # red while it's happening, as on the other tabs


class TestLiveRowFocusesRadar(BrowserCase):
    """Clicking a Live row centres the radar on that aircraft. The row's own
    controls (ICAO link, Track link, watchlist button) and text selection
    keep behaving as before. _aircraft() gives lat/lon so the map can place
    the contact."""

    ROW = "#bLive .row-card[data-icao='A00001']"

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/ui-config"] = {
            "track_link_provider": "example_track",
            "track_link_fallback": "example_track",
            "track_link_providers": {"example_track": {
                "label": "Example Track", "url": "http://track.example/{HEX_UPPER}",
                "reg_required": False}}}
        self.open("/")
        self.advance(1000)

    def focused(self):
        return self.page.evaluate("_radar.selectedIcao")

    def overlay_open(self):
        return self.page.evaluate(
            "document.getElementById('radarOverlay').classList.contains('open')")

    def map_shown(self):
        return self.page.evaluate(
            "document.getElementById('liveSplit').classList.contains('show-map')")

    def test_clicking_the_callsign_cell_opens_the_radar_overlay(self):
        self.page.click(self.ROW + " .col-callsign")
        self.advance(200)
        self.assertEqual(self.focused(), "A00001")
        self.assertTrue(self.overlay_open())

    def test_on_a_phone_the_click_shows_the_radar_pane(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        # <=700px the row collapses to ICAO/Description/Track/WL; click a
        # cell that's still on screen.
        self.page.click(self.ROW + " .col-desc")
        self.advance(200)
        self.assertTrue(self.map_shown())

    def test_the_track_link_and_watchlist_button_do_not_move_the_radar(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.click(self.ROW + " .col-desc")       # a plain row click does focus
        self.advance(200)
        self.assertEqual(self.focused(), "A00001")
        self.assertTrue(self.map_shown())
        self.page.evaluate("closeRadarOverlay(); setLiveView('list')")
        self.assertIn("track.example",
                      self.page.get_attribute(self.ROW + " .c-track a", "href"))
        with self.page.expect_popup() as popped:
            self.page.click(self.ROW + " .c-track a")
        popped.value.close()
        self.page.click(self.ROW + " .c-wl button")
        self.advance(200)
        self.assertIsNone(self.focused(), "the row's own controls don't focus the radar")
        self.assertFalse(self.map_shown())

    def test_a_text_selection_inside_the_row_does_not_jump_the_map(self):
        self.page.evaluate("""() => {
            const el = document.querySelector('#bLive .row-card .col-callsign');
            const r = document.createRange(); r.selectNodeContents(el);
            const s = getSelection(); s.removeAllRanges(); s.addRange(r);
        }""")
        self.assertTrue(self.page.evaluate("String(getSelection())"))
        self.page.evaluate("""() => document.querySelector('#bLive .row-card .col-callsign')
            .dispatchEvent(new MouseEvent('click', {bubbles: true}))""")
        self.advance(200)
        self.assertIsNone(self.focused(), "selecting a callsign shouldn't jump the map")
        self.page.evaluate("getSelection().removeAllRanges()")
        self.page.click(self.ROW + " .col-callsign")
        self.advance(200)
        self.assertEqual(self.focused(), "A00001", "a plain click still focuses")


def _status_page(notifications, **extra):
    """A /api/status answer complete enough for the Status page to draw every card."""
    answer = _status(**extra)
    answer["components"] = {
        "receiver": {"ok": True, "url": "http://192.0.2.10:8080/data/aircraft.json",
                     "response_ms": 45, "error": None},
        "database": {"ok": True, "size_mb": 45.0, "error": None,
                     "stats": {"all": {"total": 1000, "unique": 100},
                               "military": {"total": 10, "unique": 2},
                               "watchlist": {"total": 5, "unique": 1}},
                     "capacity": {"ok": True, "db_size_mb": 45.0, "mb_per_day": 3.0,
                                  "bytes_per_row": 170.4, "retention_days": 30,
                                  "projected_settled_mb": 90.0, "disk_free_mb": 12400.0,
                                  "headroom_ratio": 138.3, "what_if": [], "error": None}},
        "collector": {"ok": True, "last_write_seconds_ago": 5, "records_per_sec_5m": 4.2,
                      "records_sample_count_5m": 1260, "error": None},
        "webserver": {"ok": True, "host": "0.0.0.0", "port": 8000, "error": None},
        "hexdb_resolver": {"ok": True, "response_ms": 112, "error": None},
        "notifications": notifications,
    }
    answer["system"] = {"ok": False, "error": "not in this test"}
    return answer


_CONFIG = {
    "receiver": {"ip": "192.0.2.10", "port": 8080, "path": "/data/aircraft.json", "latitude": 37.5,
                 "longitude": -122.1, "poll_interval": 60, "distance_unit": "mi"},
    "web": {"host": "0.0.0.0", "port": 8000},
    "retention": {"all_days": 30, "military_days": 30, "watchlist_days": 30},
    "data": {"db_file": "aircraft_history.db"},
    "logging": {"dir": "logs", "level": "INFO"},
    "military": {"enabled": True, "default_color": "#ef4444", "special_aircraft": {}},
    "watchlist_alerts": {"enabled": True, "trigger": "live", "effect": "pulse_dot", "color": "#f59e0b"},
    "notifications": {"enabled": True, "url": "http://localhost:2586/example-topic",
                      "events": {"receiver_offline": True}},
}


def _ntfy_status(state, stale=False, missing=()):
    """/api/ntfy/status for a state; `missing` names the files a partial install lacks."""
    present = {k: {"present": state in ("aerodrome_managed", "partial") and k not in missing}
               for k in ("binary", "config", "unit")}
    return {"ok": True, "latest_available": "2.11.0", "stale_data": stale,
            "status": dict(present, state=state, installable=state in ("not_installed", "partial"),
                           arch="amd64", version=None if state == "not_installed" else "2.11.0",
                           service={"active": True}, stamp={"present": state != "not_installed"}),
            "config": {"base_url": "http://192.0.2.20:2586", "upstream_relay": True, "problems": []}}


class _ConfigPage(BrowserCase):
    WIDTH = 1280

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        PAGES["/config"] = "config.html"

    def open_config(self, ntfy, width=None):
        self.page.set_viewport_size({"width": width or self.WIDTH, "height": 900})
        self.site.api["/api/config"] = _CONFIG
        self.site.api["/api/ntfy/status"] = ntfy
        self.site.api["/api/status"] = _status()
        self.site.api["/api/notifications/stats"] = {"ok": True, "stats": None}
        self.site.api["/api/notifications/recent"] = {"ok": True, "items": []}
        self.open("/config")
        self.advance(1000)

    def tab(self, name):
        self.page.evaluate(f"switchTab({json.dumps(name)})")
        self.advance(500, step=250)
        if name == "notifications":
            self.page.evaluate("nfToggleInstallPanel(true)")
            self.advance(500, step=250)


class TestConfigFitsOnPhones(_ConfigPage):
    """No tab of the Configuration page is wider than a phone's screen. A long
    dropdown option or the desktop 200px field floor used to widen it to 554 px."""

    def wider_than_screen(self):
        return self.page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth")

    def test_every_tab_fits(self):
        for width in (320, 390):
            for state in ("not_installed", "partial"):
                self.open_config(_ntfy_status(state, stale=True), width)
                tabs = self.page.evaluate("TABS.map(t => t.id)")
                self.assertIn("notifications", tabs)
                for name in tabs:
                    with self.subTest(width=width, state=state, tab=name):
                        self.tab(name)
                        self.assertLessEqual(self.wider_than_screen(), 0)

    def test_the_cleanup_command_copies_as_written(self):
        self.open_config(_ntfy_status("not_installed", stale=True), 320)
        self.tab("notifications")
        self.assertEqual(self.page.text_content("#nfStaleCacheCmd"),
                         "sudo /usr/local/libexec/aerodrome/aerodrome-helper ntfy-uninstall --purge")


class TestAiApps(_ConfigPage):
    """Configuration → AI apps (v3.4.217): off says what it does; the steps show once it's
    saved, for the address the page was opened with."""

    def open_with(self, mcp, used=None):
        self.config = json.loads(json.dumps(_CONFIG))
        if mcp is not None:
            self.config["mcp"] = mcp
        self.used = used
        self.saved = []

        def config(req):
            if req.method == "PUT":
                self.saved.append(True)
                return {"ok": True, "changed": ["mcp.enabled"], "needs_restart": False}
            return self.config
        self.page.set_viewport_size({"width": self.WIDTH, "height": 900})
        self.site.api["/api/config"] = config
        self.site.api["/api/status"] = _status()
        self.site.api["/api/mcp/status"] = lambda req: {"enabled": True, "last_used_seconds_ago": self.used}
        self.open("/config")
        self.advance(1000)
        self.tab("ai")

    def test_off_says_where_the_data_goes_and_asks_for_nothing(self):
        for mcp in ({"enabled": False, "watchlist": False}, None):
            self.open_with(mcp)
            text = self.text("#content")
            self.assertIn("Where your data goes.", text)
            self.assertNotIn("Connect your app", text)
            self.assertFalse(self.page.is_visible("[data-path='mcp.watchlist']"))
            self.assertTrue(self.page.evaluate("deepEqual(originalConfig, workingConfig)"))
            self.advance(30000, step=5000)
            self.assertEqual(self.site.count("/api/mcp/status"), 0)

    def test_ticking_it_shows_the_steps_once_saved(self):
        self.open_with({"enabled": False, "watchlist": False})
        self.page.check("[data-path='mcp.enabled']")
        self.assertIn("Save, and the steps to connect your app appear here.", self.text("#aiConnect"))
        self.assertTrue(self.page.is_visible("[data-path='mcp.watchlist']"))
        self.assertTrue(self.page.evaluate("tabIsDirty('ai')"))
        self.page.click("#btnSave")
        self.advance(1000, step=250)
        self.assertEqual(self.saved, [True])
        self.assertIn("nothing has connected yet", self.text("#aiConnect"))
        self.used = 5                                             # an app connects: the page says so by itself
        self.advance(12000, step=2000)
        self.assertIn("last used just now", self.text("#aiConnect"))
        self.page.uncheck("[data-path='mcp.enabled']")
        self.assertEqual(self.text("#aiConnect").strip(), "")
        self.assertEqual(self.errors, [])

    def test_the_steps_for_each_app_use_this_pages_address(self):
        self.open_with({"enabled": True, "watchlist": False}, used=250)
        url = self.page.evaluate("location.origin") + "/mcp"
        self.assertIn("last used 4 minutes ago", self.text("#aiConnect"))
        self.assertEqual(self.page.text_content(".ai-code pre"), f"claude mcp add --transport http aerodrome {url}")
        self.page.click(".ai-apps button:has-text('Claude Desktop')")
        self.assertEqual(json.loads(self.page.text_content(".ai-code pre")), {"mcpServers": {"aerodrome": {
            "command": "npx", "args": ["-y", "mcp-remote", url, "--allow-http"]}}})
        self.page.click(".ai-apps button:has-text('Another app')")
        self.assertEqual([json.loads(t) if t.startswith("{") else t for t in self.page.eval_on_selector_all(".ai-code pre", "e => e.map(x => x.textContent)")],
                         [{"mcpServers": {"aerodrome": {"url": url}}}, url])
        self.assertEqual(self.page.evaluate("document.querySelectorAll('.ai-code button')[1].dataset.copy"), url)
        self.assertEqual(self.page.eval_on_selector_all(".ai-apps [aria-pressed=true]", "e => e.map(x => x.textContent)"), ["Another app"])

    def test_it_stops_asking_when_you_leave_the_tab(self):
        self.open_with({"enabled": True, "watchlist": True}, used=90000)
        self.assertIn("last used 1 day ago", self.text("#aiConnect"))
        self.tab("web")
        self.advance(11000, step=1000)
        n = self.site.count("/api/mcp/status")
        self.advance(40000, step=5000)
        self.assertEqual(self.site.count("/api/mcp/status"), n)


class TestFlightAwareSettings(_ConfigPage):
    """Configuration → Display → FlightAware routes (v3.4.168): sign-up steps
    without a key; a saved key shows as its last 4 characters only, with this
    month's lookups; Replace and Remove only change the unsaved copy."""

    STATUS = {"ok": True, "configured": True, "key_last4": "7c2e", "key_state": "ok", "tested_at": 1,
              "month": "2026-11", "count": 212, "limit": 900, "paused": False, "resets_on": "2026-12-01",
              "cost_estimate": 1.06, "limit_cost": 4.5,
              "usage": {"total_cost": 0.95, "total_discount_cost": 0.0, "total_calls": 190, "as_of": 1},
              "usage_url": "https://flightaware.example/usage", "signup_url": "https://flightaware.example/"}

    def open_with(self, key, status=None):
        cfg = json.loads(json.dumps(_CONFIG))
        cfg["display"] = dict(cfg.get("display") or {}, show_routes=True)
        cfg["flightaware"] = {"api_key": key, "monthly_limit": 900, "watchlist_lookups": False}
        self.site.api["/api/flightaware/status"] = status or self.STATUS
        self.page.set_viewport_size({"width": self.WIDTH, "height": 900})
        self.site.api["/api/config"] = cfg
        self.site.api["/api/status"] = _status()
        self.open("/config")
        self.advance(1000)
        self.tab("display")
        self.advance(500, step=250)

    def box(self):
        return self.text("#faBox")

    def test_opening_the_tab_changes_nothing(self):
        for key in ("", "__kept__"):
            self.open_with(key)
            self.assertTrue(self.page.evaluate("deepEqual(originalConfig, workingConfig)"), key)
            self.assertFalse(self.page.evaluate("tabIsDirty('display')"), key)

    def test_no_key_shows_the_steps_and_asks_for_nothing(self):
        self.open_with("")
        self.assertIn("Sign up for AeroAPI Personal", self.box())
        self.assertIn("personal use only", self.box())
        self.assertEqual(self.site.count("/api/flightaware/status"), 0)
        self.assertEqual(self.page.evaluate("document.getElementById('faKeyInput').type"), "password")

    def test_a_saved_key_shows_only_its_last_4_and_the_months_lookups(self):
        self.open_with("__kept__")
        box = self.box()
        self.assertIn("•••• •••• •••• 7c2e", box)
        self.assertIn("212 of 900 lookups this month", box)
        self.assertIn("$0.95 so far, $0.00 after your free credit", box)
        self.assertIn("connected", box)
        self.assertIsNone(self.page.query_selector("#faKeyInput"))

    def test_the_limit_reached_state(self):
        self.open_with("__kept__", dict(self.STATUS, count=900, paused=True, cost_estimate=4.5))
        self.assertIn("This month's budget is used up", self.box())
        self.assertIn("paused until Dec", self.box())

    def test_the_budget_is_typed_in_dollars_and_stored_as_lookups(self):
        self.open_with("__kept__")
        self.assertEqual(self.page.input_value("#faBudget"), "4.50")
        self.assertIn("about 900 lookups", self.text("#faBudgetNote"))
        self.page.fill("#faBudget", "9.50")
        self.assertEqual(self.page.evaluate("workingConfig.flightaware.monthly_limit"), 1900)
        self.assertIn("about 1,900 lookups", self.text("#faBudgetNote"))
        self.assertTrue(self.page.evaluate("tabIsDirty('display')"))
        self.page.fill("#faBudget", "0")
        self.assertEqual(self.page.evaluate("workingConfig.flightaware.monthly_limit"), 0)
        self.page.fill("#faBudget", "")
        self.assertIsNone(self.page.evaluate("workingConfig.flightaware.monthly_limit"))

    def test_remove_and_replace_change_only_the_unsaved_copy(self):
        self.open_with("__kept__")
        self.page.click("#faBox button:has-text('Remove')")
        self.advance(300, step=150)
        self.assertEqual(self.page.evaluate("workingConfig.flightaware.api_key"), "")
        self.assertIn("removed when you save", self.box())
        self.assertTrue(self.page.evaluate("tabIsDirty('display')"))
        self.page.evaluate("faCancelReplace()")
        self.advance(300, step=150)
        self.assertEqual(self.page.evaluate("workingConfig.flightaware.api_key"), "__kept__")
        self.page.click("#faBox button:has-text('Replace')")
        self.advance(300, step=150)
        self.page.fill("#faKeyInput", "EXAMPLEkey1111111111111111111111")
        self.assertEqual(self.page.evaluate("workingConfig.flightaware.api_key"), "EXAMPLEkey1111111111111111111111")
        self.assertEqual(self.page.evaluate("tabForPath('flightaware.api_key')"), "display")

    def test_test_key_reports_the_result(self):
        self.open_with("__kept__")
        self.site.api["/api/flightaware/test"] = {"ok": False, "state": "invalid",
                                                  "message": "FlightAware didn't accept this key."}
        self.page.click("#faTestBtn")
        self.advance(600, step=200)
        self.assertIn("FlightAware didn't accept this key.", self.box())
        self.assertGreaterEqual(self.site.count("/api/flightaware/status"), 2, "status re-read after the test")


class TestNtfyRepair(_ConfigPage):
    """A partly installed ntfy offers Repair beside Uninstall. Repair keeps the
    phone's topic: it sends the current one and leaves notifications.url alone."""

    def panel(self, missing):
        self.open_config(_ntfy_status("partial", missing=missing))
        self.tab("notifications")
        return self.text("#nfNtfyPanel")

    def test_the_panel_names_what_is_missing(self):
        text = self.panel(("binary",))
        self.assertIn("the ntfy program is missing", text)
        self.assertIn("keeps your settings and topic", text)
        self.assertEqual(self.page.locator("#nfInstallPort").count(), 0, "no fields: the settings are kept")
        self.assertEqual(self.page.locator("#nfNtfyPanel button").all_inner_texts(), ["Repair", "Uninstall"])

    def test_a_missing_settings_file_asks_for_port_and_bind(self):
        text = self.panel(("config", "unit"))
        self.assertIn("its settings file and its service are missing", text)
        self.assertEqual(self.page.locator("#nfInstallPort").count(), 1)

    def test_repair_sends_the_current_topic_and_keeps_the_url(self):
        sent = []
        def install(req):
            sent.append(json.loads(req.post_data))
            return {"ok": True, "repaired": True, "topic": "example-topic", "port": 2586,
                    "version": "2.11.0", "message": "ntfy 2.11.0 repaired and started."}
        self.site.api["/api/ntfy/install"] = install
        self.panel(("binary",))
        self.page.on("dialog", lambda d: d.accept())
        self.page.click("#nfRepairBtn")
        self.advance(1000, step=250)
        self.assertEqual(sent, [{"port": 2586, "bind": "0.0.0.0", "topic": "example-topic"}])
        self.assertEqual(self.page.evaluate("getAt(workingConfig, 'notifications.url')"),
                         "http://localhost:2586/example-topic")
        self.assertIn("ntfy repaired", self.text(".alert-modal"))


class TestStatusFlightAwareCard(BrowserCase):
    """v3.4.169: with a FlightAware key, the Status page shows this month's
    lookups and budget, FlightAware's own figure and the last lookup; a refused
    key is amber there and on the Status dot, a used-up budget on the card only."""

    FA = {"configured": True, "key_last4": "7c2e", "key_state": "ok", "tested_at": 1, "month": "2026-11",
          "count": 212, "key_count": 212, "limit": 900, "paused": False, "resets_on": "2026-12-01",
          "cost_estimate": 1.06, "limit_cost": 4.5,
          "usage": {"total_cost": 0.95, "total_discount_cost": 0.0, "total_calls": 190, "lookups": 190,
                    "as_of": 4102444800,
                    "account": {"total_cost": 0.95, "total_discount_cost": 0.0, "total_calls": 190, "lookups": 190}},
          "usage_url": "https://flightaware.example/usage",
          "last_lookup": {"ts": 1781539200, "callsign": "EXA412", "status": "found",
                          "origin": "KBOS", "destination": "KDEN"}}

    def card(self, fa, **extra):
        st = _status_page({"enabled": False, "ok": True}, **extra)
        st["components"]["flightaware"] = fa
        self.site.api["/api/status"] = st
        self.site.api["/api/flightaware/status"] = dict(fa or {}, ok=True)
        self.open("/status")
        self.advance(1000)
        self.assertNotIn("Failed to load status", self.page.inner_text("body"))
        if self.page.locator("#flightawareCard").count() == 0:
            return None
        return self.text("#flightawareCard")

    def test_no_key_no_card(self):
        self.assertIsNone(self.card(None))
        self.assertIsNone(self.card({"configured": False}))

    def test_connected(self):
        text = self.card(self.FA)
        for want in ("Connected", "This Aerodrome", "212 of 900 lookups", "$1.06 of $4.50 budget",
                     "This key", "…7c2e, in use", "190 · $0.95", "FlightAware as of", "after the free credit",
                     "EXA412 · KBOS → KDEN", "December 1", "key …7c2e"):
            self.assertIn(want, text)
        self.assertNotIn("Whole account", text, "one key: the account row would only repeat it")
        self.assertNotIn("earlier key", text)
        self.assertEqual(self.page.get_attribute("#flightawareCard .fa-links a >> nth=1", "href"), "/config#display")
        self.assertEqual(self.site.count("/api/flightaware/status"), 0, "a fresh figure isn't fetched again")

    def test_lookups_with_this_key_made_elsewhere_get_a_note(self):
        text = self.card(dict(self.FA, usage=dict(self.FA["usage"], lookups=300)))
        self.assertIn("88 lookups with key …7c2e weren't made by this Aerodrome", text)

    def test_two_keys_show_both_figures_and_the_split(self):
        # v3.4.175: the owner changed keys this month; the count spans both.
        usage = dict(self.FA["usage"], lookups=3, total_cost=0.01,
                     account={"total_cost": 0.53, "total_discount_cost": 0.0, "total_calls": 128, "lookups": 105})
        text = self.card(dict(self.FA, count=28, key_count=3, usage=usage))
        for want in ("28 of 900 lookups", "This key", "3 · $0.01", "Other keys", "an earlier key",
                     "102 · $0.52", "Whole account", "105 · $0.53",
                     "77 lookups on other keys weren't made by this Aerodrome"):
            self.assertIn(want, text)
        cells = self.page.eval_on_selector_all("#flightawareCard .fa-keys .v", "els => els.map(e => e.textContent)")
        self.assertEqual(cells, ["3", "3 · $0.01", "25", "102 · $0.52", "28", "105 · $0.53"])

    def test_earlier_keys_are_named_by_their_last_4(self):
        # v3.4.176: a key replaced after the update is remembered by its last 4.
        usage = dict(self.FA["usage"], lookups=10, total_cost=0.05,
                     account={"total_cost": 0.74, "total_discount_cost": 0.0, "total_calls": 160, "lookups": 147})
        text = self.card(dict(self.FA, count=40, key_count=10, key_last4="d07a",
                              earlier_keys=[{"last4": "9b41", "count": 30}], usage=usage))
        for want in ("…d07a, in use", "earlier: …9b41", "137 · $0.69", "147 · $0.74"):
            self.assertIn(want, text)

    def test_an_unknown_key_count_claims_nothing(self):
        text = self.card(dict(self.FA, key_count=None, usage=dict(self.FA["usage"], lookups=300)))
        self.assertNotIn("earlier key", text)
        self.assertEqual(self.page.locator("#flightawareCard .fa-note").count(), 0)

    def test_no_note_when_this_install_covers_the_account(self):
        self.card(self.FA)
        self.assertEqual(self.page.locator("#flightawareCard .fa-note").count(), 0)

    def test_a_missing_figure_is_fetched_once(self):
        text = self.card(dict(self.FA, usage=None))
        self.assertIn("Not fetched yet", text)
        self.advance(25000, step=5000)
        self.assertEqual(self.site.count("/api/flightaware/status"), 1)

    def test_a_fetched_figure_shows_without_refresh(self):
        # Status page first opened after a restart: the server has no figure
        # yet. Once the card's own fetch brings one, the page redraws itself
        # with it; auto-refresh is off, and the owner shouldn't have to click.
        fetched = []
        def status(req):
            st = _status_page({"enabled": False, "ok": True})
            st["components"]["flightaware"] = self.FA if fetched else dict(self.FA, usage=None)
            return st
        def fa_status(req):
            fetched.append(1)
            return dict(self.FA, ok=True)
        self.site.api["/api/status"] = status
        self.site.api["/api/flightaware/status"] = fa_status
        self.open("/status")
        self.advance(3000, step=500)
        text = self.text("#flightawareCard")
        self.assertIn("FlightAware as of", text)
        self.assertIn("190 · $0.95", text)
        self.assertNotIn("Not fetched yet", text)
        self.assertEqual(self.site.count("/api/flightaware/status"), 1)

    def test_budget_used_up(self):
        text = self.card(dict(self.FA, count=900, paused=True, cost_estimate=4.5))
        self.assertIn("Paused until December 1", text)
        self.assertIn("budget is used up", text)

    def test_refused_key_is_named_in_the_banner(self):
        text = self.card(dict(self.FA, key_state="invalid",
                              last_lookup=dict(self.FA["last_lookup"], status="invalid_key")),
                         severity="warn", failing=["flightaware"],
                         health_reason="FlightAware didn't accept the API key — routes come from the free list")
        self.assertIn("Key not accepted", text)
        self.assertIn("key refused", text)
        self.assertIn("FlightAware key", self.page.inner_text(".overall"))


class TestStatusCollectorCard(BrowserCase):
    """v3.4.178: the Collector card names why writes stopped. Amber when Aerodrome
    is waiting (maintenance, no aircraft), red when something needs fixing."""

    BASE = {"ok": False, "warn": False, "last_write_seconds_ago": 290, "records_per_sec_5m": 0.6,
            "records_sample_count_5m": 190, "error": "No writes in 290s (threshold 45s)",
            "last_poll_error": None, "consecutive_failed_polls": 0, "threshold_seconds": 45,
            "activity": None, "empty_seconds": None, "receiver_hearing": None,
            "feed_static_seconds": None, "save_error": None, "last_poll_seconds_ago": 3}

    def card(self, **collector):
        st = _status_page({"enabled": False, "ok": True})
        st["components"]["collector"] = dict(self.BASE, **collector)
        self.site.api["/api/status"] = st
        self.open("/status")
        self.advance(1000)
        self.assertNotIn("Failed to load status", self.page.inner_text("body"))
        self.assertEqual(self.errors, [])
        light = self.page.get_attribute("#collectorCard .light", "class")
        return self.text("#collectorCard").replace("\xa0", " "), light

    def test_running(self):
        text, light = self.card(ok=True, state="running", last_write_seconds_ago=4)
        self.assertIn("Running", text)
        self.assertIn("4 s ago", text)
        self.assertIn("ok", light)
        self.assertEqual(self.page.locator("#collectorCard .coll-note").count(), 0)

    def test_maintenance_is_amber_and_names_the_job(self):
        text, light = self.card(state="paused", warn=True, activity={"kind": "stats", "seconds": 247})
        for want in ("Paused for maintenance", "4 min 50 s ago",
                     "Refreshing the database’s statistics", "Started 4 min 7 s ago",
                     "Collection resumes when it’s done", "doubled or halved in size"):
            self.assertIn(want, text)
        self.assertIn("warn", light)
        text, _ = self.card(state="paused", warn=True, activity={"kind": "clock", "seconds": 64},
                            last_write_seconds_ago=-3600)
        self.assertIn("Waiting for the system clock to be set", text)
        self.assertNotIn("resumes when it’s done", text)
        self.assertIn("Last write\n—", text)

    def test_no_aircraft(self):
        text, light = self.card(state="no_aircraft", warn=True, empty_seconds=372, receiver_hearing=False)
        for want in ("No aircraft reported", "reported no aircraft for 6 min 12 s",
                     "isn’t hearing anything", "receiver’s own map page", "dump1090 or readsb"):
            self.assertIn(want, text)
        self.assertIn("warn", light)
        text, _ = self.card(state="no_aircraft", warn=True, empty_seconds=372, receiver_hearing=None)
        self.assertNotIn("hearing", text)

    def test_no_aircraft_points_at_the_time_setting(self):
        text, _ = self.card(state="no_aircraft", warn=True, empty_seconds=372)
        self.assertIn("If quiet spells are normal for your receiver, choose a longer time in "
                      "Configuration → Receiver.", text)
        self.assertEqual(self.page.get_attribute("#collectorCard .coll-note a", "href"), "/config#receiver")

    def test_quiet_is_green_with_a_neutral_note(self):
        text, light = self.card(state="quiet", ok=True, warn=False, error=None,
                                empty_seconds=600, no_aircraft_limit_seconds=1800)
        self.assertIn("Running, no aircraft right now", text)
        self.assertIn("The receiver is answering, but it has reported no aircraft for 10 min. "
                      "You’ll get a warning after 30 min.", text)     # one paragraph, per the mockup
        self.assertIn("ok", light)
        self.assertEqual(self.page.get_attribute("#collectorCard .coll-note", "class"), "coll-note quiet")
        self.assertNotIn("turned off", text)

    def test_quiet_names_a_stalled_message_counter(self):
        text, _ = self.card(state="quiet", ok=True, warn=False, error=None,
                            empty_seconds=600, no_aircraft_limit_seconds=1800, receiver_hearing=None)
        self.assertNotIn("hearing", text)
        text, _ = self.card(state="quiet", ok=True, warn=False, error=None,
                            empty_seconds=600, no_aircraft_limit_seconds=1800, receiver_hearing=False)
        self.assertIn("Its message count hasn’t moved either", text)

    def test_quiet_never_warn_says_the_warning_is_off(self):
        text, light = self.card(state="quiet", ok=True, warn=False, error=None,
                                empty_seconds=7260, no_aircraft_limit_seconds=None)
        for want in ("Running, no aircraft right now",
                     "reported no aircraft for 2 h 1 min",
                     "The warning for this is turned off (Configuration → Receiver)."):
            self.assertIn(want, text)
        self.assertIn("ok", light)
        self.assertEqual(self.page.get_attribute("#collectorCard .coll-note a", "href"), "/config#receiver")

    def test_stale_receiver(self):
        text, light = self.card(state="receiver_stale", feed_static_seconds=250)
        for want in ("Receiver data not updating", "hasn’t changed for 4 min 10 s",
                     "doesn’t save the same data twice", "Restart the decoder"):
            self.assertIn(want, text)
        self.assertIn("bad", light)

    def test_save_errors_say_what_to_do_and_escape_the_error(self):
        text, light = self.card(state="save_error", save_error={
            "kind": "disk_full", "count": 5, "seconds_ago": 3,
            "message": "sqlite3.OperationalError: database or disk is full <b>x</b>"})
        for want in ("Can’t save sightings", "The last 5 polls couldn’t be saved: the disk is full",
                     "Configuration → Retention", "database or disk is full <b>x</b>"):
            self.assertIn(want, text)
        self.assertIn("bad", light)
        self.assertEqual(self.page.locator("#collectorCard b").count(), 0)
        text, _ = self.card(state="save_error", save_error={"kind": "other", "count": 1, "seconds_ago": 3,
                                                           "message": "KeyError: 'hex'"})
        self.assertIn("The last poll couldn’t be saved.", text)

    def test_receiver_error_not_polling_and_stalled(self):
        text, _ = self.card(state="receiver_error", consecutive_failed_polls=7,
                            last_poll_error="ConnectionError: refused")
        self.assertIn("The last 7 polls couldn’t read the receiver:", text)
        self.assertIn("ConnectionError: refused", text)
        text, _ = self.card(state="not_polling", last_poll_seconds_ago=371)
        self.assertIn("hasn’t polled the receiver for 6 min 11 s", text)
        text, _ = self.card(state="stalled")
        self.assertIn("No sightings saved for 4 min 50 s. Aerodrome expects one at least every 45 s.", text)
        text, light = self.card(state="starting", warn=True, last_write_seconds_ago=None)
        self.assertIn("Collection starts in a moment.", text)
        self.assertIn("warn", light)


class TestStatusNotificationsCard(BrowserCase):
    """The Status page says whether alerts can reach the phone: off, working,
    the ntfy server not answering, or the last alert refused."""

    def card(self, notifications, **extra):
        self.site.api["/api/status"] = _status_page(notifications, **extra)
        self.open("/status")
        self.advance(1000)
        self.assertNotIn("Failed to load status", self.page.inner_text("body"))
        if self.page.locator("#notificationsCard").count() == 0:
            return None
        return self.text("#notificationsCard")

    def test_off(self):
        text = self.card({"enabled": False, "ok": True})
        self.assertIn("Off", text)

    def test_working(self):
        text = self.card({"enabled": True, "ok": True, "reachable": True, "server": "127.0.0.1:2586",
                          "response_ms": 4, "error": None, "last_sent_ts": 1781539200,
                          "last_failed": None})
        self.assertIn("Reachable", text)
        self.assertIn("127.0.0.1:2586", text)
        self.assertNotIn("Can't reach", text)

    def test_unreachable_says_so_and_names_it_in_the_banner(self):
        text = self.card({"enabled": True, "ok": False, "reachable": False, "server": "127.0.0.1:2586",
                          "response_ms": None, "error": "couldn't connect", "last_sent_ts": None,
                          "last_failed": None},
                         severity="warn", failing=["notifications"],
                         health_reason="notification server unreachable — alerts aren't reaching your phone")
        self.assertIn("Unreachable", text)
        self.assertIn("Can't reach the notification server (couldn't connect)", text)
        self.assertEqual(self.page.get_attribute("#notificationsCard a", "href"), "/config#notifications")
        self.assertIn("notifications", self.page.inner_text(".overall"))

    def test_the_last_alert_refused(self):
        text = self.card({"enabled": True, "ok": False, "reachable": True, "server": "127.0.0.1:2586",
                          "response_ms": 4, "error": None, "last_sent_ts": 1781539200,
                          "last_failed": {"ts": 1781542800, "event": "watchlist", "error": "HTTP 403"}},
                         severity="warn", failing=["notifications"])
        self.assertIn("Last alert failed", text)
        self.assertIn("failed: HTTP 403", text)

    def test_an_older_server_without_the_component_draws_no_card(self):
        self.assertIsNone(self.card(None))


class TestHealthDotMatchesAcrossPages(BrowserCase):

    def dot(self, path, status):
        self.site.api["/api/status"] = status
        self.site.api["/api/live"] = _aircraft(1)
        self.open(path)
        self.advance(1000)
        cls = self.page.get_attribute("#healthDot", "class") or ""
        return "error" if "off" in cls else "warn" if "warn" in cls else "ok"

    def test_same_colour_for_each_severity(self):
        cases = {
            "warn": _status(severity="warn", failing=["capacity"], health_reason="disk capacity"),
            "error": _status(severity="error", failing=["receiver"], health_reason="receiver offline",
                             components={"receiver": {"ok": False}}),
            "ok": _status(system={"load_average": {"15m": 99}, "cpu_cores": 1},
                          sudoers={"can_verify": True, "needs_refresh": True,
                                   "expected_version": 6, "live_version": 5}),
        }
        for want, status in cases.items():
            for path in ("/", "/status"):
                with self.subTest(severity=want, page=path):
                    self.assertEqual(self.dot(path, status), want)

    def test_an_update_lights_both(self):
        for path in ("/", "/status"):
            with self.subTest(page=path):
                self.assertEqual(self.dot(path, _status(update_available=True)), "warn")

    def test_another_page_turns_red_when_the_server_is_gone(self):
        self.dot("/status", _status())
        self.site.down = True
        self.advance(65000, step=5000)
        self.assertIn("off", self.page.get_attribute("#healthDot", "class"))
        self.site.down = False
        self.advance(35000, step=5000)
        self.assertNotIn("off", self.page.get_attribute("#healthDot", "class"))


def _rows(*icaos):
    return [{"icao": i, "callsign": f"CS{i}", "aircraft_type": "B738", "sighting_count": 1,
             "first_seen_at": 1700000000, "last_seen_at": 1700000000} for i in icaos]


class TestStatusAskedForOncePerPage(BrowserCase):
    """Every /api/status call makes the server probe the receiver, so a page asks
    once per 30 s cycle however many features on it want the answer. The shared
    demo banner rides on the page's own poll instead of running a second one."""

    def banner(self):
        return self.page.evaluate(
            "() => { var e = document.getElementById('demoBanner');"
            " return e ? e.style.display : 'missing'; }")

    def ask(self, path, seconds, limit):
        self.site.api["/api/status"] = _status()
        self.site.api["/api/live"] = _aircraft(1)
        self.open(path)
        self.advance(1000)
        asked = self.site.count("/api/status")
        self.advance(seconds * 1000)
        self.assertLessEqual(self.site.count("/api/status") - asked, limit,
                             "asked: " + str(self.site.count("/api/status") - asked))

    def test_the_updates_page_asks_once_per_cycle(self):
        # Only health-indicator.js's poll; the banner used to add its own.
        self.ask("/updates", 60, 2)

    def test_index_asks_once_per_cycle(self):
        # Only _pollSystemStatus; the banner used to add its own.
        self.ask("/", 60, 3)

    def test_the_demo_banner_rides_the_pages_poll(self):
        self.site.api["/api/status"] = _status(demo_enabled=True)
        self.open("/updates")
        self.advance(1000)
        self.assertEqual(self.banner(), "block")
        self.site.api["/api/status"] = _status(demo_enabled=False)
        asked = self.site.count("/api/status")
        self.advance(31000)
        self.assertEqual(self.banner(), "none")
        self.assertLessEqual(self.site.count("/api/status") - asked, 1,
                             "the flip came from the page's poll, not a second request")


class TestSearchRaces(BrowserCase):

    def setUp(self):
        super().setUp()
        self.site.api["/api/search"] = self.answer
        self.slow = set()
        self.pages = {"alpha": [_rows("AAA001", "AAA002"), _rows("AAA003", "AAA004")],
                      "bravo": [_rows("BBB001", "BBB002")]}
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.open("/")
        self.page.evaluate("go('search')")
        self.page.wait_for_timeout(50)

    def answer(self, req, hold=True):
        qs = parse_qs(urlparse(req.url).query)
        q = qs["q"][0]
        offset = int(qs.get("offset", ["0"])[0])
        if hold and (q, offset) in self.slow:
            return HOLD
        pages = self.pages[q]
        limit = len(pages[0])
        return {"ok": True, "rows": pages[offset // limit] if offset // limit < len(pages) else [],
                "total_count": sum(map(len, pages)), "parsed_filters": [], "free_text": [q],
                "time_range": None, "time_label": None, "time_tokens": [], "execution_ms": 1}

    def release(self):
        self.site.release(lambda req: self.answer(req, hold=False))
        self.page.wait_for_timeout(100)

    def search(self, q):
        self.page.evaluate("""q => { document.getElementById('searchInput').value = q; runSearch(); }""", q)
        self.page.wait_for_timeout(100)

    def icaos(self):
        return self.page.evaluate("_searchState.rows.map(r => r.icao)")

    def test_a_late_answer_for_an_old_search_is_ignored(self):
        self.slow.add(("alpha", 0))
        self.search("alpha")
        self.search("bravo")
        self.assertEqual(self.icaos(), ["BBB001", "BBB002"])
        self.release()
        self.assertEqual(self.icaos(), ["BBB001", "BBB002"])
        self.assertIn("BBB001", self.text("#searchResults"))
        self.assertNotIn("AAA001", self.text("#searchResults"))

    def test_clearing_the_box_stays_cleared(self):
        self.slow.add(("alpha", 0))
        self.search("alpha")
        self.search("")
        self.release()
        self.assertEqual(self.text("#searchResults").strip(), "")

    def test_double_clicking_load_more_adds_each_row_once(self):
        self.search("alpha")
        self.slow.add(("alpha", 2))
        self.page.dblclick("#searchLoadMoreBtn")
        self.page.wait_for_timeout(100)
        self.release()
        self.assertEqual(self.icaos(), ["AAA001", "AAA002", "AAA003", "AAA004"])

    def test_load_more_from_the_old_search_cant_join_the_new_one(self):
        self.search("alpha")
        self.slow.add(("alpha", 2))
        self.page.click("#searchLoadMoreBtn")
        self.page.wait_for_timeout(50)
        self.search("bravo")
        self.release()
        self.assertEqual(self.icaos(), ["BBB001", "BBB002"])

    def test_load_more_works_again_after_a_failure(self):
        self.search("alpha")
        self.site.api["/api/search"] = (500, "boom")
        self.page.click("#searchLoadMoreBtn")
        self.page.wait_for_timeout(100)
        self.site.api["/api/search"] = self.answer
        self.page.evaluate("loadMoreSearch()")
        self.page.wait_for_timeout(100)
        self.assertEqual(self.icaos(), ["AAA001", "AAA002", "AAA003", "AAA004"])


class TestTodayButton(BrowserCase):
    # The browser is in Tokyo; only the server knows Aerodrome's timezone.
    TIMEZONE = "Asia/Tokyo"

    def test_today_is_worked_out_by_the_server(self):
        self.site.api["/api/search"] = {"ok": True, "rows": [], "total_count": 0}
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.open("/")
        self.page.evaluate("go('search')")
        self.page.evaluate("document.getElementById('searchInput').value = 'B738'; runSearch()")
        self.page.wait_for_timeout(100)
        self.page.evaluate("srchPreset('today')")
        self.page.wait_for_timeout(100)
        _, qs = [c for c in self.site.calls if c[0] == "/api/search"][-1]
        self.assertEqual(qs.get("preset"), ["today"])
        self.assertNotIn("from_ts", qs)


class TestAircraftFlightReplay(BrowserCase):
    """v3.4.198: the aircraft page's Flights list and the replay of one flight."""
    NOW = 1781542800          # BrowserCase.START
    A = NOW - 2 * 3600        # today: took off KXMP, out of range for 14 min mid-flight
    B = NOW - 26 * 3600       # yesterday: an overflight

    def setUp(self):
        super().setUp()
        self.site.api["/api/aircraft/A00002"] = {
            "icao": "A00002", "first_seen_at": self.B, "last_seen_at": self.A + 1500,
            "sighting_count": 40, "recent_sightings": [], "callsigns": []}
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 1, "sightings": [
            {"seen_at": self.A + 60, "callsign": "EXA210", "altitude": 3000, "speed": 200, "lat": 40, "lon": -90}]}
        self.site.api["/api/aircraft/A00002/positions"] = self.positions
        self.site.api["/api/aircraft/A00002/flights"] = self.flights
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()

    def fixes(self, start):
        if start == self.A:   # 20 fixes, a 14-minute gap after the 10th
            return ([[start + i * 30, 40 + i / 100, -90 + i / 100, 1000 + i * 500, 200 + i] for i in range(10)]
                    + [[start + 270 + 840 + i * 30, 40.2 + i / 100, -89.8 + i / 100, 24000, 440] for i in range(10)])
        return [[start + i * 30, 41, -91 + i / 50, 34000, 460] for i in range(30)]

    hold = False

    def positions(self, req):
        q = parse_qs(urlparse(req.url).query)
        if self.hold and "since" not in q:
            return HOLD
        if "since" in q:
            pts = self.fixes(int(q["since"][0]))
        else:
            pts = self.fixes(self.A) + self.fixes(self.B)
        return {"ok": True, "window": q.get("window", ["24h"])[0], "count": len(pts), "truncated": False,
                "receiver": {"lat": 40, "lon": -90}, "positions": pts}

    def flights(self, req):
        win = parse_qs(urlparse(req.url).query)["window"][0]
        a = {"start": self.A, "end": self.fixes(self.A)[-1][0], "fixes": 20, "callsign": "EXA210",
             "max_alt": 24000, "longest_gap": 870,
             "events": [{"kind": "takeoff", "airport": "KXMP", "runway": "18", "at": self.A + 30,
                         "until": self.A + 30, "count": 1, "name": "Example Regional"}]}
        b = {"start": self.B, "end": self.B + 29 * 30, "fixes": 30, "callsign": "EXA488",
             "max_alt": 34000, "longest_gap": 30, "events": []}
        return {"ok": True, "icao": "A00002", "window": win, "truncated": False,
                "flights": [a] if win == "24h" else [a, b]}

    def calls(self, path):
        return [q for p, q in self.site.calls if p == path]

    def test_the_list_shows_each_flight_and_what_it_did(self):
        self.open("/aircraft/A00002")
        rows = self.page.locator("#flList .fl-row")
        self.assertEqual(rows.count(), 1)
        self.assertIn("EXA210", rows.first.inner_text())
        self.assertIn("Took off KXMP · runway 18", rows.first.inner_text())
        self.page.click(".win-btn[data-win='7d']")
        self.page.wait_for_timeout(200)
        self.assertEqual(self.page.locator("#flList .fl-row").count(), 2)
        self.assertEqual(self.page.locator("#flList .fl-day").count(), 2)
        self.assertIn("Overflight", self.page.locator("#flList .fl-row").nth(1).inner_text())
        self.assertEqual(self.errors, [])

    def test_picking_a_flight_shows_it_alone_and_plays_it(self):
        self.open("/aircraft/A00002")
        self.page.click("#flList .fl-row")
        self.page.wait_for_timeout(200)
        self.assertEqual(self.calls("/api/aircraft/A00002/positions")[-1],
                         {"since": [str(self.A)], "until": [str(self.fixes(self.A)[-1][0])]})
        for sel in ("#flPanel", "#flPlaybar", "#flProfile", "#flShowAll"):
            self.assertTrue(self.page.is_visible(sel), sel)
        self.assertIn("EXA210", self.text("#flPanel .fl-title"))
        self.assertFalse(self.page.evaluate("_posMapState.map.hasLayer(_posMapState.tracksLayer)"))
        self.assertIn("flight=%d" % self.A, self.page.url)
        before = self.text("#flT")
        self.advance(3000, step=100)
        self.assertNotEqual(self.text("#flT"), before)
        self.assertGreater(int(self.page.input_value("#flRange")), 0)
        self.assertEqual(self.errors, [])

    def test_an_out_of_range_stretch_says_so(self):
        self.open("/aircraft/A00002")
        self.page.click("#flList .fl-row")
        self.page.wait_for_timeout(200)
        self.page.click("#flPlay")      # pause
        # the gap plays as 60 s between 270 s and 330 s of the 600 s replay
        self.page.evaluate("flSeek(300 / _fl.sel.v[_fl.sel.v.length - 1])")
        self.assertIn("out of range for 14 min", self.text("#flA"))
        self.page.evaluate("flSeek(0.05)")
        self.assertRegex(self.text("#flA"), r"\d ft")
        self.assertRegex(self.text("#flS"), r"\d+ kt")

    def test_show_all_flights_goes_back_to_the_overview(self):
        self.open("/aircraft/A00002?flight=%d" % (self.A + 100))
        self.page.wait_for_timeout(200)
        self.assertTrue(self.page.is_visible("#flPanel"))
        self.page.click("#flShowAll")
        for sel in ("#flPanel", "#flPlaybar", "#flProfile", "#flShowAll"):
            self.assertFalse(self.page.is_visible(sel), sel)
        self.assertTrue(self.page.evaluate("_posMapState.map.hasLayer(_posMapState.tracksLayer)"))
        self.assertNotIn("flight=", self.page.url)
        self.assertEqual(self.page.locator("#flList .fl-row.sel").count(), 0)
        self.assertEqual(self.text("#mapMeta"), "50 positions")

    def test_a_flight_link_waits_for_the_map_when_the_list_comes_first(self):
        self.hold = True
        self.open("/aircraft/A00002?flight=%d" % (self.A + 100))
        self.assertEqual(self.page.locator("#flList .fl-row").count(), 1)
        self.assertFalse(self.page.is_visible("#flPanel"))
        self.hold = False
        self.site.release(self.positions)
        self.page.wait_for_timeout(300)
        self.assertIn("EXA210", self.text("#flPanel .fl-title"))
        self.assertEqual(self.errors, [])

    def test_without_a_receiver_location_there_are_no_flight_links(self):
        self.site.api["/api/aircraft/A00002/positions"] = {"ok": True, "receiver": None, "count": 0,
                                                           "truncated": False, "positions": []}
        self.open("/aircraft/A00002")
        self.assertEqual(self.page.locator("#sightingsTableWrap a.sg-fl").count(), 1)
        self.assertFalse(self.page.is_visible("#sightingsTableWrap a.sg-fl"))

    def test_a_flight_link_opens_the_window_that_holds_it_with_that_flight(self):
        self.open("/aircraft/A00002?flight=%d" % (self.B + 300))
        self.page.wait_for_timeout(200)
        self.assertIn("active", self.page.get_attribute(".win-btn[data-win='7d']", "class"))
        self.assertIn("EXA488", self.text("#flPanel .fl-title"))
        self.assertIn("sel", self.page.locator("#flList .fl-row").nth(1).get_attribute("class"))

    def test_the_sightings_link_shows_that_flight(self):
        self.open("/aircraft/A00002")
        self.page.click("#sightingsTableWrap a.sg-fl")
        self.page.wait_for_timeout(200)
        self.assertIn("EXA210", self.text("#flPanel .fl-title"))
        self.assertEqual(self.errors, [])

    def test_another_window_goes_back_to_every_flight(self):
        self.open("/aircraft/A00002")
        self.page.click("#flList .fl-row")
        self.page.wait_for_timeout(200)
        self.page.click(".win-btn[data-win='30d']")
        self.page.wait_for_timeout(200)
        self.assertFalse(self.page.is_visible("#flPanel"))
        self.assertTrue(self.page.evaluate("_posMapState.map.hasLayer(_posMapState.tracksLayer)"))

    def test_a_stretch_without_positions_is_listed_but_cannot_be_played(self):
        self.site.api["/api/aircraft/A00002/flights"] = {
            "ok": True, "icao": "A00002", "window": "24h", "truncated": False, "flights": [
                {"start": self.A, "end": self.A + 600, "sightings": 12, "fixes": 0, "callsign": "EXA210",
                 "max_alt": 24000, "longest_gap": 60, "events": []}]}
        self.open("/aircraft/A00002")
        self.assertIn("sent no position", self.text("#flList .fl-row"))
        self.assertTrue(self.page.is_disabled("#flList .fl-row"))
        asked = len(self.calls("/api/aircraft/A00002/positions"))
        self.page.evaluate("t => openFlightAt(t)", self.A + 60)     # a sighting's ▶
        self.page.wait_for_timeout(200)
        self.assertEqual(len(self.calls("/api/aircraft/A00002/positions")), asked)
        self.assertFalse(self.page.is_visible("#flPanel"))
        self.assertEqual(self.errors, [])


class TestFlightCounts(BrowserCase):
    """v3.4.210: how many flights the sightings make up, under every sightings number,
    which stay as they were."""
    T = 1781542800 - 90000

    def aircraft_page(self, **detail):
        self.site.api["/api/aircraft/A00002"] = dict({
            "icao": "A00002", "first_seen_at": self.T, "last_seen_at": self.T, "sighting_count": 277,
            "recent_sightings": [], "callsigns": []}, **detail)
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.site.api["/api/status"] = _status()
        self.open("/aircraft/A00002")
        return " ".join(self.text(".metrics-grid .metric-card:first-child").split()).lower()

    def test_the_aircraft_page_keeps_its_sightings_and_adds_the_flights(self):
        self.assertEqual(self.aircraft_page(mode="full", flight_count=14, flight_count_pct=100),
                         "sightings 277 on 14 flights")

    def test_one_flight_on_the_page_of_a_plane_seen_a_few_times(self):
        self.assertEqual(self.aircraft_page(mode="sparse", sighting_count=7, flight_count=1, flight_count_pct=100),
                         "sightings 7 on 1 flight")

    def test_while_the_history_is_being_counted_it_says_how_far(self):
        self.assertEqual(self.aircraft_page(mode="full", flight_count=None, flight_count_pct=40),
                         "sightings 277 counting flights… 40%")

    def lists(self, flights, **window):
        plane = {"callsign": "DEMO1", "aircraft_type": "C17", "type_desc": "Boeing C-17A Globemaster III",
                 "seen_at": self.T}
        rows = [dict(plane, icao="AE0001", sighting_count=72, flight_count=flights[0]),
                dict(plane, icao="AE0002", sighting_count=1200, flight_count=flights[1])]
        self.site.api["/api/live"] = _aircraft(0)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/military"] = {"special_aircraft": {}, "aircraft": [
            {"icao": r["icao"], "latest": r, "sighting_count": r["sighting_count"]} for r in rows]}
        self.site.api["/api/watchlist"] = {"aircraft": [
            {"icao": r["icao"], "latest": dict(r, watchlist_label="Demo")} for r in rows]}
        self.site.api["/api/search"] = {"ok": True, "total_count": 1, "rows": [dict(
            _rows("A00003")[0], sighting_count=279, flight_count=flights[0], **window)]}
        self.open("/")
        self.advance(1000)

    def shown(self, tab):
        self.page.evaluate("t => go(t)", tab)
        self.page.wait_for_selector(f"#p-{tab} .row-card")
        cells = self.page.evaluate("""t => [...document.querySelectorAll('#p-' + t + ' .row-card')].map(r =>
            [r.querySelector('.sighting-count').textContent, (r.querySelector('.flight-count') || {}).textContent || ''])""", tab)
        return self.text(f"#p-{tab} .stats-bar"), sorted(cells)

    def chip(self):
        self.page.evaluate("go('search')")
        self.page.fill("#searchInput", "demo")
        self.page.evaluate("runSearch()")
        self.page.wait_for_selector("#p-search .sightings-chip")
        return self.page.evaluate("[...document.querySelector('#p-search .sightings-chip').childNodes].map(n => n.textContent)")

    def test_the_lists_keep_their_sightings_and_add_the_flights(self):
        self.lists((3, 1))
        for tab in ("military", "watchlist"):
            self.assertEqual(self.shown(tab), ("2 unique aircraft · 1,272 total sightings on 4 flights",
                                               [["(1200)", "1 flight"], ["(72)", "3 flights"]]), tab)
        self.assertEqual(self.chip(), ["279 sightings", "3 flights"])
        self.assertEqual(self.errors, [])

    def test_search_in_a_date_range_shows_the_flights_in_it(self):
        self.lists((9, 1), window_sightings=61, window_flights=2)
        self.assertEqual(self.chip(), ["61 in range", "2 flights"])

    def test_nothing_is_added_until_the_history_is_counted(self):
        self.lists((None, None))
        for tab in ("military", "watchlist"):
            self.assertEqual(self.shown(tab), ("2 unique aircraft · 1,272 total sightings",
                                               [["(1200)", ""], ["(72)", ""]]), tab)
        self.assertEqual(self.chip(), ["279 sightings"])


class TestAircraftPageRaces(BrowserCase):
    ROWS = {"seen_at": [1, 2, 3], "altitude": [3, 1, 2]}

    def setUp(self):
        super().setUp()
        self.hold_sightings = False
        self.hold_window = None
        self.site.api["/api/aircraft/A00001"] = {
            "icao": "A00001", "first_seen_at": 1700000000, "last_seen_at": 1700000000,
            "sighting_count": 3, "recent_sightings": [], "callsigns": []}
        self.site.api["/api/all/drill"] = self.sightings
        self.site.api["/api/aircraft/A00001/positions"] = self.positions
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()

    def sightings(self, req, hold=True):
        if hold and self.hold_sightings:
            return HOLD
        qs = parse_qs(urlparse(req.url).query)
        order = qs["order"][0]
        limit = int(qs["limit"][0])
        ids = self.ROWS.get(order, self.ROWS["seen_at"])
        return {"ok": True, "total_count": 3, "sightings": [
            {"seen_at": 1700000000 + i, "callsign": f"O{order}", "altitude": i * 100,
             "speed": 1, "lat": 40, "lon": -90} for i in ids[:limit]]}

    def positions(self, req, hold=True):
        window = parse_qs(urlparse(req.url).query)["window"][0]
        if hold and window == self.hold_window:
            return HOLD
        n = {"24h": 2, "7d": 5}.get(window, 1)
        return {"ok": True, "window": window, "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"},
                "count": n, "truncated": False,
                "positions": [[1700000000 + i, 40 + i / 100, -90, 12000] for i in range(n)]}

    def test_sorting_while_a_page_loads_still_sorts(self):
        self.hold_sightings = True
        self.open("/aircraft/A00001")
        self.hold_sightings = False
        self.page.evaluate("srtSightings('altitude')")
        self.page.wait_for_timeout(100)
        self.site.release(lambda req: self.sightings(req, hold=False))
        self.page.wait_for_timeout(150)
        self.assertEqual(self.page.evaluate("_sightingsState.rows[0].callsign"), "Oaltitude")

    def test_changing_page_size_while_a_page_loads_still_applies(self):
        self.hold_sightings = True
        self.open("/aircraft/A00001")
        self.hold_sightings = False
        self.page.evaluate("""() => {
            const s = document.getElementById('sightingsPageSize');
            const o = document.createElement('option'); o.value = '2'; s.appendChild(o);
            s.value = '2'; onSightingsPageSizeChange(); }""")
        self.page.wait_for_timeout(100)
        self.site.release(lambda req: self.sightings(req, hold=False))
        self.page.wait_for_timeout(150)
        self.assertEqual(self.page.evaluate("_sightingsState.rows.length"), 2)

    def test_double_load_more_is_one_page(self):
        self.open("/aircraft/A00001")
        self.page.evaluate("() => { _sightingsState.pageSize = 2; _sightingsState.offset = 0; _sightingsState.rows = []; }")
        self.page.evaluate("fetchSightings()")
        self.page.wait_for_timeout(100)
        self.hold_sightings = True
        self.page.evaluate("loadMoreSightings(); loadMoreSightings();")
        self.page.wait_for_timeout(100)
        self.assertEqual(len(self.site.held), 1)

    def test_a_late_trail_for_the_old_window_is_ignored(self):
        self.open("/aircraft/A00001")
        self.page.wait_for_timeout(200)
        self.hold_window = "30d"
        self.page.click(".win-btn[data-win='30d']")
        self.page.wait_for_timeout(100)
        self.page.click(".win-btn[data-win='7d']")
        self.page.wait_for_timeout(150)
        shown = self.text("#mapMeta")
        self.site.release(lambda req: self.positions(req, hold=False))
        self.page.wait_for_timeout(150)
        self.assertEqual(self.text("#mapMeta"), shown)
        self.assertRegex(shown, r"\b5\b")


class TestRoutesOnlyWithALivePosition(BrowserCase):
    """The callsign→route data is often wrong, so the server checks a route
    against where the plane is and hides one that doesn't fit. A page asks only
    when it has a live position to check against: the aircraft page for a plane
    that isn't being received, and the board for a contact without a position,
    show no route and don't ask."""

    ROUTE = {"found": True, "airline": "Example Air", "current_leg": None,
             "airports": [{"icao": "KAAA", "name": "Alpha"}, {"icao": "KBBB", "name": "Bravo"}]}

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(1)              # A00001 / DEMO1 has a position
        self.site.api["/api/status"] = _status()
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.site.api["/api/callsign/DEMO1/route"] = self.ROUTE
        self.site.api["/api/callsign/DEMO42/route"] = self.ROUTE
        for icao, cs in (("A00001", "DEMO1"), ("A00042", "DEMO42")):
            self.site.api[f"/api/aircraft/{icao}"] = {
                "icao": icao, "first_seen_at": 1700000000, "last_seen_at": 1700000000,
                "sighting_count": 3, "recent_sightings": [], "callsigns": [cs],
                "last_callsign": cs}

    def route_line(self):
        return self.page.evaluate("""() => { const l = document.getElementById('routeLine');
            return l && l.style.display !== 'none' ? l.textContent : null; }""")

    def test_a_plane_being_received_shows_its_checked_route(self):
        self.open("/aircraft/A00001")
        self.page.wait_for_timeout(400)
        self.assertEqual(self.site.count("/api/callsign/DEMO1/route"), 1)
        self.assertIn("KAAA", self.route_line() or "")

    def test_the_sightings_list_shows_looked_up_routes(self):
        # v3.4.171: rows of a flight FlightAware confirmed carry its route.
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 2, "sightings": [
            {"seen_at": 1700000000, "callsign": "DEMO1", "altitude": 36000, "speed": 450, "lat": 40, "lon": -90,
             "route": {"origin": "KBOS", "dest": "KDEN", "source": "flightaware"}},
            {"seen_at": 1699990000, "callsign": "DEMO9", "altitude": 34000, "speed": 440, "lat": 40, "lon": -90}]}
        self.open("/aircraft/A00001")
        self.page.wait_for_timeout(500)
        rows = self.page.evaluate("[...document.querySelectorAll('.row-card.sightings-grid')].map(r => r.textContent)")
        self.assertEqual(len(rows), 2)
        self.assertIn("KBOS → KDEN", rows[0])
        self.assertIn("FA", rows[0])
        self.assertNotIn("→", rows[1])
        self.assertIn("ROUTE", self.text(".row-grid-header.sightings-grid").upper())

    def test_a_plane_not_being_received_shows_no_route(self):
        self.open("/aircraft/A00042")
        self.page.wait_for_timeout(400)
        self.assertEqual(self.site.count("/api/callsign/DEMO42/route"), 0)
        self.assertIsNone(self.route_line())

    def queries(self, path):
        return [q for p, q in self.site.calls if p == path]

    def test_the_aircraft_page_asks_flightaware_and_labels_its_route(self):
        self.site.api["/api/callsign/DEMO1/route"] = dict(self.ROUTE, source="flightaware",
                                                          departed_at=1700000000, arrives_at=1700009000)
        self.open("/aircraft/A00001")
        self.page.wait_for_timeout(400)
        self.assertEqual(self.queries("/api/callsign/DEMO1/route")[0].get("fa"), ["1"])
        self.assertIn("FlightAware", self.route_line() or "")

    def test_the_map_panel_shows_a_flightaware_routes_label_and_times(self):
        self.site.api["/api/callsign/DEMO1/route"] = dict(self.ROUTE, source="flightaware",
                                                          departed_at=1700000000, arrives_at=1700009000)
        self.site.api["/api/ui-config"] = {}
        self.open("/")
        self.advance(1000)
        self.page.click("#bLive .row-card[data-icao='A00001']")
        self.advance(800, step=200)
        self.assertEqual(self.queries("/api/callsign/DEMO1/route")[-1].get("fa"), ["1"])
        times = self.text("#roTimes")
        self.assertRegex(times, r"^Departed .+ · arrives about .+$")
        self.assertIn("FlightAware", self.text("#roAirline"))
        title = self.page.get_attribute("#roAirline .ro-fa", "title")
        self.assertIn("Contains AeroAPI data © FlightAware LLC", title)

    def test_a_free_list_route_has_no_label_or_times(self):
        self.site.api["/api/ui-config"] = {}
        self.open("/")
        self.advance(1000)
        self.page.click("#bLive .row-card[data-icao='A00001']")
        self.advance(800, step=200)
        self.assertFalse(self.page.is_visible("#roTimes"))
        self.assertNotIn("FlightAware", self.text("#roAirline"))

    def test_the_boards_rows_only_use_routes_already_looked_up(self):
        self.open("/board?mode=board")
        self.advance(1000)
        self.page.evaluate("routeFor({callsign: 'DEMO1', lat: 40, lon: -90})")
        self.page.wait_for_timeout(200)
        asked = self.queries("/api/callsign/DEMO1/route")
        self.assertTrue(asked)
        self.assertTrue(all(q.get("fa") == ["cached"] for q in asked), asked)

    def test_opening_a_planes_details_on_the_board_asks_flightaware(self):
        self.site.api["/api/callsign/DEMO1/route"] = lambda req: dict(
            self.ROUTE, **({"source": "flightaware", "departed_at": 1700000000, "arrives_at": 1700009000}
                           if "fa=1" in req.url else {}))
        self.open("/board?mode=radar")
        self.advance(1000)
        self.page.evaluate("routeFor(LIVE.find(a => a.icao === 'A00001'))")
        self.page.wait_for_timeout(200)
        self.page.evaluate("openDetail('A00001')")
        self.advance(600, step=200)
        self.assertEqual(self.queries("/api/callsign/DEMO1/route")[-1].get("fa"), ["1"])
        detail = self.page.evaluate("document.querySelector('.dp-rt') && document.querySelector('.dp-rt').textContent")
        self.assertIn("FlightAware", detail or "")
        self.assertRegex(detail or "", r"Departed .+ · arrives about .+")

    def test_the_board_doesnt_ask_without_a_position(self):
        self.open("/board?mode=board")
        self.advance(1000)
        self.assertIsNone(self.page.evaluate("routeFor({callsign: 'DEMO42'})"))
        self.page.wait_for_timeout(100)
        self.assertEqual(self.site.count("/api/callsign/DEMO42/route"), 0)


class TestOwnerLines(BrowserCase):
    """v3.4.179: the map panel and the aircraft page add "Registered to" when the
    receiver's aircraft database names a different owner of record."""

    ENRICH = "/api/aircraft/A00001/enrich"

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/aircraft/A00001/photo"] = {"found": False}

    def panel(self, enrich):
        self.site.api[self.ENRICH] = enrich
        self.open("/")
        self.advance(1000)
        self.page.evaluate("openRadarOverlay('A00001')")
        self.advance(300)
        return self.page.inner_text("#roOwner")

    def test_the_panel_shows_both_names(self):
        text = self.panel({"owner": "Example Air", "registered_to": "EXAMPLE BANK NA TRUSTEE",
                           "registration": "N123EX"})
        self.assertEqual(text.split("\n"), ["OWNER / OPERATOR", "Example Air (N123EX)",
                                            "REGISTERED TO", "EXAMPLE BANK NA TRUSTEE"])

    def test_the_panel_shows_one_name_when_theres_one(self):
        text = self.panel({"owner": "EXAMPLE FLYING CLUB INC", "registered_to": "", "registration": "N123EX"})
        self.assertNotIn("REGISTERED TO", text.upper())
        self.assertIn("EXAMPLE FLYING CLUB INC (N123EX)", text)

    def page_lines(self, detail, enrich=None):
        self.site.api["/api/aircraft/A00001"] = dict({
            "icao": "A00001", "first_seen_at": 1700000000, "last_seen_at": 1700000000,
            "sighting_count": 1, "recent_sightings": [], "callsigns": []}, **detail)
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.site.api["/api/aircraft/A00001/positions"] = {
            "ok": True, "window": "24h", "count": 0, "truncated": False,
            "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"}, "positions": []}
        if enrich is not None:
            self.site.api[self.ENRICH] = enrich
        self.open("/aircraft/A00001", settle=600)
        return self.page.evaluate("""() => {
            const o = document.querySelector('#ownerLine .owner-name').textContent;
            const r = document.getElementById('registeredLine');
            return [o, r.style.display === 'none' ? null : r.querySelector('.owner-name').textContent]; }""")

    def test_the_aircraft_page_shows_both_names(self):
        self.assertEqual(self.page_lines({"registered_owner": "Example Air", "owner": "Example Air",
                                          "registered_to": "EXAMPLE BANK NA TRUSTEE"}),
                         ["Example Air", "EXAMPLE BANK NA TRUSTEE"])
        self.assertEqual(self.site.count(self.ENRICH), 0, "hexdb's name is known: no lookup")

    def test_the_aircraft_page_fills_both_lines_when_hexdb_answers(self):
        lines = self.page_lines({"registered_owner": "", "owner": "EXAMPLE BANK NA TRUSTEE", "registered_to": ""},
                                enrich={"registered_owner": "Example Air", "owner": "Example Air",
                                        "registered_to": "EXAMPLE BANK NA TRUSTEE"})
        self.assertEqual(lines, ["Example Air", "EXAMPLE BANK NA TRUSTEE"])

    def test_the_aircraft_page_hides_the_line_with_one_name(self):
        self.assertEqual(self.page_lines({"registered_owner": "Example Air", "owner": "Example Air",
                                          "registered_to": ""}), ["Example Air", None])


class TestAircraftSightingsFitOnPhones(BrowserCase):
    """v3.4.173: the Sightings list's six columns need 769 px, so on a narrower
    screen each row takes two lines instead of the page scrolling sideways."""

    def setUp(self):
        super().setUp()
        from datetime import datetime
        now = int(datetime.fromisoformat(self.START).timestamp())
        self.site.api["/api/live"] = {"aircraft": [], "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"}}
        self.site.api["/api/status"] = _status()
        self.site.api["/api/aircraft/A00001"] = {
            "icao": "A00001", "first_seen_at": now - 3 * 86400, "last_seen_at": now - 90000,
            "sighting_count": 2, "recent_sightings": [], "callsigns": ["DEMO1"], "last_callsign": "DEMO1"}
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 2, "sightings": [
            {"seen_at": now - 90000, "callsign": "DEMO1", "altitude": 36000, "speed": 450, "lat": 40.5, "lon": -90.5,
             "route": {"origin": "KBOS", "dest": "KDEN", "source": "flightaware"}},
            {"seen_at": now - 3 * 86400, "callsign": "DEMO1", "altitude": 34000, "speed": 440, "lat": 40.5,
             "lon": -90.5}]}

    def layout(self, width):
        self.page.set_viewport_size({"width": width, "height": 900})
        self.open("/aircraft/A00001", settle=600)
        return self.page.evaluate("""() => {
            const d = document.documentElement, row = document.querySelector('.row-card.sightings-grid');
            const cells = [...row.children].map(c => c.getBoundingClientRect());
            return {scroll: d.scrollWidth, client: d.clientWidth, right: Math.max(...cells.map(r => r.right)),
                    lines: new Set(cells.map(r => Math.round(r.top))).size, text: row.textContent}; }""")

    def test_a_phone_shows_every_column_without_scrolling_sideways(self):
        for width in (360, 390, 768):
            got = self.layout(width)
            self.assertEqual(got["scroll"], got["client"], f"page scrolls sideways at {width} px")
            self.assertLessEqual(got["right"], got["client"], f"a cell is off screen at {width} px")
            self.assertEqual(got["lines"], 2, f"rows should take two lines at {width} px")
            for part in ("DEMO1", "KBOS → KDEN", "36,000", "450"):
                self.assertIn(part, got["text"])
        self.assertEqual(self.errors, [])

    def test_a_wide_screen_keeps_one_line_a_row(self):
        got = self.layout(1180)
        self.assertEqual(got["lines"], 1)
        self.assertEqual(got["scroll"], got["client"])

    def test_one_day_ago_is_singular(self):
        self.layout(1180)
        # The cell's own text; the ▶ after it is the link to that flight (3.4.198).
        times = self.page.evaluate("[...document.querySelectorAll('.row-card.sightings-grid')].map(r => r.children[0].firstChild.textContent)")
        self.assertEqual(times, ["1 day ago", "3 days ago"])


class TestStatsDrillSurvivesRefresh(BrowserCase):
    STATS = {"enabled": True, "timezone": "UTC", "cards": {"unique_today": 5},
             "groups": [{"id": "g", "label": "G", "cards": ["unique_today"]}]}
    DRILL = {"card": "unique_today", "total_count": 1, "count": 1, "rows": [
        {"icao": "A00001", "callsign": "DEMO1", "aircraft_type": "B738", "hits": 3,
         "value": 3, "first_seen_at": 1700000000, "last_seen_at": 1700000000}]}

    def setUp(self):
        super().setUp()
        self.site.api["/api/stats"] = self.STATS
        self.site.api["/api/stats/drill"] = self.DRILL
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.open("/")
        self.page.evaluate("go('stats')")
        self.page.wait_for_selector(".stat-card.drillable")

    def refresh(self):
        self.page.evaluate("fetchStats()")
        self.page.wait_for_timeout(150)

    def test_an_open_drill_stays_open(self):
        self.page.click(".stat-card.drillable")
        self.page.wait_for_selector(".drill-panel-row .drill-grid")
        self.page.evaluate("document.querySelector('.drill-panel-row').dataset.mark = 'same'")
        self.refresh()
        self.assertEqual(self.page.evaluate(
            "document.querySelector('.drill-panel-row')?.dataset.mark"), "same")
        self.assertEqual(self.page.locator(".stat-card.drill-source").count(), 1)
        self.page.keyboard.press("Escape")
        self.assertEqual(self.page.locator(".drill-panel-row").count(), 0)

    def test_a_drill_still_loading_fills_in(self):
        self.site.api["/api/stats/drill"] = lambda req: HOLD
        self.page.click(".stat-card.drillable")
        self.page.wait_for_selector(".drill-panel-row")
        self.refresh()
        self.site.release(self.DRILL)
        self.page.wait_for_selector(".drill-panel-row .drill-grid", timeout=3000)
        self.assertEqual(self.page.locator(".drill-panel-row .drill-loading").count(), 0)

    def test_a_card_thats_gone_takes_its_drill_with_it(self):
        self.page.click(".stat-card.drillable")
        self.page.wait_for_selector(".drill-panel-row .drill-grid")
        self.site.api["/api/stats"] = dict(self.STATS, cards={"military_today": 1},
                                           groups=[{"id": "g", "label": "G", "cards": ["military_today"]}])
        self.refresh()
        self.assertEqual(self.page.locator(".drill-panel-row").count(), 0)
        self.assertEqual(self.errors, [])


class _WatchlistEditPage(BrowserCase):
    """v3.4.201: a Watchlist pill opens its Edit window (/api/watchlist/update).
    Entries, hexes and callsigns invented."""
    VIEWPORT = None

    ENTRIES = [{"callsign": "EXA123", "label": "Example Air"},
               {"icao": "A0B1C2", "label": "Test hex"},
               {"tail": "N0EXMP", "label": "Demo Cessna", "tail_status": "found", "tail_icaos": ["A2B3C4"]},
               {"model": "Cirrus", "label": "Any Cirrus"},
               {"callsign": "SMPL", "label": "SMPL"}]
    LIVE = [{"icao": "A0E1F2", "callsign": "EXA123"}, {"icao": "A0E2A7", "callsign": "EXA88"},
            {"icao": "A4E5F6", "callsign": "EXAMPL1"}, {"icao": "A0B1C2", "callsign": "DEMO7"},
            {"icao": "A2B3C4", "callsign": "N0EXMP"},
            {"icao": "A3D4E5", "callsign": "SMPL21", "aircraft_type": "S22T", "type_desc": "CIRRUS SR-22 Turbo"}]

    def setUp(self):
        super().setUp()
        if self.VIEWPORT:
            self.page.set_viewport_size(self.VIEWPORT)
        self.posted = []

        def update(req):
            self.posted.append(json.loads(req.post_data))
            return self.answer
        self.answer = {"status": "updated", "entry": {"label": "Example Air", "callsign": "EXA"},
                       "history_moved": 0, "history_shared": False, "history_error": None}
        self.site.api["/api/watchlist/entries"] = {"entries": [dict(e) for e in self.ENTRIES]}
        self.site.api["/api/watchlist/update"] = update
        self.site.api["/api/watchlist/history/count"] = {"count": 142}
        self.site.api["/api/watchlist"] = {"aircraft": []}
        self.site.api["/api/military"] = {"aircraft": [], "special_aircraft": {}}
        self.site.api["/api/status"] = _status()
        self.site.api["/api/live"] = {"aircraft": [dict(a, lat=40.1, lon=-90.1) for a in self.LIVE],
                                      "receiver": {"lat": 40.0, "lon": -90.0, "distance_unit": "mi"},
                                      "last_updated": 1700000000}
        self.open("/")
        self.advance(1000)
        self.page.evaluate("go('watchlist')")
        self.page.wait_for_selector("#wlChips .chip.editable")

    def pill(self, label):
        self.page.click(f"#wlChips .chip.editable:has(span:text-is('{label}'))")
        self.page.wait_for_timeout(100)

    def type_id(self, text):
        self.page.fill("#wleId", text)
        self.page.wait_for_timeout(50)

    def shown(self, sel):
        return self.page.is_visible(sel)


class TestWatchlistEdit(_WatchlistEditPage):

    def test_a_pill_opens_its_entry_filled_in(self):
        self.pill("Example Air")
        self.assertTrue(self.page.evaluate("document.getElementById('wlEditModal').classList.contains('on')"))
        self.assertEqual(self.text("#wleSub"), "callsign: EXA123")
        self.assertEqual(self.page.input_value("#wleId"), "EXA123")
        self.assertEqual(self.page.input_value("#wleLabel"), "Example Air")
        self.assertEqual(self.text("#wleSeg button.on"), "Callsign")
        self.assertTrue(self.page.is_disabled("#wleSave"), "nothing changed yet")
        self.assertEqual(self.text("#wleMatches"), "1 in range now: EXA123")
        self.assertEqual(self.errors, [])

    def test_a_shorter_prefix_shows_what_it_catches_and_saves(self):
        self.pill("Example Air")
        self.type_id("exa")
        self.assertEqual(self.text("#wleMatches"), "3 in range now: EXA123, EXA88, EXAMPL1")
        self.assertIn("EXA matches EXA123", self.text("#wleHint"))
        before = self.site.count("/api/watchlist/entries")
        self.page.click("#wleSave")
        self.advance(400, step=200)
        self.assertEqual(self.posted, [{"old_id_type": "callsign", "old_identifier": "EXA123",
                                        "id_type": "callsign", "identifier": "EXA", "label": "Example Air"}])
        self.assertFalse(self.page.evaluate("document.getElementById('wlEditModal').classList.contains('on')"))
        self.assertGreater(self.site.count("/api/watchlist/entries"), before, "the pills reload")

    def test_renaming_says_the_past_sightings_move(self):
        self.pill("Example Air")
        self.page.fill("#wleLabel", "Example Air (all)")
        self.page.wait_for_timeout(50)
        self.assertEqual(self.text("#wleHist"), "142 past sightings are saved under “Example Air”. "
                                                 "Saving moves them to “Example Air (all)”, so the history stays together.")
        self.assertFalse(self.page.is_disabled("#wleSave"))

    def test_a_label_another_entry_uses_says_its_sightings_stay(self):
        self.site.api["/api/watchlist/entries"] = {"entries": [
            {"tail": "N0EXMP", "label": "Club"}, {"tail": "N0DEMO", "label": "Club"}]}
        self.page.evaluate("loadWLChips()")
        self.page.wait_for_timeout(150)
        self.page.click("#wlChips .chip.editable >> nth=0")
        self.page.fill("#wleLabel", "Mine")
        self.page.wait_for_timeout(50)
        self.assertIn("which another entry also uses, so they stay there", self.text("#wleHist"))

    def test_a_wildcard_or_a_duplicate_is_refused_before_saving(self):
        self.pill("Example Air")
        self.type_id("EXA*")
        self.assertIn("No wildcards needed", self.text("#wleErr"))
        self.assertFalse(self.shown("#wleMatches"))
        self.assertTrue(self.page.is_disabled("#wleSave"))
        self.page.click("#wleSeg button[data-t=icao]")
        self.type_id("a0b1c2")
        self.assertEqual(self.text("#wleErr"), "Already in the watchlist as “Test hex”.")
        self.assertTrue(self.page.is_disabled("#wleSave"))
        self.assertEqual(self.posted, [])

    def test_a_refusal_from_the_server_shows_in_the_window(self):
        self.answer = (409, json.dumps({"error": "Already in the watchlist as “Elsewhere”"}))
        self.pill("Example Air")
        self.type_id("EXA1")
        self.page.click("#wleSave")
        self.advance(400, step=200)
        self.assertEqual(self.text("#wleErr"), "Already in the watchlist as “Elsewhere”")
        self.assertTrue(self.page.evaluate("document.getElementById('wlEditModal').classList.contains('on')"))

    def test_the_x_still_removes_and_remove_in_the_window_too(self):
        self.page.click("#wlChips .chip.editable:has(span:text-is('Test hex')) .chip-x")
        self.page.wait_for_timeout(150)
        self.assertTrue(self.page.evaluate("document.getElementById('rmWlModal').classList.contains('on')"))
        self.assertFalse(self.page.evaluate("document.getElementById('wlEditModal').classList.contains('on')"))
        self.page.evaluate("closeRmWl()")
        self.pill("Test hex")
        self.page.click(".wle-remove")
        self.page.wait_for_timeout(150)
        self.assertTrue(self.page.evaluate("document.getElementById('rmWlModal').classList.contains('on')"))
        self.assertIn("A0B1C2", self.text("#rmWlSub"))

    def test_the_keyboard_opens_and_closes_it(self):
        self.page.focus("#wlChips .chip.editable >> nth=0")
        self.page.keyboard.press("Enter")
        self.page.wait_for_timeout(100)
        self.assertTrue(self.page.evaluate("document.getElementById('wlEditModal').classList.contains('on')"))
        self.page.keyboard.press("Escape")
        self.assertFalse(self.page.evaluate("document.getElementById('wlEditModal').classList.contains('on')"))

    def test_tail_and_model_entries_check_whats_in_range(self):
        self.pill("Demo Cessna")
        self.assertEqual(self.text("#wleMatches"), "1 in range now: N0EXMP")
        self.type_id("N0DEMO")
        self.assertIn("once it has looked up the tail", self.text("#wleMatches"))
        self.page.evaluate("closeEditWl()")
        self.pill("Any Cirrus")
        self.assertEqual(self.text("#wleMatches"), "1 in range now: SMPL21")

    def test_a_label_that_was_the_identifier_follows_it(self):
        self.pill("SMPL")
        self.type_id("smp")
        self.assertEqual(self.page.input_value("#wleLabel"), "SMP")


class TestWatchlistEditOnPhones(_WatchlistEditPage):
    VIEWPORT = {"width": 390, "height": 844}

    def test_the_window_fits_a_phone(self):
        self.pill("Example Air")
        self.assertFalse(self.page.evaluate("document.documentElement.scrollWidth > innerWidth"))
        box = self.page.query_selector("#wlEditModal .modal").bounding_box()
        self.assertLessEqual(box["x"] + box["width"], 390)
        tops = self.page.evaluate("[...document.querySelectorAll('#wleSeg button')].map(b => b.getBoundingClientRect().top)")
        self.assertEqual(len(set(round(t) for t in tops)), 2, "the four types sit in two rows")
        self.assertTrue(self.page.is_visible("#wleSave"))


class TestWatchlistAlertInLiveMode(BrowserCase):
    """Trigger "live" asks /api/live's is_watchlist mark — the server's full
    matcher — not the page's hex-only wlIcaos set, so callsign and model
    entries light the tab too. Hexes and callsigns invented."""

    UNWATCHED = {"icao": "A00009", "callsign": "DEMO9", "altitude": 12000,
                 "speed": 300, "lat": 40.1, "lon": -90.1, "track": 90,
                 "is_watchlist": False}
    WATCHED = {"icao": "A00001", "callsign": "TEST123", "aircraft_type": "DASH8",
               "altitude": 8000, "speed": 240, "lat": 40.2, "lon": -90.2,
               "track": 45, "is_watchlist": True}

    def setUp(self):
        super().setUp()
        self.site.api["/api/ui-config"] = {"watchlist_alerts": {
            "enabled": True, "trigger": "live", "effect": "pulse_dot",
            "color": "#f59e0b"}}
        # A callsign entry and a model entry: wlIcaos gets no hexes from these.
        self.site.api["/api/watchlist/entries"] = {"entries": [
            {"callsign": "TEST123", "label": "Test flight"},
            {"model": "DASH8", "label": "Test model"}]}
        self.site.api["/api/watchlist"] = {"aircraft": []}
        self.site.api["/api/military"] = {"aircraft": [], "special_aircraft": {}}
        self.site.api["/api/status"] = _status()
        self.set_live(self.UNWATCHED)
        self.open("/")
        self.advance(1000)

    def set_live(self, *rows):
        self.site.api["/api/live"] = {
            "aircraft": [dict(r) for r in rows],
            "receiver": {"lat": 40.0, "lon": -90.0, "distance_unit": "mi"},
            "last_updated": 1700000000}

    def poll(self):
        self.page.evaluate("fetchLive()")
        self.page.wait_for_timeout(150)

    def alert_class(self):
        cls = self.page.get_attribute('.tab[data-t="watchlist"]', "class") or ""
        return next((c for c in cls.split() if c.startswith("wa-")), None)

    def test_a_watchlist_row_lights_the_tab_even_with_no_matching_hex(self):
        # A00001 is on no watchlist entry by hex or tail — the mark came from
        # the callsign/model matcher on the server.
        self.set_live(self.WATCHED, self.UNWATCHED)
        self.poll()
        self.assertEqual(self.alert_class(), "wa-pulse-dot")

    def test_rows_nobody_watches_leave_the_tab_quiet(self):
        self.set_live(self.UNWATCHED, dict(self.UNWATCHED, icao="A00010"))
        self.poll()
        self.assertIsNone(self.alert_class())

    def test_the_alert_clears_when_the_watched_aircraft_is_gone(self):
        self.set_live(self.WATCHED)
        self.poll()
        self.assertEqual(self.alert_class(), "wa-pulse-dot")
        self.set_live(self.UNWATCHED)
        self.poll()
        self.assertIsNone(self.alert_class())


class TestPerformanceTableSizesAreOptIn(BrowserCase):
    """v3.4.171: measuring every table's size reads the whole database, so the
    Performance page no longer waits for it — it offers the measurement, and
    once one exists it says when that was instead."""

    MEASURED = {"measured_at": 1781539200, "took_ms": 34_000}      # 11:00 on the page's day

    def open_perf(self, report, path="/performance"):
        self.site.api["/api/perf/diagnostics"] = report
        self.open(path)
        self.advance(1000)

    def test_a_normal_run_offers_the_measurement_instead_of_waiting_for_it(self):
        self.open_perf(_perf())
        body = self.text("#content")
        self.assertIn("Table sizes aren't measured in a normal run", body)
        self.assertIn("2.6 GB here, about 30 seconds", body)
        self.assertEqual(self.page.inner_text("#sizesBtn"), "Measure table sizes")

    def test_the_button_measures_and_the_page_then_says_when(self):
        self.open_perf(_perf())
        self.site.api["/api/perf/diagnostics"] = _perf(table_sizes=self.MEASURED)
        self.page.click("#sizesBtn")
        self.advance(1000, step=250)
        self.assertEqual(self.site.calls[-1], ("/api/perf/diagnostics", {"sizes": ["true"]}))
        body = self.text("#content")
        self.assertIn("Sizes measured today at", body)
        self.assertIn("(took 34 s)", body)
        self.assertEqual(self.errors, [])

    def test_measuring_keeps_the_legacy_flag_the_url_asked_for(self):
        self.open_perf(_perf(), path="/performance?include_legacy=true")
        self.page.click("#sizesBtn")
        self.advance(1000, step=250)
        self.assertEqual(self.site.calls[-1][1], {"include_legacy": ["true"], "sizes": ["true"]})

    def test_a_measurement_from_another_day_shows_its_date(self):
        self.open_perf(_perf(table_sizes={"measured_at": 1781539200 - 86_400, "took_ms": 30_500}))
        body = self.text("#content")
        self.assertIn("Sizes measured Jun 14", body)
        self.assertIn("(took 31 s)", body)
        self.assertNotIn("today at", body)

    def test_the_copied_report_says_whether_sizes_were_measured(self):
        self.open_perf(_perf())
        self.assertIn("Table sizes: not measured", self.page.evaluate("buildReportText(_lastReport)"))
        self.site.api["/api/perf/diagnostics"] = _perf(table_sizes=self.MEASURED)
        self.page.click("#sizesBtn")
        self.advance(1000, step=250)
        text = self.page.evaluate("buildReportText(_lastReport)")
        self.assertIn("Table sizes measured 2026-06-15 16:00:00 UTC (took 34 s)", text)


class TestPerformanceRecentSlowQueries(BrowserCase):
    """The slow-query diagnostic page is gone; its list lives on the
    Performance page. Two stubbed ring entries render as rows; an empty ring
    renders as one plain line. Endpoints, labels and rows invented."""

    # The page's clock sits at noon 2026-06-15 Central = 1781542800 UTC.
    NOW_MS = 1781542800_000

    def open_perf(self, entries):
        self.site.api["/api/perf/diagnostics"] = _perf()
        self.site.api["/api/diagnostics/slow-queries/recent"] = {
            "ok": True, "entries": entries, "capacity": 50}
        self.open("/performance")
        self.advance(1000)

    def test_two_stubbed_slow_entries_render_in_the_new_section(self):
        self.open_perf([
            {"duration_ms": 2300.0, "endpoint": "/api/all/drill",
             "label": "drill_select", "rows_returned": 4211,
             "ts_ms": self.NOW_MS - 40_000, "sql": "SELECT 1",
             "params": "(demo)", "plan": ["SCAN demo_index"]},
            {"duration_ms": 610.0, "endpoint": "/api/stats",
             "label": "stats_rollup", "rows_returned": 2,
             "ts_ms": self.NOW_MS - 90_000, "sql": "SELECT 2",
             "params": "(demo)", "plan": []},
        ])
        body = self.text("#recentBody")
        self.assertIn("drill_select", body)
        self.assertIn("stats_rollup", body)
        self.assertIn("2.3 s", body)
        self.assertIn("610 ms", body)
        self.assertEqual(self.errors, [])

    def test_an_empty_ring_shows_one_plain_line(self):
        self.open_perf([])
        self.assertEqual(
            self.text("#recentBody").strip(),
            "No query has taken 500 ms or more since Aerodrome started.")
        self.assertEqual(self.errors, [])


class TestNoPageErrors(BrowserCase):

    def test_pages_load_clean(self):
        self.site.api["/api/live"] = _aircraft(2)
        self.site.api["/api/status"] = _status()
        for path in ("/", "/board?mode=board", "/board?mode=radar", "/board?mode=hybrid", "/status"):
            with self.subTest(page=path):
                self.errors.clear()
                self.open(path)
                self.advance(6000)
                self.assertEqual(self.errors, [])


class TestUpdatesApplyWaitsForARestore(BrowserCase):
    # /api/maintenance/status reports restore.pending while a restore waits
    # for its restart; the server answers 409 restore_pending to an apply,
    # so the page must not offer one meanwhile.
    RESTORE = {"busy": None, "update": None, "update_pending": None, "config": None,
               "restore": {"pending": {"staged_at": 1700000000, "expires_at": 1700003600,
                                       "restart_failed": False, "waiting_for_restart": True,
                                       "source": "example-backup.zip",
                                       "backup_created_at_iso": "2026-01-01T12:00:00+00:00",
                                       "keep_current_config": False, "notes": "",
                                       "kind": "restore"},
                           "result": None}}
    IDLE = {"busy": None, "update": None, "update_pending": None, "config": None,
            "restore": {"pending": None, "result": None}}
    STAGED = {"available": True, "current_version": "3.4.150", "update_version": "3.4.151",
              "install_dir": "/opt/aerodrome",
              "sudoers": {"can_verify": True, "needs_refresh": False}}

    def setUp(self):
        super().setUp()
        self.site.api["/api/version"] = {"version": "3.4.150"}
        self.site.api["/api/updates/local/check"] = self.STAGED
        self.open("/updates")
        self.advance(1000)

    def test_a_waiting_restore_disables_apply_and_says_why(self):
        self.site.api["/api/maintenance/status"] = self.RESTORE
        self.page.evaluate("refreshMaintenance()")
        self.page.wait_for_timeout(100)
        self.assertTrue(self.page.evaluate("document.getElementById('btnApply').disabled"))
        self.assertIn("restart Aerodrome", self.text("#maintBusy"))

    def test_apply_is_free_again_once_nothing_waits(self):
        self.site.api["/api/maintenance/status"] = self.RESTORE
        self.page.evaluate("refreshMaintenance()")
        self.page.wait_for_timeout(100)
        self.site.api["/api/maintenance/status"] = self.IDLE
        self.page.evaluate("refreshMaintenance()")
        self.page.wait_for_timeout(100)
        self.assertFalse(self.page.evaluate("document.getElementById('btnApply').disabled"))
        self.assertEqual(self.page.locator("#maintBusy").count(), 0)


class TestUpdatesLocalNothingStaged(BrowserCase):
    # The Local update card only knows what's in update/, so with nothing there
    # it says so instead of claiming the install is up to date.
    def setUp(self):
        super().setUp()
        self.site.api["/api/version"] = {"version": "3.4.150"}
        self.site.api["/api/sudoers/status"] = {"can_verify": True, "needs_refresh": False}
        self.site.api["/api/maintenance/status"] = {
            "busy": None, "update": None, "update_pending": None, "config": None,
            "restore": {"pending": None, "result": None}}

    def card(self, staged, reason):
        self.site.api["/api/updates/local/check"] = {
            "available": False, "current_version": "3.4.150", "update_version": None,
            "staged": staged, "reason": reason,
            "preflight": {"ok": True, "problems": [], "message": None, "fix_command": None}}
        self.open("/updates")
        self.advance(1000)
        return self.text("#localBadge").strip().lower(), self.text("#localStatus")

    def test_nothing_staged(self):
        badge, note = self.card("none", "Nothing staged. To update, upload a release zip below, "
                                        "or copy one into update/ over SSH.")
        self.assertEqual(badge, "nothing staged")
        self.assertIn("Nothing staged.", note)

    def test_a_partial_copy_keeps_its_note(self):
        badge, note = self.card("partial", "No VERSION file in update/. "
                                           "Make sure you copied the full release contents.")
        self.assertEqual(badge, "up to date")
        self.assertIn("No VERSION file", note)


class TestUpdatesGithubCannotReadTheTag(BrowserCase):
    # A stored tag parse_version can't parse is not evidence of being up to
    # date — the card says it can't tell instead of claiming it is.
    def setUp(self):
        super().setUp()
        self.site.api["/api/version"] = {"version": "3.4.150"}
        self.site.api["/api/updates/local/check"] = {"available": False,
                                                     "current_version": "3.4.150"}
        self.site.api["/api/maintenance/status"] = {
            "busy": None, "update": None, "update_pending": None, "config": None,
            "restore": {"pending": None, "result": None}}

    def card_text(self, latest, unreadable):
        self.site.api["/api/updates/github/check"] = {
            "enabled": True, "poll_interval": "monthly", "running_version": "3.4.150",
            "latest_known": latest, "available": False, "latest_unreadable": unreadable,
            "last_check_ts": 1700000000, "last_check_result": "success",
            "last_check_error": None, "last_known_latest_ts": 1700000000,
            "release_url": None}
        self.open("/updates")
        self.advance(1000)
        return self.text("#githubUpdateStatus")

    def test_an_unreadable_tag_says_the_truth(self):
        t = self.card_text("v.3.4.53", True)
        self.assertIn("can't read", t)
        self.assertNotIn("latest version", t)

    def test_a_readable_older_tag_still_says_latest(self):
        self.assertIn("latest version", self.card_text("v3.4.53", False))



class TestUpdatesAutomatic(BrowserCase):
    """v3.4.180: the GitHub card's "Automatic updates" and "Last automatic" rows,
    and the "installs itself" line only when it really will."""
    NEXT = 1781596800          # 2026-06-16 03:00 in America/Chicago

    def setUp(self):
        super().setUp()
        self.site.api["/api/version"] = {"version": "3.4.150"}
        self.site.api["/api/updates/local/check"] = {"available": False, "current_version": "3.4.150"}
        self.site.api["/api/maintenance/status"] = {
            "busy": None, "update": None, "update_pending": None, "config": None,
            "restore": {"pending": None, "result": None}}

    def card(self, auto, available=True, width=1280):
        self.page.set_viewport_size({"width": width, "height": 900})
        self.site.api["/api/updates/github/check"] = {
            "enabled": True, "poll_interval": "monthly", "running_version": "3.4.150",
            "latest_known": "v3.4.151", "available": available, "latest_unreadable": False,
            "last_check_ts": 1781500000, "last_check_result": "success", "last_check_error": None,
            "last_known_latest_ts": 1781500000,
            "release_url": "https://github.example/releases/tag/v3.4.151" if available else None,
            "auto": auto}
        self.open("/updates")
        self.advance(1000)
        last = None if self.page.is_hidden("#githubAutoLast") else self.text("#githubAutoLast")
        return self.text("#githubAuto"), last, self.text("#githubUpdateStatus")

    def on(self, **kw):
        return dict({"enabled": True, "active": True, "day": "daily", "time": "03:00",
                     "next_ts": self.NEXT, "skips_latest": False, "installing": None, "last": None}, **kw)

    def test_off(self):
        auto, last, status = self.card({"enabled": False, "active": False})
        self.assertIn("Off", auto)
        self.assertIn("turn on", auto)
        self.assertIsNone(last)
        self.assertNotIn("installs itself", status)
        self.assertEqual(self.errors, [])

    def test_on_with_an_update_waiting(self):
        auto, last, status = self.card(self.on())
        self.assertIn("On, every day at", auto)
        self.assertIn("Jun 16", auto)
        self.assertIsNone(last)
        self.assertIn("installs itself", status)
        self.assertIn("Jun 16", status)
        self.assertEqual(self.errors, [])

    def test_a_release_that_was_put_back_isnt_promised(self):
        last = {"at": 1781500000, "result": "rolled_back", "from": "3.4.150", "to": "3.4.151", "reason": ""}
        auto, last, status = self.card(self.on(skips_latest=True, last=last))
        self.assertIn("didn't start", last)
        self.assertIn("3.4.150 was put back", last)
        self.assertNotIn("installs itself", status)
        self.assertIn("warn", self.page.get_attribute("#githubAutoLast", "class"))

    def test_installed(self):
        last = {"at": 1781500000, "result": "installed", "from": "3.4.149", "to": "3.4.150", "reason": ""}
        _, last, _ = self.card(self.on(last=last, next_ts=self.NEXT), available=False)
        self.assertIn("installed 3.4.150 (it was on 3.4.149)", last)

    def test_installing_now(self):
        _, last, status = self.card(self.on(installing="3.4.151"))
        self.assertEqual(last, "Installing 3.4.151 now…")
        self.assertNotIn("installs itself", status)

    def test_channel_off(self):
        auto, _, _ = self.card({"enabled": True, "active": False, "day": "sun", "time": "03:00",
                                "next_ts": None, "skips_latest": False, "installing": None, "last": None})
        self.assertIn("update channel is turned off", auto)

    def test_the_card_fits_a_phone(self):
        self.card(self.on(), width=390)
        self.assertLessEqual(self.page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth"), 0)


class TestConfigAutomaticUpdates(_ConfigPage):
    """Configuration → Updates → Automatic updates (v3.4.180)."""

    def test_the_fields(self):
        self.open_config(_ntfy_status("not_installed"))
        self.tab("updates")
        sel = 'input[data-path="updates.github.auto_apply.time"]'
        self.assertEqual(self.page.input_value(sel), "03:00", "unset shows the default")
        self.assertFalse(self.page.is_checked('input[data-path="updates.github.auto_apply.enabled"]'))
        self.assertEqual(self.page.evaluate(f"getComputedStyle(document.querySelector('{sel}')).height"),
                         "32px")
        self.page.fill(sel, "01:30")
        self.page.select_option('select[data-path="updates.github.auto_apply.day"]', "sun")
        self.page.check('input[data-path="updates.github.auto_apply.enabled"]')
        self.assertEqual(self.page.evaluate("getAt(workingConfig, 'updates.github.auto_apply')"),
                         {"time": "01:30", "day": "sun", "enabled": True})
        self.assertEqual(self.errors, [])

# v3.4.182: invented airports around _aircraft()'s receiver (40, -90).
_AIRPORTS = {"ok": True, "radius_mi": 400, "airports": [
    {"code": "ZZA1", "cat": "major", "lat": 40.02, "lon": -90.02,
     "runways": [[40.03, -90.02, 40.01, -90.02]]},
    {"code": "ZZB2", "cat": "regional", "lat": 40.10, "lon": -90.10, "runways": []},
    {"code": "ZC3", "cat": "small", "lat": 40.05, "lon": -89.95,
     "runways": [[40.052, -89.95, 40.048, -89.95]]},
]}


class TestLiveMapAirports(BrowserCase):
    """The Live radar's airport layer and its panel (v3.4.182, static/airports.js)."""

    def show(self, setting="major", zoom=9, stored=None):
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/airports"] = _AIRPORTS
        self.site.api["/api/ui-config"] = {"map": {"airports": setting}}
        if stored is not None:
            self.page.add_init_script(
                "localStorage.setItem('aerodrome.radar_airports', %s)" % json.dumps(json.dumps(stored)))
        self.open("/")
        self.advance(1000)
        self.page.wait_for_function("typeof _radar !== 'undefined' && !!_radar.airports")
        self.zoom(zoom)

    def zoom(self, z):
        self.page.evaluate(f"_radar.map.setView([40.03, -90.03], {z}, {{animate: false}})")
        self.page.wait_for_timeout(100)

    def labels(self):
        return sorted(self.page.evaluate(
            "[...document.querySelectorAll('#radarMap .apt-label')].map(e => e.textContent)"))

    def shapes(self):
        return self.page.evaluate("""(() => { const n = {lines: 0, rings: 0};
            _radar.map.eachLayer(l => { if (!l.options || l.options.pane !== 'airports') return;
                if (l instanceof L.CircleMarker) n.rings++; else if (l instanceof L.Polyline) n.lines++; });
            return n; })()""")

    def button_on(self):
        return self.page.evaluate(
            "document.querySelector('#radarMap .map-airports-btn').classList.contains('on')")

    def test_major_and_regional_show_by_default(self):
        self.show()
        self.assertEqual(self.labels(), ["ZZA1", "ZZB2"])
        self.assertEqual(self.shapes(), {"lines": 0, "rings": 2})
        self.assertTrue(self.button_on())
        self.assertEqual(self.errors, [])

    def test_small_fields_appear_when_zoomed_in(self):
        self.show(setting="all")
        self.assertEqual(self.labels(), ["ZZA1", "ZZB2"], "small fields wait for zoom 10")
        self.zoom(10)
        self.assertEqual(self.labels(), ["ZC3", "ZZA1", "ZZB2"])

    def test_runways_replace_the_ring_from_zoom_11(self):
        self.show(setting="all", zoom=11)
        self.assertIn("ZZA1", self.labels())
        n = self.shapes()
        self.assertEqual(n["lines"], 2, "ZZA1's and ZC3's runways")
        self.assertEqual(n["rings"], 1, "ZZB2 has no runway ends, so it keeps its ring")

    def test_the_panel_sets_this_browsers_choice(self):
        self.show()
        panel = "#radarMap .apt-panel"
        self.assertFalse(self.page.is_visible(panel))
        self.page.click("#radarMap .map-airports-btn")
        self.assertTrue(self.page.is_visible(panel))
        self.assertTrue(self.page.is_checked(panel + " input[data-cat=regional]"))
        self.assertFalse(self.page.is_checked(panel + " input[data-cat=small]"))
        self.page.uncheck(panel + " input[data-cat=regional]")
        self.assertEqual(self.labels(), ["ZZA1"])
        self.assertEqual(json.loads(self.page.evaluate("localStorage.getItem('aerodrome.radar_airports')")),
                         {"major": True, "regional": False, "small": False})
        self.page.uncheck(panel + " input[data-cat=major]")
        self.assertEqual(self.labels(), [])
        self.assertFalse(self.button_on())
        self.page.evaluate("_radar.map.fire('click')")   # a map click closes it
        self.assertFalse(self.page.is_visible(panel))
        self.assertEqual(self.errors, [])

    def test_this_browsers_choice_beats_the_setting(self):
        self.show(setting="major", stored={"major": False, "regional": True, "small": False})
        self.assertEqual(self.labels(), ["ZZB2"])

    def test_off_draws_nothing_until_this_browser_picks(self):
        self.show(setting="off")
        self.assertEqual(self.labels(), [])
        self.assertFalse(self.button_on())
        self.page.click("#radarMap .map-airports-btn")
        self.page.check("#radarMap .apt-panel input[data-cat=major]")
        self.assertEqual(self.labels(), ["ZZA1"])
        self.assertTrue(self.button_on())

    def test_labels_follow_the_map_theme(self):
        self.show()
        dark = self.page.evaluate("_radarTheme() === 'dark'")
        light_labels = lambda: self.page.evaluate(
            "[...document.querySelectorAll('#radarMap .apt-label')].every(e => e.classList.contains('apt-light'))")
        self.assertEqual(light_labels(), not dark)
        self.page.evaluate("_radarToggleMapTheme()")
        self.assertEqual(light_labels(), dark)

    def test_no_airports_answer_leaves_the_map_alone(self):
        self.site.api["/api/airports"] = {"ok": False, "airports": [], "reason": "data_unreadable"}
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.open("/")
        self.advance(1000)
        self.page.wait_for_function("typeof _radar !== 'undefined' && !!_radar.airports")
        self.assertEqual(self.labels(), [])
        self.assertEqual(self.errors, [])


class TestAirportPanel(TestLiveMapAirports):
    """v3.4.185: click an airport's code on the Live map → its panel, in the overlay planes use."""

    def summary(self):
        from datetime import datetime
        now = int(datetime.fromisoformat(self.START).timestamp())
        return {"ok": True, "code": "ZZA1", "name": "Example Major", "cat": "major", "elev": 600, "runways": 1,
                "distance": 2, "distance_unit": "mi", "direction": "SW",
                "today": {"landed": 12, "took_off": 11, "touch_and_go": 2, "last_hour": 4},
                "in_use": {"landing": ["18"], "taking_off": ["18"], "flow": "south"},
                "latest": [{"kind": "landing", "airport": "ZZA1", "runway": "18", "at": now - 120, "until": now - 120,
                            "count": 1, "callsign": "DEMO1", "icao": "A00001", "type": "B738"},
                           {"kind": "touch_and_go", "airport": "ZZA1", "runway": "18", "at": now - 1800, "until": now - 600,
                            "count": 3, "callsign": "DEMO9", "icao": "A00009", "type": "C172"}],
                "visitors": {"aircraft": 9, "types": [{"type": "B738", "n": 4}, {"type": "C172", "n": 2}],
                             "mix": {"commercial": 6, "general_aviation": 3}, "military": 0, "watchlist": 1},
                "per_day": 31, "fill_in": {"state": "done", "pct": 100}}

    def open_panel(self):
        self.site.api["/api/airports/ZZA1/summary"] = self.summary()
        self.show(zoom=13)
        self.page.click("#radarMap .apt-label >> text=ZZA1")
        self.advance(600, step=200)

    def test_clicking_a_code_opens_its_panel(self):
        self.open_panel()
        ov = "document.getElementById('radarOverlay').classList"
        self.assertTrue(self.page.evaluate(f"{ov}.contains('open') && {ov}.contains('apt-mode')"))
        self.assertEqual(self.text("#roCallsign"), "ZZA1")
        self.assertEqual(self.text("#roBadge"), "MAJOR")
        text = self.text("#roAirport")
        for part in ("Example Major · 600 ft", "2 mi SW of your receiver · 1 runway", "Landing and taking off 18",
                     "south flow, last hour", "1 watchlist aircraft today",
                     "Your receiver sees about 31 takeoffs and landings a day here."):
            self.assertIn(part, text.replace("\n", " "))
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('#roAirport .ap-today .v')].map(e => e.textContent)"),
                         ["12", "11", "2", "4"])
        self.assertEqual(len(self.page.query_selector_all("#roAirport .ap-moves .m")), 2)
        self.assertIn("×3 · 18", self.page.inner_text("#roAirport .ap-moves .m:nth-child(2)"))
        self.assertFalse(self.page.is_visible("#roTelemetry"), "the aircraft rows are hidden")
        self.assertTrue(self.page.evaluate("document.querySelector('#radarMap .apt-label.apt-selected').textContent === 'ZZA1'"))
        self.assertTrue(self.page.is_visible("#roFull"))                                     # v3.4.186
        self.assertEqual(self.page.get_attribute("#roFull", "href"), "/airport/ZZA1")
        self.assertEqual(self.errors, [])

    def test_a_latest_row_opens_that_aircraft_and_closing_leaves_airport_mode(self):
        self.open_panel()
        self.page.click("#roAirport .ap-moves .m[data-icao=A00001]")
        self.advance(300)
        self.assertEqual(self.text("#roCallsign"), "DEMO1")
        self.assertFalse(self.page.evaluate("document.getElementById('radarOverlay').classList.contains('apt-mode')"))
        self.assertTrue(self.page.is_visible("#roTelemetry"))
        self.assertIsNone(self.page.query_selector("#radarMap .apt-label.apt-selected"))
        self.page.click("#radarMap .apt-label >> text=ZZA1")
        self.advance(300)
        self.page.evaluate("closeRadarOverlay()")
        self.assertFalse(self.page.evaluate("document.getElementById('radarOverlay').classList.contains('open')"))
        self.assertFalse(self.page.evaluate("document.getElementById('radarOverlay').classList.contains('apt-mode')"))
        self.assertEqual(self.errors, [])

    def test_an_airport_with_nothing_yet(self):
        j = self.summary()
        j.update(today={"landed": 0, "took_off": 0, "touch_and_go": 0, "last_hour": 0},
                 in_use={"landing": [], "taking_off": [], "flow": ""}, latest=[],
                 visitors={"aircraft": 0, "types": [], "mix": {}, "military": 0, "watchlist": 0}, per_day=0)
        self.site.api["/api/airports/ZZA1/summary"] = j
        self.show(zoom=13)
        self.page.click("#radarMap .apt-label >> text=ZZA1")
        self.advance(600, step=200)
        text = self.text("#roAirport")
        for part in ("No takeoffs or landings in the last hour", "None seen yet", "None yet today",
                     "hasn’t seen takeoffs or landings here yet"):
            self.assertIn(part, text)
        self.assertEqual(self.errors, [])

    def test_with_a_mouse_only_the_code_takes_the_click(self):
        # The wider tap area below is for touch screens only.
        self.site.api["/api/airports/ZZA1/summary"] = self.summary()
        self.show(zoom=13)
        box = self.page.query_selector("#radarMap .apt-label >> text=ZZA1").bounding_box()
        self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] + 5)
        self.advance(600, step=200)
        self.assertIsNone(self.page.evaluate("_radar.selectedAirport"))


class TestAirportPanelOnPhones(BrowserCase):
    """v3.4.200: on a phone a tap beside an airport's code, or on its ring, opens the panel.
    Only the ~12 px-tall code took taps, and a fingertip often lands just off it."""
    show = TestLiveMapAirports.show
    zoom = TestLiveMapAirports.zoom
    summary = TestAirportPanel.summary

    def setUp(self):
        super().setUp()
        self.context.close()
        self.context = self.browser.new_context(
            timezone_id=self.TIMEZONE, service_workers="block", viewport={"width": 390, "height": 844},
            device_scale_factor=3, is_mobile=True, has_touch=True)
        self.page = self.context.new_page()
        self.page.set_default_timeout(15000)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.site = Site(self.page)
        self.page.clock.install(time=self.START)
        self.site.api["/api/airports/ZZA1/summary"] = self.summary()
        self.show(zoom=13)
        self.page.tap("#liveViewToggle .lv-seg[data-view=map]")    # a phone opens on the list
        self.advance(400, step=200)
        self.zoom(13)
        self.box = self.page.query_selector("#radarMap .apt-label >> text=ZZA1").bounding_box()

    def tap(self, x, y):
        self.page.touchscreen.tap(x, y)
        self.advance(600, step=200)
        return self.page.evaluate("_radar.selectedAirport")

    def test_a_tap_just_below_the_code_opens_its_panel(self):
        b = self.box
        self.assertEqual(self.tap(b["x"] + b["width"] / 2, b["y"] + b["height"] + 8), "ZZA1")
        self.assertTrue(self.page.evaluate("document.getElementById('radarOverlay').classList.contains('apt-mode')"))
        self.assertEqual(self.errors, [])

    def test_a_tap_on_the_airports_ring_opens_its_panel(self):
        # The code sits r + 4 px right of the ring's centre (major: r = 4.5).
        b = self.box
        self.assertEqual(self.tap(b["x"] - 8.5, b["y"] + b["height"] / 2), "ZZA1")

    def test_a_tap_well_away_from_the_code_is_still_a_map_tap(self):
        b = self.box
        self.assertIsNone(self.tap(b["x"] + b["width"] / 2, b["y"] + b["height"] + 24))


class TestBoardAirports(BrowserCase):
    """The display board's radar draws the same layer, from the same setting (v3.4.182)."""

    def test_the_radar_wall_shows_major_and_regional(self):
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/airports"] = _AIRPORTS
        self.site.api["/api/ui-config"] = {"map": {"airports": "major"}}
        self.open("/board?mode=radar")
        self.advance(1000)
        self.page.wait_for_function("Object.values(_maps).some(st => st.airports)")
        self.page.evaluate("Object.values(_maps)[0].map.setView([40.03, -90.03], 9, {animate: false})")
        self.page.wait_for_timeout(100)
        labels = sorted(self.page.evaluate("[...document.querySelectorAll('.apt-label')].map(e => e.textContent)"))
        self.assertEqual(labels, ["ZZA1", "ZZB2"])
        self.assertEqual(self.page.evaluate("document.querySelectorAll('.apt-label.apt-click').length"), 0,
                         "the board's codes take no clicks (v3.4.185: only the Live map's do)")
        self.assertTrue(self.page.evaluate("!!document.querySelector('.bt-apt.on')"))
        self.page.mouse.move(300, 300)          # the board shows its controls on mouse activity
        self.page.mouse.move(320, 320)
        self.page.click(".bt-apt")
        self.page.uncheck(".apt-panel input[data-cat=major]")
        self.assertEqual(json.loads(self.page.evaluate("localStorage.getItem('aerodrome-board-airports')")),
                         {"major": False, "regional": True, "small": False})
        self.assertEqual(self.errors, [])

    def test_off_on_the_board(self):
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/airports"] = _AIRPORTS
        self.site.api["/api/ui-config"] = {"map": {"airports": "off"}}
        self.open("/board?mode=radar")
        self.advance(1000)
        self.page.wait_for_function("Object.values(_maps).some(st => st.airports)")
        self.assertEqual(self.page.evaluate("document.querySelectorAll('.apt-label').length"), 0)
        self.assertFalse(self.page.evaluate("!!document.querySelector('.bt-apt.on')"))


class TestMapZoomSteps(BrowserCase):
    """Quarter-level zoom steps on all three maps: +/−, wheel and pinch move
    about 1.2× a step instead of doubling the map, the board, Live and the
    aircraft page match, and a double-click is still one WHOLE level."""

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(2)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/airports"] = {"ok": True, "airports": []}
        # A carto key keeps Live's "get a key" banner off the zoom control.
        self.site.api["/api/ui-config"] = {"map": {"carto_api_key": "example-key"}}

    def open_board(self):
        self.open("/board?mode=radar")
        self.advance(1000)
        self.page.wait_for_function("!!(_maps['scopeA'] && _maps['scopeA'].map)")
        self.map, self.el = "_maps['scopeA'].map", "#scopeA"
        self.pin, self.pout = ".bt-zin", ".bt-zout"

    def open_live(self):
        self.open("/")      # the desktop viewport opens the Live page on the map
        self.advance(1000)
        self.page.wait_for_function("typeof _radar !== 'undefined' && !!_radar.map")
        self.map, self.el = "_radar.map", "#radarMap"
        self.pin, self.pout = ".leaflet-control-zoom-in", ".leaflet-control-zoom-out"

    def open_aircraft(self):
        now = 1700000000
        self.site.api["/api/aircraft/A00003"] = {
            "icao": "A00003", "first_seen_at": now - 3 * 86400, "last_seen_at": now - 600,
            "sighting_count": 2, "recent_sightings": [], "callsigns": ["DEMO3"], "last_callsign": "DEMO3"}
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.site.api["/api/aircraft/A00003/positions"] = {
            "ok": True, "window": "24h", "count": 2, "truncated": False,
            "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"},
            "positions": [[now - 660, 40.0, -90.0, 12000, 300], [now - 630, 40.02, -90.02, 12000, 300]]}
        self.site.api["/api/aircraft/A00003/flights"] = {"ok": True, "icao": "A00003", "window": "24h",
                                                        "truncated": False, "flights": []}
        self.open("/aircraft/A00003")
        self.advance(1000)
        self.page.wait_for_function("!!(_posMapState.map)")
        self.map, self.el = "_posMapState.map", "#positionMap"
        self.pin, self.pout = "#positionMap .leaflet-control-zoom-in", "#positionMap .leaflet-control-zoom-out"

    def reveal(self):
        # The board fades its own +/− out when the wall is idle; Live never does.
        self.page.mouse.move(300, 300)
        self.page.mouse.move(320, 320)

    def zoom(self):
        return self.page.evaluate(f"{self.map}.getZoom()")

    def frame(self, z=8):
        self.arm()
        self.page.evaluate(f"{self.map}.setView([40, -90], {z}, {{animate: false}})")
        self.settle()

    def arm(self):
        """Watch for the map's next zoomend — a zoom request made while an
        animation is still running is dropped, so a step isn't done until it ends."""
        self.page.evaluate("window.__zoomSettled = false")
        self.page.evaluate(f"{self.map}.once('zoomend', () => {{ window.__zoomSettled = true; }})")

    def settle(self, tries=40):
        """Run the page's clock until that zoomend lands (its timers and its
        transition ride on it) and report the zoom the map settled on."""
        for _ in range(tries):
            self.page.clock.run_for(100)
            self.page.wait_for_timeout(10)
            if self.page.evaluate("window.__zoomSettled"):
                break
        return self.zoom()

    def step_with(self, button):
        self.reveal()
        self.arm()
        self.page.click(button)
        return self.settle()

    def double_click(self):
        """Double-click the map itself, well away from the markers at its centre."""
        box = self.page.query_selector(self.el).bounding_box()
        self.arm()
        self.page.mouse.dblclick(box["x"] + box["width"] * 0.35, box["y"] + box["height"] * 0.3)
        return self.settle()

    def test_the_boards_plus_and_minus_step_by_a_quarter(self):
        self.open_board()
        self.frame(8)
        self.assertAlmostEqual(self.step_with(self.pin), 8.25, places=6,
                               msg="one tap of + raises the zoom by exactly 0.25")
        self.assertAlmostEqual(self.step_with(self.pout), 8.0, places=6,
                               msg="one tap of − lowers it by exactly 0.25")
        self.assertEqual(self.errors, [])

    def test_the_boards_double_click_is_a_whole_level(self):
        self.open_board()
        self.frame(8)
        self.assertAlmostEqual(self.double_click(), 9, places=6)
        self.assertEqual(self.errors, [])

    def test_lives_plus_and_minus_step_by_a_quarter(self):
        self.open_live()
        self.frame(8)
        self.assertAlmostEqual(self.step_with(self.pin), 8.25, places=6,
                               msg="one tap of + raises the zoom by exactly 0.25")
        self.assertAlmostEqual(self.step_with(self.pout), 8.0, places=6,
                               msg="one tap of − lowers it by exactly 0.25")
        self.assertEqual(self.errors, [])

    def test_lives_double_click_is_a_whole_level(self):
        self.open_live()
        self.frame(8)
        self.assertAlmostEqual(self.double_click(), 9, places=6)
        self.assertEqual(self.errors, [])

    def test_the_aircraft_pages_plus_and_minus_step_by_a_quarter(self):
        self.open_aircraft()
        self.frame(8)
        self.assertAlmostEqual(self.step_with(self.pin), 8.25, places=6,
                               msg="one tap of + raises the zoom by exactly 0.25")
        self.assertAlmostEqual(self.step_with(self.pout), 8.0, places=6,
                               msg="one tap of − lowers it by exactly 0.25")
        self.assertEqual(self.errors, [])

    def test_the_aircraft_pages_double_click_is_a_whole_level(self):
        self.open_aircraft()
        self.frame(8)
        self.assertAlmostEqual(self.double_click(), 9, places=6)
        self.assertEqual(self.errors, [])

    def test_all_three_maps_snap_alike(self):
        self.open_board()
        board = self.page.evaluate(f"{self.map}.options.zoomSnap")
        self.open_live()
        live = self.page.evaluate(f"{self.map}.options.zoomSnap")
        self.open_aircraft()
        aircraft = self.page.evaluate(f"{self.map}.options.zoomSnap")
        self.assertEqual((board, live, aircraft), (0.25, 0.25, 0.25))


class TestCartoKeyBanner(BrowserCase):
    """v3.4.203: with no CARTO key, the "needs a key" banner shows only while the
    dark map is on, leaves the map's top-corner buttons reachable, and its "Use the
    light map" switches the map the way the light/dark button does. Before, it
    covered + / − and the light/dark button, and showed on the light map too."""

    REACH = """(sel) => {
        const el = document.querySelector(sel);
        if (!el) return 'missing';
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) return 'not shown';
        const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return (el === top || el.contains(top)) ? 'reachable' : 'covered';
    }"""
    SHOWN = """(sel) => {
        const el = document.querySelector(sel);
        return !!el && !el.hidden && el.getBoundingClientRect().height > 0;
    }"""

    def setUp(self):
        super().setUp()
        self.site.api["/api/live"] = _aircraft(2)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/airports"] = {"ok": True, "airports": []}
        self.site.api["/api/ui-config"] = {"map": {"carto_api_key": ""}}

    def map_theme(self, key, value):
        self.page.add_init_script(f"try {{ localStorage.setItem({key!r}, {value!r}); }} catch (e) {{}}")

    def reach(self, sel):
        return self.page.evaluate(self.REACH, sel)

    def shown(self, sel):
        return self.page.evaluate(self.SHOWN, sel)

    def box(self, sel):
        return self.page.query_selector(sel).bounding_box()

    # ---- the Live map ----
    def open_live(self, theme):
        self.map_theme("aerodrome.map_theme", theme)
        self.open("/")
        self.advance(1000)
        self.page.wait_for_function("typeof _radar !== 'undefined' && !!_radar.map")
        self.advance(500)

    def test_on_the_live_dark_map_it_shows_clear_of_the_buttons(self):
        self.open_live("dark")
        self.assertTrue(self.shown("#cartoKeyBanner"))
        for sel in ("#radarMap .leaflet-control-zoom-in", "#radarMap .leaflet-control-zoom-out",
                    "#radarMap .map-theme-btn"):
            self.assertEqual(self.reach(sel), "reachable", sel)
        self.assertEqual(self.errors, [])

    def test_the_live_light_map_has_no_banner(self):
        self.open_live("light")
        self.assertFalse(self.shown("#cartoKeyBanner"))

    def test_use_the_light_map_on_live(self):
        self.open_live("dark")
        self.page.click("#cartoKeyBanner >> text=Use the light map")
        self.assertFalse(self.shown("#cartoKeyBanner"))
        self.assertEqual(self.page.evaluate("radarGetMapTheme()"), "light")
        self.assertTrue(self.page.evaluate("_radar.activeTiles === _radar.lightTiles"))
        # The light/dark button brings the dark map, and the banner, back.
        self.page.click("#radarMap .map-theme-btn")
        self.assertTrue(self.shown("#cartoKeyBanner"))
        self.assertEqual(self.errors, [])

    def test_with_a_key_there_is_no_banner(self):
        self.site.api["/api/ui-config"] = {"map": {"carto_api_key": "example-key"}}
        self.open_live("dark")
        self.assertFalse(self.shown("#cartoKeyBanner"))

    def test_its_text_stays_light_whatever_the_app_theme(self):
        # Its background is always dark, so a theme colour for the text went dark-on-dark.
        self.open_live("dark")
        for theme in ("light", "dark"):
            self.page.evaluate(f"document.documentElement.setAttribute('data-theme', '{theme}')")
            self.assertEqual(self.page.evaluate(
                "getComputedStyle(document.querySelector('#cartoKeyBanner p')).color"), "rgb(226, 232, 240)", theme)

    # ---- the aircraft page ----
    def open_aircraft(self, theme):
        now = 1700000000
        self.site.api["/api/aircraft/A00004"] = {
            "icao": "A00004", "first_seen_at": now - 86400, "last_seen_at": now - 600,
            "sighting_count": 2, "recent_sightings": [], "callsigns": ["DEMO4"], "last_callsign": "DEMO4"}
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.site.api["/api/aircraft/A00004/positions"] = {
            "ok": True, "window": "24h", "count": 2, "truncated": False,
            "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"},
            "positions": [[now - 660, 40.0, -90.0, 12000, 300], [now - 630, 40.02, -90.02, 12000, 300]]}
        self.site.api["/api/aircraft/A00004/flights"] = {"ok": True, "icao": "A00004", "window": "24h",
                                                        "truncated": False, "flights": []}
        self.map_theme("aerodrome.map_theme", theme)
        self.open("/aircraft/A00004")
        self.advance(1000)
        self.page.wait_for_function("!!(_posMapState.map)")
        self.page.query_selector("#positionMap").scroll_into_view_if_needed()

    def test_on_the_aircraft_pages_dark_map_it_shows_clear_of_the_buttons(self):
        self.open_aircraft("dark")
        self.assertTrue(self.shown("#cartoKeyBanner"))
        for sel in ("#positionMap .leaflet-control-zoom-in", "#positionMap .leaflet-control-zoom-out",
                    "#positionMap .map-theme-btn"):
            self.assertEqual(self.reach(sel), "reachable", sel)
        self.page.click("#cartoKeyBanner >> text=Use the light map")
        self.assertFalse(self.shown("#cartoKeyBanner"))
        self.assertEqual(self.page.evaluate("_posMapState.currentTheme"), "light")
        self.assertEqual(self.errors, [])

    def test_the_aircraft_pages_light_map_has_no_banner(self):
        self.open_aircraft("light")
        self.assertFalse(self.shown("#cartoKeyBanner"))

    # ---- the Board ----
    def open_board(self, mode, scope):
        self.open(f"/board?mode={mode}")
        self.advance(1000)
        self.page.wait_for_function(f"!!(_maps['{scope}'] && _maps['{scope}'].map)")
        self.page.mouse.move(300, 300)      # the board shows its buttons on activity
        self.page.mouse.move(320, 320)
        self.advance(300)

    def test_on_the_boards_dark_map_it_shows_clear_of_the_buttons(self):
        self.open_board("radar", "scopeA")
        self.assertTrue(self.shown("#modeA [data-carto-banner]"))
        for sel in ("#scopeA .bt-zin", "#scopeA .bt-zout", "#scopeA .bt-center", "#scopeA .bt-theme"):
            self.assertEqual(self.reach(sel), "reachable", sel)
        self.page.click("#modeA [data-carto-banner] >> text=Use the light map")
        self.assertFalse(self.shown("#modeA [data-carto-banner]"))
        self.assertEqual(self.page.evaluate("boardTheme()"), "light")
        self.assertEqual(self.errors, [])

    def test_in_the_boards_hybrid_layout_it_stops_at_the_map(self):
        self.open_board("hybrid", "scopeC")
        banner = "#modeC [data-carto-banner]"
        self.assertTrue(self.shown(banner))
        for sel in ("#scopeC .bt-zin", "#scopeC .bt-theme"):
            self.assertEqual(self.reach(sel), "reachable", sel)
        self.assertLessEqual(self.box(banner)["x"] + self.box(banner)["width"], self.box("#cSide")["x"])

    def test_the_boards_light_map_has_no_banner(self):
        self.map_theme("aerodrome-board-maptheme", "light")
        self.open_board("radar", "scopeA")
        self.assertFalse(self.shown("#modeA [data-carto-banner]"))


class TestCartoKeyBannerOnPhones(BrowserCase):
    """v3.4.203: on a phone the banner's text and buttons stack between the map's
    top corners, so + / − and the light/dark button stay reachable."""
    reach = TestCartoKeyBanner.reach
    shown = TestCartoKeyBanner.shown
    REACH, SHOWN = TestCartoKeyBanner.REACH, TestCartoKeyBanner.SHOWN

    def setUp(self):
        super().setUp()
        self.context.close()
        self.context = self.browser.new_context(
            timezone_id=self.TIMEZONE, service_workers="block", viewport={"width": 390, "height": 844},
            device_scale_factor=3, is_mobile=True, has_touch=True)
        self.page = self.context.new_page()
        self.page.set_default_timeout(15000)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.site = Site(self.page)
        self.page.clock.install(time=self.START)
        self.site.api["/api/live"] = _aircraft(2)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/airports"] = {"ok": True, "airports": []}
        self.site.api["/api/ui-config"] = {"map": {"carto_api_key": ""}}
        self.page.add_init_script("try { localStorage.setItem('aerodrome.map_theme', 'dark'); } catch (e) {}")

    def test_the_banner_stacks_and_the_buttons_stay_reachable(self):
        self.open("/")
        self.advance(1000)
        self.page.tap("#liveViewToggle .lv-seg[data-view=map]")    # a phone opens on the list
        self.advance(600, step=200)
        self.page.wait_for_function("typeof _radar !== 'undefined' && !!_radar.map")
        self.assertTrue(self.shown("#cartoKeyBanner"))
        self.assertEqual(self.page.evaluate(
            "getComputedStyle(document.querySelector('#cartoKeyBanner .acts')).flexDirection"), "column")
        for sel in ("#radarMap .leaflet-control-zoom-in", "#radarMap .leaflet-control-zoom-out",
                    "#radarMap .map-theme-btn"):
            self.assertEqual(self.reach(sel), "reachable", sel)
        banner = self.page.query_selector("#cartoKeyBanner").bounding_box()
        pane = self.page.query_selector("#radarMap").bounding_box()
        self.assertLessEqual(banner["x"] + banner["width"], pane["x"] + pane["width"])
        self.assertEqual(self.errors, [])


class TestConfigAirports(_ConfigPage):
    """Configuration → Map → Airports (v3.4.182)."""

    def test_the_field_shows_the_default_when_unset(self):
        self.open_config(_ntfy_status("not_installed"))
        self.tab("map")
        sel = 'select[data-path="map.airports"]'
        self.assertEqual(self.page.input_value(sel), "major")
        self.assertEqual(self.page.evaluate(f"[...document.querySelector('{sel}').options].map(o => o.value)"),
                         ["major", "all", "off"])
        self.page.select_option(sel, "off")
        self.assertEqual(self.page.evaluate("getAt(workingConfig, 'map.airports')"), "off")
        self.assertEqual(self.errors, [])

def _misaligned(page, header, row):
    """Column headings that don't start where their column's text does (v3.4.186)."""
    return page.evaluate("""([h, r]) => {
        const xs = s => [...document.querySelectorAll(s)].map(e => Math.round(e.getBoundingClientRect().left));
        const hx = xs(h), rx = xs(r);
        return hx.map((x, i) => [i, x, rx[i]]).filter(([i, x, y]) => Math.abs(x - y) > 2);
    }""", [header + " > span", row + " > span"])


def _apt(kind, code, at, runway="", count=1, until=None, name="Example Major", cs="DEMO1"):
    return {"kind": kind, "airport": code, "name": name, "runway": runway, "at": at,
            "until": until or at, "count": count, "callsign": cs}


class TestTakeoffsAndLandings(BrowserCase):
    """v3.4.184: the takeoffs and landings the receiver saw, on the aircraft page
    (header lines and section), in the Live map panel (inside the route box when
    the route starts where it took off, else its own row) and on Stats."""

    APTS = "/api/aircraft/A00001/airports"
    NOW = None

    def setUp(self):
        super().setUp()
        from datetime import datetime
        self.now = int(datetime.fromisoformat(self.START).timestamp())
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.site.api["/api/aircraft/A00001/photo"] = {"found": False}
        self.site.api["/api/aircraft/A00001/enrich"] = {"owner": "", "registration": ""}

    def history(self, events, recent, fill="done", total=None):
        return {"ok": True, "since": self.now - 30 * 86400, "total": len(events) if total is None else total,
                "airports": [{"code": "ZZA1", "name": "Example Major", "landings": 3, "takeoffs": 2, "touch_and_go": 4}],
                "events": events, "recent": recent, "fill_in": {"state": fill, "pct": 100 if fill == "done" else 40}}

    def aircraft_page(self, answer):
        self.site.api["/api/aircraft/A00001"] = {
            "icao": "A00001", "first_seen_at": self.now - 86400, "last_seen_at": self.now - 60, "sighting_count": 40,
            "recent_sightings": [], "callsigns": ["DEMO1"], "last_callsign": "DEMO1", "ranges": {"days_active": 2},
            "hour_of_day": [1] * 24, "day_of_week": [1] * 7}
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.site.api["/api/aircraft/A00001/positions"] = {"ok": True, "window": "24h", "count": 0, "truncated": False,
                                                          "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"},
                                                          "positions": []}
        self.site.api[self.APTS] = answer
        self.open("/aircraft/A00001")
        self.advance(1000)

    def test_the_header_and_section_show_the_latest_flight_and_the_history(self):
        events = [_apt("landing", "ZZA1", self.now - 600, "18"),
                  _apt("takeoff", "ZZN1", self.now - 3600, name="Example Field"),
                  _apt("touch_and_go", "ZZN1", self.now - 7200, "16", count=4, until=self.now - 5400, name="Example Field")]
        self.aircraft_page(self.history(events, [events[1], events[0]], total=9))
        labels = self.page.evaluate("[...document.querySelectorAll('#aptLines .owner-label')].map(e => e.textContent)")
        self.assertEqual(labels, ["Took off", "Landed"])
        self.assertIn("ZZA1 Example Major · runway 18 · today", self.page.inner_text("#aptLines").replace("\n", " "))
        rows = self.page.evaluate("[...document.querySelectorAll('#aptSection .row-card')].map(e => e.innerText)")
        self.assertEqual(len(rows), 3)
        self.assertIn("Touch and go ×4", rows[2])
        self.assertIn("4 touch and go", self.text("#aptSection .apt-sum"))
        self.assertEqual(self.page.evaluate("document.getElementById('aptSection').compareDocumentPosition("
                                            "document.querySelector('.hour-section')) & 4"), 4, "above Activity by hour")
        self.assertEqual(_misaligned(self.page, "#aptSection .row-grid-header", "#aptSection .row-card"), [])
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('#aptSection a.ap')].map(a => a.getAttribute('href'))"),
                         ["/airport/ZZA1", "/airport/ZZA1", "/airport/ZZN1", "/airport/ZZN1"])   # v3.4.186
        self.assertEqual(self.page.evaluate("document.querySelector('#aptLines a.ap').getAttribute('href')"), "/airport/ZZN1")
        self.page.click("#aptShowAll")
        self.advance(500)
        self.assertIn((self.APTS, {"limit": ["1000"]}), self.site.calls)
        self.assertEqual(self.errors, [])

    def test_nothing_found_hides_the_section_unless_it_is_still_filling_in(self):
        self.aircraft_page(self.history([], []))
        self.assertTrue(self.page.evaluate("document.getElementById('aptSection').hidden"))
        self.assertEqual(self.page.inner_text("#aptLines"), "")
        self.aircraft_page(self.history([], [], fill="running"))
        self.assertFalse(self.page.evaluate("document.getElementById('aptSection').hidden"))
        self.assertIn("Still filling in from your stored history (40%).", self.text("#aptSection"))

    def panel(self, route, recent):
        self.site.api["/api/callsign/DEMO1/route"] = route
        self.site.api[self.APTS] = self.history(recent, recent)
        self.open("/")
        self.advance(1000)
        self.page.evaluate("openRadarOverlay('A00001')")
        self.advance(600, step=200)

    ROUTE = {"found": True, "origin_icao": "ZZA1", "origin_name": "Example", "dest_icao": "ZZB2", "dest_name": "Elsewhere"}

    def test_a_takeoff_from_the_routes_first_airport_goes_inside_the_route_box(self):
        self.panel(self.ROUTE, [_apt("takeoff", "ZZA1", self.now - 180, "36")])
        self.assertEqual(self.text("#roRoute .ro-dep"), "↗ took off 3 min ago · 36")
        self.assertIsNone(self.page.query_selector("#roMoves"))
        self.assertEqual(self.errors, [])

    def test_otherwise_it_gets_its_own_row(self):
        self.panel({"found": False}, [_apt("takeoff", "ZZA1", self.now - 180, "36")])
        self.assertEqual(self.text("#roMoves").split("\n"), ["TOOK OFF", "↗ ZZA1 Example Major", "runway 36 · 3 min ago"])
        self.assertIsNone(self.page.query_selector("#roRoute .ro-dep"))

    def test_a_touch_and_go_session_shows_while_current_and_an_old_landing_doesnt(self):
        self.panel({"found": False}, [_apt("touch_and_go", "ZZA1", self.now - 1500, "18", count=3, until=self.now - 120)])
        self.assertEqual(self.text("#roMoves").split("\n")[-1], "×3 · runway 18 · last 2 min ago")
        self.panel({"found": False}, [_apt("landing", "ZZA1", self.now - 3600, "18")])
        self.assertIsNone(self.page.query_selector("#roMoves"))

    def test_the_stats_page_has_an_airports_section(self):
        hours = [0] * 24
        hours[10], hours[11] = 4, 7
        self.site.api["/api/stats"] = {
            "enabled": True, "timezone": "UTC",
            "groups": [{"id": "airports", "label": "Airports",
                        "cards": ["airport_moves_today", "airports_30d", "airports_today"]}],
            "cards": {"airport_moves_today": {"total": 11, "airports": 2, "fill_in": {"state": "running", "pct": 40}},
                      "airports_30d": [{"code": "ZZA1", "name": "Example Major", "per_day": 7}],
                      "airports_today": {"now_hour": 11, "fill_in": {"state": "done", "pct": 100}, "rows": [
                          {"code": "ZZA1", "name": "Example Major", "landed": 6, "took_off": 5, "last_hour": 2,
                           "hours": hours}]}}}
        self.open("/")
        self.page.evaluate("go('stats')")
        self.page.wait_for_selector(".apt-table")
        text = self.text("#statsSections")
        self.assertIn("filling in… 40%", text)
        self.assertIn("ZZA1 — Example Major", text)
        self.assertIn("7/day", text)
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('.apt-table tbody td')].slice(0, 4)"
                                            ".map(e => e.innerText)"), ["ZZA1Example Major", "6", "5", "2"])
        self.assertEqual(self.page.evaluate("document.querySelectorAll('.apt-spark i').length"), 24)
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('#statsSections a[href^=\"/airport/\"]')]"
                                            ".map(a => a.getAttribute('href'))"), ["/airport/ZZA1", "/airport/ZZA1"])
        self.assertEqual(self.errors, [])

    def test_the_busiest_card_says_filling_in_instead_of_zero_a_day(self):
        self.site.api["/api/stats"] = {
            "enabled": True, "timezone": "UTC",
            "groups": [{"id": "airports", "label": "Airports", "cards": ["airports_30d"]}],
            "cards": {"airports_30d": {"rows": [{"code": "ZZA1", "name": "Example Major", "per_day": 0}],
                                       "fill_in": {"state": "running", "pct": 34}}}}
        self.open("/")
        self.page.evaluate("go('stats')")
        self.page.wait_for_selector(".stat-card")
        text = self.text("#statsSections")
        self.assertIn("filling in… 34%", text)
        self.assertNotIn("0/day", text)
        self.assertEqual(self.errors, [])


class TestAirportPage(BrowserCase):
    """v3.4.186: /airport/<code> — the header, Today, the day chart and its ranges, by hour and
    weekday, runway use, the visitor cards (empty ones left out), the latest list with Show more,
    an unknown code, a phone, and Search offering the airport."""

    def setUp(self):
        super().setUp()
        from datetime import datetime, timedelta
        self.now = int(datetime.fromisoformat(self.START).timestamp())
        self.site.api["/api/status"] = _status()
        self.site.api["/api/live"] = _aircraft(1)
        n = 120
        self.first = (datetime.fromisoformat(self.START).date() - timedelta(days=n - 1)).isoformat()
        self.data = {
            "ok": True, "code": "ZZA1", "iata": "ZZA", "name": "Example Major", "city": "Exampleville", "cat": "major",
            "elev": 600, "runways": 2, "runway_names": ["18/36", "09/27"], "distance": 2, "distance_unit": "mi",
            "direction": "SW", "since": self.now - (n - 1) * 86400, "history_start": self.now - (n - 1) * 86400,
            "per_day": 31, "fill_in": {"state": "done", "pct": 100},
            "today": {"landed": 12, "took_off": 11, "touch_and_go": 2, "last_hour": 4},
            "in_use": {"landing": ["18"], "taking_off": ["18"], "flow": "south"},
            "series": {"start": self.first, "took_off": [9] * n,      # weekends lighter
                       "landed": [4 if (datetime.fromisoformat(self.first) + timedelta(days=i)).weekday() >= 5 else 12
                                  for i in range(n)]},
            "month_days": 30, "hours": [0] * 6 + [20] * 16 + [0, 0], "weekdays": [30, 31, 29, 30, 32, 18, 17],
            "runway_use": {"landing": [["18", 70], ["36", 30]], "taking_off": [["18", 68], ["36", 32]],
                           "flows": [{"flow": "south", "share": 69, "landing": ["18"], "taking_off": ["18"]},
                                     {"flow": "north", "share": 31, "landing": ["36"], "taking_off": ["36"]}],
                           "with_runway": 96},
            "month": {"types": [{"type": "B738", "name": "Boeing 737-800", "n": 410}],
                      "operators": [{"name": "Example Air", "n": 520}],
                      "mix": {"commercial": 80, "general_aviation": 20}, "aircraft": 100, "first_seen": 12, "watchlist": 2,
                      "frequent": [{"icao": "A00001", "type": "B738", "who": "Example Air", "n": 61}],
                      "military": []},
            "new_today": {"n": 7, "rows": [{"icao": "A00009", "type": "C172", "callsign": "DEMO9", "at": self.now - 900}]},
            "moves": {"items": [{"kind": "landing", "airport": "ZZA1", "runway": "18", "at": self.now - 120, "until": self.now - 120,
                                 "count": 1, "callsign": "DEMO1", "icao": "A00001", "type": "B738", "operator": "Example Air"},
                                {"kind": "touch_and_go", "airport": "ZZA1", "runway": "18", "at": self.now - 1800,
                                 "until": self.now - 600, "count": 3, "callsign": "DEMO9", "icao": "A00009", "type": "C172",
                                 "operator": ""}],
                      "next": self.now - 1800},
        }
        self.site.api["/api/airports/ZZA1"] = self.data
        self.site.api["/api/airports/ZZA1/moves"] = {"ok": True, "next": None, "items": [
            {"kind": "takeoff", "airport": "ZZA1", "runway": "36", "at": self.now - 7200, "until": self.now - 7200,
             "count": 1, "callsign": "DEMO2", "icao": "A00002", "type": "E75L", "operator": "Example Air"}]}

    def test_the_page_shows_every_section(self):
        self.open("/airport/ZZA1")
        self.advance(500)
        main = self.text("#mainContent").replace("\n", " ")
        for part in ("ZZA1", "ZZA", "Major", "Example Major", "Exampleville",
                     "600 ft · 2 runways (18/36, 09/27) · 2 mi SW of your receiver",
                     "about 31 takeoffs and landings a day", "TAKEOFFS AND LANDINGS A DAY", "ACTIVITY BY HOUR",
                     "BY DAY OF WEEK", "RUNWAY USE", "South flow (landing 18, taking off 18) 69%",
                     "The runway was known for 96% of them.", "Boeing 737-800", "Example Air", "First seen here",
                     "NEW HERE TODAY · 7", "LATEST TAKEOFFS AND LANDINGS", "Touch and go ×3"):
            self.assertIn(part, main)
        self.assertEqual(self.page.title(), "ZZA1 — Aerodrome")
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('#apgToday .val')].map(e => e.innerText)"),
                         ["12", "11", "2", "4", "18 ↘ · 18 ↗"])
        labels = self.page.evaluate("[...document.querySelectorAll('.apg-card .lbl')].map(e => e.innerText)")
        self.assertNotIn("MILITARY VISITORS", labels, "an empty card is left out")
        self.assertEqual(len(labels), 5)
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('.apg-moves a.row-card')].map(a => a.getAttribute('href'))"),
                         # 3.4.198: each opens the aircraft page on that flight
                         ["/aircraft/A00001?flight=1781542680", "/aircraft/A00009?flight=1781541000"])
        self.assertEqual(_misaligned(self.page, ".apg-moves .row-grid-header", ".apg-moves a.row-card"), [])
        self.assertEqual(self.errors, [])

    def test_the_day_chart_ranges_and_show_more(self):
        self.open("/airport/ZZA1")
        self.advance(500)
        bars = lambda: self.page.evaluate("document.querySelectorAll('#apgTrend .d').length")
        self.assertEqual(bars(), 90)                                            # the default range
        self.page.click("#apgTabs button[data-days='30']")
        self.assertEqual(bars(), 30)
        self.page.click("#apgTabs button[data-days='365']")
        self.assertEqual(bars(), 120)                                           # all the history there is
        self.assertIn("history starts", self.text("#apgLegend"))
        self.assertIn("weekends lighter", self.text("#apgLegend"))
        self.assertEqual(self.page.evaluate("localStorage.getItem('aerodrome.airport_range')"), "365")
        self.page.click("#apgMore")
        self.advance(500)
        self.assertIn(("/api/airports/ZZA1/moves", {"before": [str(self.now - 1800)]}), self.site.calls)
        self.page.wait_for_function("document.querySelectorAll('.apg-moves a.row-card').length === 3")
        self.assertIn("DEMO2", self.text(".apg-moves"))
        self.assertTrue(self.page.evaluate("document.getElementById('apgMore').hidden"))
        self.assertEqual(self.errors, [])

    def test_an_airport_with_nothing_yet_and_an_unknown_code(self):
        empty = dict(self.data, since=None, moves={"items": [], "next": None},
                     today={"landed": 0, "took_off": 0, "touch_and_go": 0, "last_hour": 0}, in_use={"landing": [], "taking_off": [], "flow": ""})
        self.site.api["/api/airports/ZZA1"] = empty
        self.open("/airport/ZZA1")
        self.advance(500)
        main = self.text("#mainContent")
        self.assertIn("hasn't seen a takeoff or landing here yet", main)
        self.assertNotIn("RUNWAY USE", main)
        self.assertIsNone(self.page.query_selector("#apgTrend"))
        self.site.api["/api/airports/ZZZZ"] = (404, "not near")
        self.open("/airport/ZZZZ")
        self.advance(500)
        self.assertIn("ZZZZ isn't an airport near your receiver", self.text("#mainContent"))
        self.assertEqual(self.errors, [])

    def test_today_and_the_latest_list_refresh_every_minute_from_the_light_calls(self):
        self.open("/airport/ZZA1")
        self.advance(500)
        self.site.api["/api/airports/ZZA1/summary"] = dict(self.data, today={"landed": 13, "took_off": 11, "touch_and_go": 2,
                                                                              "last_hour": 5})
        self.site.api["/api/airports/ZZA1/moves"] = {"ok": True, "next": None, "items": [
            {"kind": "takeoff", "airport": "ZZA1", "runway": "18", "at": self.now + 30, "until": self.now + 30, "count": 1,
             "callsign": "DEMO7", "icao": "A00007", "type": "C172", "operator": ""}]}
        pages = self.site.count("/api/airports/ZZA1")
        self.advance(61000, step=5000)
        self.page.wait_for_function("document.querySelector('#apgToday .val').innerText === '13'")
        self.page.wait_for_function("document.querySelector('.apg-moves').innerText.includes('DEMO7')")
        self.assertEqual(self.site.count("/api/airports/ZZA1"), pages, "the full page isn't fetched again")
        self.assertGreaterEqual(self.site.count("/api/airports/ZZA1/summary"), 1)
        self.assertEqual(self.errors, [])

    def test_it_fits_a_phone(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.open("/airport/ZZA1")
        self.advance(500)
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 390)
        self.assertFalse(self.page.is_visible(".apg-moves .row-card .op"))
        self.assertEqual(self.errors, [])

    def test_search_offers_the_airport(self):
        self.site.api["/api/search"] = {"ok": True, "query": "ZZA", "parsed_filters": [], "free_text": ["ZZA"],
                                        "time_range": None, "total_count": 0, "rows": [], "execution_ms": 1,
                                        "airports": [{"code": "ZZA1", "iata": "ZZA", "name": "Example Major",
                                                      "city": "Exampleville", "cat": "major"}]}
        self.open("/")
        self.page.evaluate("go('search')")
        self.page.fill("#searchInput", "ZZA")
        self.page.evaluate("runSearch()")
        self.advance(500)
        self.assertEqual(self.page.get_attribute("#searchResults a.search-airport", "href"), "/airport/ZZA1")
        self.assertIn("ZZA1 · ZZA", self.text("#searchResults"))
        self.assertIn("Example Major, Exampleville", self.text("#searchResults"))
        self.assertIn("No aircraft match", self.text("#searchMeta"))
        self.assertEqual(self.errors, [])


class TestSearchRows(BrowserCase):
    """v3.4.188: Search's Rows menu offers what the server sends (at most 500 a page), and a
    stored 1000 from before becomes 500."""

    def test_rows_menu_and_a_stored_1000(self):
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.page.add_init_script("localStorage.setItem('aerodrome_search_pagesize_v1', '1000')")
        self.open("/")
        self.page.evaluate("go('search')")
        self.assertEqual(self.page.evaluate("[...document.querySelectorAll('#searchPageSize option')].map(o => o.value)"),
                         ["100", "200", "500"])
        self.assertEqual(self.page.evaluate("_searchState.pageSize"), 500)
        self.assertEqual(self.page.input_value("#searchPageSize"), "500")
        self.assertEqual(self.errors, [])


class TestListsFitTheScreen(BrowserCase):
    """v3.4.208: Live, Watchlist, Military and Search drop columns step by step as the screen
    narrows. A step that starts too late pushes the last columns past the card and makes the
    page scroll sideways (Military did, from 701 to 1000 px and 1101 to 1340 px). Headless
    Chromium's scrollbar takes no room, so the page gives up the 15 px a real one uses."""

    # Every step's own edges, and every 20 px between a small phone and a wide screen.
    WIDTHS = sorted({w + d for w in (740, 860, 900, 960, 980, 1050, 1100, 1130, 1165, 1360, 1380, 1440) for d in (0, 1)}
                    | set(range(360, 1561, 20)))

    def setUp(self):
        super().setUp()
        now = 1781542800                                    # START
        # Distance only shows with a receiver location, and it's one more column to fit.
        self.site.api["/api/ui-config"] = {
            "distance_enabled": True, "distance_unit": "mi", "track_link_provider": "example_track",
            "track_link_fallback": "example_track", "track_link_providers": {"example_track": {
                "label": "Example Track", "url": "http://track.example/{HEX_UPPER}", "reg_required": False}}}
        plane = {"callsign": "DEMO123", "aircraft_type": "E3TF", "type_desc": "Boeing C-17A Globemaster III",
                 "country": "United States", "speed": 499, "altitude": 33025, "distance": 149.6, "squawk": "1200",
                 "seen_at": now - 90000, "year_built": 1998, "lat": 40.2, "lon": -90.0, "track": 90,
                 "sighting_count": 1234, "flight_count": 1234}
        mil ={**plane, "icao": "AE0001", "is_military": True, "mil_label": "MIL", "mil_color": "#ef4444"}
        self.site.api["/api/live"] = {"aircraft": [mil], "last_updated": now,
                                      "receiver": {"lat": 40.0, "lon": -90.0, "distance_unit": "mi"}}
        self.site.api["/api/status"] = _status()
        self.site.api["/api/military"] = {"aircraft": [{"icao": "AE0001", "latest": mil}], "special_aircraft": {}}
        self.site.api["/api/watchlist"] = {"aircraft": [{"icao": "A00002", "latest": {
            **plane, "icao": "A00002", "watchlist_label": "Demo label"}}]}
        self.site.api["/api/search"] = {"ok": True, "total_count": 1, "rows": [{
            "icao": "A00003", "last_callsign": "DEMO123", "aircraft_type": "B738", "country": "United States",
            "aircraft_type_desc": "Boeing 737-800", "operator": "Example Airlines", "sighting_count": 1234,
            "flight_count": 1234, "last_seen_at": now - 90000, "speed": 499, "altitude": 33025, "distance": 149.6, "squawk": "1200",
            "year_built": 1998, "track_length_sec": 4000}]}
        # Long enough ago to show as a date: the longest the "first seen" chip gets.
        self.site.api["/api/first-seen"] = {"first_seen": {i: now - 300 * 86400 for i in ("AE0001", "A00002")}}
        self.open("/")
        self.advance(1000)
        self.page.evaluate("document.documentElement.style.marginRight = '15px'")

    def misfits(self, tab):
        self.page.evaluate("t => go(t)", tab)
        if tab == "search":
            self.page.fill("#searchInput", "demo")
            self.page.evaluate("runSearch()")
        self.page.wait_for_selector(f"#p-{tab} .row-card, #p-{tab} .search-card")
        bad = []
        for width in self.WIDTHS:
            self.page.set_viewport_size({"width": width, "height": 900})
            got = self.page.evaluate("""tab => {
                const d = document.documentElement, panel = document.getElementById('p-' + tab);
                const grids = panel.querySelectorAll('.row-grid-header, .search-results-header, .row-card, .search-row-grid');
                let over = 0;
                for (const g of grids) {
                    const edge = g.getBoundingClientRect().right - parseFloat(getComputedStyle(g).paddingRight);
                    for (const c of g.children) if (c.offsetParent) over = Math.max(over, c.getBoundingClientRect().right - edge);
                }
                return {over: Math.round(over), page: d.scrollWidth - innerWidth, grids: grids.length}; }""", tab)
            self.assertGreaterEqual(got["grids"], 2, "a header and a row")
            # Beside the map (901 px and up) Live's list scrolls inside its own pane.
            split = tab == "live" and width > 900
            if (got["over"] > 0 and not split) or got["page"] > 0:
                bad.append((width, got["over"], got["page"]))
        return bad

    def test_no_list_runs_off_the_right_edge(self):
        for tab in ("military", "watchlist", "search", "live"):
            with self.subTest(tab=tab):
                self.assertEqual(self.misfits(tab), [], "(width, px past the row, px the page scrolls)")
        self.assertEqual(self.errors, [])

    def test_header_and_rows_show_the_same_columns(self):
        for tab in ("military", "watchlist", "search", "live"):
            self.misfits(tab)
            for width in (390, 744, 880, 940, 1000, 1080, 1120, 1240, 1370, 1400, 1560):
                self.page.set_viewport_size({"width": width, "height": 900})
                head, row, tracks = self.page.evaluate("""tab => {
                    const p = document.getElementById('p-' + tab);
                    const h = p.querySelector('.row-grid-header, .search-results-header');
                    const r = p.querySelector('.row-card, .search-card .search-row-grid');
                    const n = e => [...e.children].filter(c => getComputedStyle(c).display !== 'none').length;
                    return [n(h), n(r), getComputedStyle(r).gridTemplateColumns.split(' ').length]; }""", tab)
                self.assertEqual((head, row), (tracks, tracks), f"{tab} at {width} px")

    def test_first_seen_is_never_cut_off_or_over_the_next_column(self):
        for tab, cell in (("watchlist", ".col-label"), ("military", ".col-callsign")):
            self.page.evaluate("t => go(t)", tab)
            self.page.wait_for_selector(f"#p-{tab} .fs-chip")
            bad, shown = [], 0
            for width in self.WIDTHS:
                self.page.set_viewport_size({"width": width, "height": 900})
                over = self.page.evaluate("""s => {
                    const cell = document.querySelector(s), chip = cell.querySelector('.fs-chip');
                    if (!cell.offsetParent) return null;           // Military's Callsign goes on a phone
                    const c = cell.getBoundingClientRect(), f = chip.getBoundingClientRect();
                    return Math.ceil(Math.max(f.right - c.right, f.bottom - c.bottom, chip.scrollWidth - chip.clientWidth)); }""",
                    f"#p-{tab} .row-card {cell}")
                shown += over is not None
                if over is not None and over > 0:
                    bad.append((width, over))
            self.assertEqual(bad, [], f"{tab}: (width, px outside the cell)")
            self.assertGreater(shown, 40)
        # With room for it, it stays beside the label.
        self.page.evaluate("go('watchlist')")
        self.page.set_viewport_size({"width": 1920, "height": 900})
        tops = self.page.evaluate("[...document.querySelectorAll('#bWatch .col-label > span')].map(e => e.getBoundingClientRect().top)")
        self.assertLess(abs(tops[0] - tops[1]), 8)

    def test_searchs_sightings_header_sits_over_the_counts_and_sorts(self):
        self.misfits("search")
        for width in self.WIDTHS:
            self.page.set_viewport_size({"width": width, "height": 900})
            got = self.page.evaluate("""() => {
                const box = s => document.querySelector(s).getBoundingClientRect();
                const head = box('.search-results-header [data-c=sightings]'), cell = box('.search-results-header .h-desc');
                const desc = box('.search-results-header [data-c=type_desc]'), chip = box('.search-card .sightings-chip');
                return [Math.abs(head.right - chip.right) <= 1, head.left >= cell.left && head.right <= cell.right + 1,
                        head.left >= desc.right || head.top >= desc.bottom]; }""")
            self.assertEqual(got, [True, True, True], f"{width} px: (lined up with the counts, inside its cell, clear of Description)")
        self.page.set_viewport_size({"width": 1400, "height": 900})
        header = self.page.locator(".search-results-header [data-c=sightings]")
        for arrow, order in (("▼", "sightings:desc"), ("▲", "sightings:asc")):
            header.click()
            self.page.wait_for_function("a => document.querySelector('.search-results-header [data-c=sightings]').textContent === 'Sightings' + a", arg=arrow)
            self.assertEqual(self.page.input_value("#searchSortMobile"), order)     # the phone's menu has it too
            asked = [q for path, q in self.site.calls if path == "/api/search"][-1]
            self.assertEqual(f"{asked['order'][0]}:{asked['dir'][0]}", order)
        self.assertEqual(self.errors, [])

    def test_the_closed_details_panel_opens_inside_the_map(self):
        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.page.click("#bLive .col-callsign")
        self.advance(1000)
        self.page.wait_for_timeout(400)                     # the slide-in runs on real time
        box = self.page.evaluate("""() => {
            const o = document.getElementById('radarOverlay').getBoundingClientRect();
            const m = document.getElementById('liveMapPane').getBoundingClientRect();
            return {open: document.getElementById('radarOverlay').classList.contains('open'),
                    inside: o.left >= m.left && o.right <= m.right}; }""")
        self.assertEqual(box, {"open": True, "inside": True})


class TestPagesFitPhones(BrowserCase):
    """v3.4.208: Stats, Performance and a rarely seen plane's page were wider than a phone."""

    def fits(self, selector):
        self.page.wait_for_selector(selector)
        for width in range(340, 601, 20):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.assertEqual(self.page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, f"{width} px")
        self.assertEqual(self.errors, [])

    def test_stats(self):
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        self.open("/")
        ids = self.page.evaluate("Object.keys(SECTION_HINTS)")
        self.assertGreater(len(ids), 2)
        self.site.api["/api/stats"] = {"enabled": True, "timezone": "America/Chicago", "cards": {"unique_today": 5},
                                       "groups": [{"id": i, "label": "Coverage " + i, "cards": ["unique_today"]} for i in ids]}
        self.page.evaluate("go('stats')")
        self.fits(".stats-section-hint")

    def test_performance(self):
        report = _perf(table_sizes={"ok": True})
        for t in report["tables"]:
            t.update(rows=12_345_678, oldest_ts=1700000000, newest_ts=1781500000, span_days=943)
        self.site.api["/api/perf/diagnostics"] = report
        self.site.api["/api/status"] = _status()
        self.open("/performance", settle=600)
        self.fits(".tbl")

    def test_a_rarely_seen_plane(self):
        self.site.api["/api/live"] = {"aircraft": [], "receiver": {"lat": 40, "lon": -90, "distance_unit": "mi"}}
        self.site.api["/api/status"] = _status()
        self.site.api["/api/aircraft/A00001"] = {
            "icao": "A00001", "mode": "sparse",
            "first_seen_at": 1766421000, "last_seen_at": 1766421000,        # 22 Dec: the widest date
            "sighting_count": 1, "recent_sightings": [], "callsigns": ["DEMO1"], "last_callsign": "DEMO1"}
        self.site.api["/api/all/drill"] = {"ok": True, "total_count": 0, "sightings": []}
        self.open("/aircraft/A00001", settle=600)
        self.fits(".sparse-notice + .metrics-grid")


class TestEmergencyWarningsAreAboutNow(BrowserCase):
    """v3.4.208: Watchlist and Military keep each plane's last squawk for 30 days, so one that
    left on 7700 kept the warning up for all of them."""

    TABS = {"military": "#bMil", "watchlist": "#bWatch"}

    def setUp(self):
        super().setUp()
        self.plane = {"icao": "AE0001", "callsign": "DEMO1", "squawk": "7700", "seen_at": 1781542800 - 9 * 86400,
                      "sighting_count": 3, "watchlist_label": "Demo"}
        for path in ("/api/military", "/api/watchlist"):
            self.site.api[path] = {"aircraft": [{"icao": "AE0001", "latest": self.plane}], "special_aircraft": {}}
        self.site.api["/api/status"] = _status()

    def warned(self, tab):
        return self.page.evaluate("""([tab, body]) => ({
            tab: document.querySelector(`.tab[data-t="${tab}"]`).classList.contains('has-emergency'),
            dot: !!document.querySelector(`.tab[data-t="${tab}"] .emergency-dot`),
            pill: !!document.querySelector(`#p-${tab} .emerg-count-pill`),
            row: !!document.querySelector(body + ' .row-emergency')})""", [tab, self.TABS[tab]])

    def refresh(self):
        self.page.evaluate("refresh()")
        self.page.wait_for_timeout(300)

    def test_an_old_emergency_squawk_is_not_a_warning(self):
        self.site.api["/api/live"] = {"aircraft": [], "receiver": {}, "last_updated": 1781542800}
        self.open("/")
        self.refresh()
        for tab, body in self.TABS.items():
            with self.subTest(tab=tab):
                self.assertEqual(self.warned(tab), {"tab": False, "dot": False, "pill": False, "row": False})
                self.assertIn("7700", self.page.text_content(body + " .col-squawk"), "the row keeps its last squawk")

    def test_it_warns_while_the_plane_is_here_and_clears_when_it_leaves(self):
        here = {"aircraft": [{**self.plane, "icao": "ae0001"}], "receiver": {}, "last_updated": 1781542800}
        self.site.api["/api/live"] = here
        self.open("/")
        self.refresh()
        on = {"tab": True, "dot": True, "pill": True, "row": True}
        for tab in self.TABS:
            self.assertEqual(self.warned(tab), on, tab)
        self.assertTrue(self.page.evaluate("document.querySelector('.tab[data-t=live]').classList.contains('has-emergency')"))
        self.site.api["/api/live"] = {**here, "aircraft": []}
        self.refresh()
        for tab in self.TABS:
            self.assertEqual(self.warned(tab), dict.fromkeys(on, False), tab)
        self.assertEqual(self.errors, [])


class TestBundledFonts(BrowserCase):
    """v3.4.188: the pages draw with the fonts that ship in static/fonts/, and none asks Google."""

    def test_pages_load_the_bundled_fonts(self):
        self.site.api["/api/live"] = _aircraft(1)
        self.site.api["/api/status"] = _status()
        asked = []
        self.page.on("request", lambda r: asked.append(r.url))
        for path in ("/", "/board?mode=board", "/status"):
            with self.subTest(page=path):
                self.open(path)
                self.advance(1000)
                self.page.evaluate("document.fonts.ready")
                loaded = self.page.evaluate("[...document.fonts].filter(f => f.status === 'loaded').map(f => f.family)")
                self.assertIn("Outfit", loaded)
                self.assertIn("JetBrains Mono", loaded)
        self.assertEqual([u for u in asked if "fonts.g" in u], [])
        self.assertTrue(any(u.endswith(".woff2") and "/static/fonts/" in u for u in asked))
        self.assertEqual(self.errors, [])


class TestConfigTakeoffsAndLandings(_ConfigPage):
    """Configuration: the retention line and the Stats section (v3.4.184)."""

    def test_the_retention_line_and_the_stats_group_are_there(self):
        self.open_config(_ntfy_status("not_installed"))
        self.tab("retention")
        sel = 'input[data-path="retention.airport_days"]'
        self.page.fill(sel, "400")
        self.page.dispatch_event(sel, "input")
        self.page.dispatch_event(sel, "change")
        self.assertEqual(int(self.page.evaluate("getAt(workingConfig, 'retention.airport_days')")), 400)
        self.tab("stats")
        self.assertIsNotNone(self.page.query_selector('input[data-path="stats.groups.airports"]'))
        self.assertIn("Busiest airports, last 30 days", self.page.inner_text("body"))
        self.assertEqual(self.errors, [])


class TestEverySettingIsOnTheConfigurationPage(_ConfigPage):
    """Nothing may be settable only in config.yaml: each setting in config.yaml.example has a
    control on the Configuration page, and so does each Stats card the server knows."""

    # Settings with an editor of their own, which doesn't carry the setting's path.
    OWN_EDITOR = {
        "demo.enabled": "the Demo tab's switch-to-real wizard",
        "flightaware.monthly_limit": "shown as a monthly dollar budget",
        "military.callsign_prefixes": "a list editor",
        "military.icao_prefixes": "a list editor",
        "military.special_aircraft": "a list editor",
        "notifications.enabled": "the Enable / Disable button",
        "stats.groups_order": "dragging the groups",
        "stats.range_rose.distance_buckets": "one comma-separated field",
        "watchlist": "the Watchlist tab on the main page",
    }

    def paths_on_the_page(self):
        found = set()
        for tab in self.page.evaluate("TABS.map(t => t.id)"):
            self.tab(tab)
            found |= set(self.page.eval_on_selector_all("#content [data-path]", "els => els.map(e => e.dataset.path)"))
        return found

    def test_every_setting_and_stats_card(self):
        import yaml
        example = yaml.safe_load((ROOT / "config.yaml.example").read_text())
        def leaves(node, path=""):
            if isinstance(node, dict) and node:
                return [p for k, v in node.items() for p in leaves(v, f"{path}.{k}".strip("."))]
            return [path]
        settings = {p for p in leaves(example) if not any(p == own or p.startswith(own + ".") for own in self.OWN_EDITOR)}
        self.assertGreater(len(settings), 100)
        with mock.patch.dict(_CONFIG, example, clear=True):
            self.open_config(_ntfy_status("not_installed"))
            on_page = self.paths_on_the_page()
        self.assertEqual([p for p in self.OWN_EDITOR if p in on_page], [], "these don't need to be exceptions")
        self.assertEqual(sorted(settings - on_page), [], "settings with no control on the Configuration page")
        server = (ROOT / "server.py").read_text()
        cards = {f"stats.cards.{c}" for c in re.findall(r'card_check\("([a-z]\w+)"\)', server)}
        self.assertGreater(len(cards), 20)
        self.assertEqual(sorted(cards - on_page), [], "Stats cards that can't be turned off on the page")
        self.assertEqual(self.errors, [])


class TestConfigAlerts(_ConfigPage):
    """Configuration → Alerts, and the settings that used to be only in config.yaml."""

    def setUp(self):
        super().setUp()
        self.saved = copy.deepcopy(_CONFIG)
        self.addCleanup(lambda: (_CONFIG.clear(), _CONFIG.update(self.saved)))

    def now(self, path):
        return self.page.evaluate(f"getAt(workingConfig, {json.dumps(path)})")

    def test_the_two_tabs_are_set_separately(self):
        self.open_config(_ntfy_status("not_installed"))
        self.tab("alerts")
        self.assertEqual(self.page.eval_on_selector_all("#content .section-title", "els => els.map(e => e.textContent)"),
                         ["Watchlist tab", "Emergencies tab"])
        # Nothing saved yet for emergencies: what the server does by default.
        self.assertTrue(self.page.is_checked('[data-path="emergency_alerts.enabled"]'))
        self.assertEqual(self.page.input_value('[data-path="emergency_alerts.trigger"]'), "continuous_dismissable")
        self.assertEqual(self.page.input_value('[data-path="emergency_alerts.color"]'), "#ef4444")
        self.page.select_option('[data-path="emergency_alerts.trigger"]', "live")
        self.page.fill('[data-path="emergency_alerts.color"]', "#00aaff")
        self.assertEqual(self.now("emergency_alerts"), {"trigger": "live", "color": "#00aaff"})
        self.assertEqual(self.now("watchlist_alerts"), self.saved["watchlist_alerts"])
        self.assertEqual(self.page.input_value('[data-path="watchlist_alerts.color"]'), "#f59e0b")
        self.assertTrue(self.page.evaluate("tabIsDirty('alerts')"))
        self.assertEqual(self.page.evaluate("tabForPath('emergency_alerts.color')"), "alerts")
        self.assertEqual(self.errors, [])

    def test_a_checkbox_starts_where_the_fields_do(self):
        self.open_config(_ntfy_status("not_installed"))
        self.tab("alerts")
        left = lambda s: self.page.query_selector(s).bounding_box()["x"]
        self.assertLess(abs(left('[data-path="emergency_alerts.enabled"]') - left('[data-path="emergency_alerts.trigger"]')), 5)

    def test_the_update_message_has_one_switch_on_two_tabs(self):
        self.open_config(_ntfy_status("not_installed"))
        box = '[data-path="updates.github.notify.ntfy"]'
        self.tab("notifications")
        self.assertFalse(self.page.is_checked(box))
        self.page.check(box)
        self.tab("updates")
        self.assertTrue(self.page.is_checked(box))
        # Notifications turned off: the page says nothing will be sent, and where to go.
        hint = self.page.locator(".form-label-hint", has_text="Aerodrome update")
        self.assertNotIn("nothing is sent", hint.inner_text())
        self.tab("notifications")
        self.page.evaluate("nfStateClickDisable()")
        self.tab("updates")
        self.assertIn("nothing is sent until you turn them on", hint.inner_text())
        self.page.uncheck(box)
        hint.locator("a").click()
        self.page.wait_for_function("activeTab === 'notifications'")
        self.assertFalse(self.page.is_checked(box))

    def test_the_disk_percentage_is_stored_as_a_fraction(self):
        self.open_config(_ntfy_status("not_installed"))
        self.tab("notifications")
        field = '[data-path="notifications.capacity.disk_free_pct_floor"]'
        self.assertEqual(self.page.input_value(field), "5")
        self.page.fill(field, "7.5")
        self.assertEqual(self.now("notifications.capacity.disk_free_pct_floor"), 0.075)
        self.tab("alerts")
        self.tab("notifications")
        self.assertEqual(self.page.input_value(field), "7.5")


class TestConfigNoAircraftWarning(_ConfigPage):
    """Configuration → Receiver → "Warn about no aircraft": the approved list,
    the auto option following the poll interval, and a saved number that isn't
    on the list shown in time order so the page tells the truth."""

    SEL = 'select[data-path="receiver.no_aircraft_warning"]'
    AUTO = ["auto", "After 3 polls (3 minutes)"]      # _CONFIG poll_interval is 60

    def open_receiver(self, saved=None, poll_interval=None):
        cfg = json.loads(json.dumps(_CONFIG))
        if poll_interval is not None:
            cfg["receiver"]["poll_interval"] = poll_interval
        if saved is not None:
            cfg["receiver"]["no_aircraft_warning"] = saved
        self.page.set_viewport_size({"width": self.WIDTH, "height": 900})
        self.site.api["/api/config"] = cfg
        self.site.api["/api/ntfy/status"] = _ntfy_status("not_installed")
        self.site.api["/api/status"] = _status()
        self.site.api["/api/notifications/stats"] = {"ok": True, "stats": None}
        self.site.api["/api/notifications/recent"] = {"ok": True, "items": []}
        self.open("/config")
        self.advance(1000)
        self.tab("receiver")
        self.assertEqual(self.errors, [])

    def options(self):
        return self.page.eval_on_selector_all(self.SEL + " option",
                                              "os => os.map(o => [o.value, o.textContent])")

    def test_the_list_and_its_order(self):
        self.open_receiver()
        self.assertEqual(self.options(), [
            self.AUTO,
            ["10", "After 10 minutes"], ["30", "After 30 minutes"], ["60", "After 1 hour"],
            ["180", "After 3 hours"], ["720", "After 12 hours"], ["0", "Never"],
        ])
        self.assertEqual(self.page.input_value(self.SEL), "auto")   # unset config shows auto

    def test_the_auto_option_follows_the_poll_interval(self):
        # exact times, not rounded guesses: 90 s is "90 seconds", 90 min is "90 minutes"
        for pi, label in ((20, "After 3 polls (1 minute)"), (5, "After 3 polls (15 seconds)"),
                          (30, "After 3 polls (90 seconds)"), (1800, "After 3 polls (90 minutes)")):
            with self.subTest(poll_interval=pi):
                self.open_receiver(poll_interval=pi)
                self.assertEqual(self.options()[0], ["auto", label])

    def test_an_unlisted_number_shows_in_order_and_stays_selected(self):
        self.open_receiver(saved=45)
        self.assertEqual(self.options(), [
            self.AUTO,
            ["10", "After 10 minutes"], ["30", "After 30 minutes"], ["45", "After 45 minutes"],
            ["60", "After 1 hour"], ["180", "After 3 hours"], ["720", "After 12 hours"], ["0", "Never"],
        ])
        self.assertEqual(self.page.input_value(self.SEL), "45")

    def test_a_saved_one_minute_reads_singular(self):
        self.open_receiver(saved=1)
        self.assertEqual(self.options()[1], ["1", "After 1 minute"])   # in order, and grammatical
        self.assertEqual(self.page.input_value(self.SEL), "1")

    def test_picks_round_trip_as_the_right_type_without_looking_changed(self):
        self.open_receiver(saved=30)
        self.page.select_option(self.SEL, "auto")
        self.assertEqual(self.page.evaluate("getAt(workingConfig, 'receiver.no_aircraft_warning')"), "auto")
        self.page.select_option(self.SEL, "0")
        self.assertEqual(self.page.evaluate("getAt(workingConfig, 'receiver.no_aircraft_warning')"), 0)
        self.page.select_option(self.SEL, "30")
        self.assertEqual(self.page.evaluate("getAt(workingConfig, 'receiver.no_aircraft_warning')"), 30)
        self.advance(250, step=100)
        self.assertEqual(self.page.inner_text("#saveStatus"), "No unsaved changes")


_CONTRAST_JS = """(sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const rgba = (s) => {
        const m = s.match(/([\\d.]+),\\s*([\\d.]+),\\s*([\\d.]+)(?:,\\s*([\\d.]+))?/);
        return m ? [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]] : null;
    };
    const chan = (c) => { c /= 255;
        return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); };
    const lum = (c) => 0.2126 * chan(c[0]) + 0.7152 * chan(c[1]) + 0.0722 * chan(c[2]);
    const fg = rgba(getComputedStyle(el).color);
    let bg = null;
    for (let n = el; n && !bg; n = n.parentElement) {
        const c = rgba(getComputedStyle(n).backgroundColor);
        if (c && c[3] >= 1) bg = c;
    }
    if (!fg || !bg) return null;
    const a = lum(fg), b = lum(bg);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}"""


class TestUpdatesSignature(BrowserCase):
    """The Local update card says whether the staged release is signed."""

    def show(self, signature, **kw):
        self.site.api["/api/updates/local/check"] = {
            "available": True, "status": "newer", "has_main_py": True,
            "current_version": "1.0.0", "update_version": "1.0.1",
            "install_dir": "/opt/aerodrome", "sudoers": {"can_verify": True, "needs_refresh": False},
            "preflight": {"ok": True, "problems": []}, "reason": "server reason", **kw}
        if signature is not None:
            self.site.api["/api/updates/local/check"]["signature"] = {
                "signed": False, "code": "unsigned", "message": "It has no signature.",
                "files": [], "key": None, "refused": False, **signature}
        self.page.goto(BASE + "/updates")
        self.page.wait_for_function(
            "document.getElementById('localBadge').textContent !== 'checking…'")

    def card(self):
        return self.page.evaluate("""() => ({
            badge: document.getElementById('localBadge').textContent,
            line: document.getElementById('stagedSig').textContent,
            lineShown: document.getElementById('stagedSig').offsetParent !== null
                       && document.getElementById('stagedSigLabel').offsetParent !== null,
            boxes: [...document.querySelectorAll('#localStatus > .status-msg')]
                     .map(b => [b.classList[1], b.innerText.trim()]),
            apply: !!document.querySelector('#btnApply:not([disabled])')})""")

    def test_signed(self):
        self.show({"signed": True, "code": "ok", "message": "Signed release."})
        c = self.card()
        self.assertEqual((c["badge"], c["line"], c["lineShown"], c["apply"]),
                         ("ready", "✓ Signed", True, True))
        self.assertEqual([k for k, _ in c["boxes"]], ["ready"])
        self.assertEqual(self.errors, [])

    def test_unsigned_warns_and_can_still_be_applied(self):
        self.show({})
        c = self.card()
        self.assertEqual((c["badge"], c["line"], c["lineShown"], c["apply"]),
                         ("not signed", "Not signed", True, True))
        self.assertEqual([k for k, _ in c["boxes"]], ["warn", "ready"])
        self.assertIn("This isn't a signed Aerodrome release. It has no signature. Only apply",
                      c["boxes"][0][1])

    def test_changed_files_are_named_and_escaped(self):
        self.show({"code": "files_differ", "message": "7 of its files don't match the signed list.",
                   "files": ["<img src=x onerror=boom()>.py (extra)", "server.py (changed)",
                             "a (b).py (missing)", "d.py (extra)", "e.py (extra)", "f.py (extra)",
                             "g.py (extra)"]})
        text = self.card()["boxes"][0][1]
        self.assertIn("signed list: <img src=x onerror=boom()>.py (extra), server.py (changed), "
                      "a (b).py (missing), d.py (extra), e.py (extra), and more. Only apply", text)
        self.assertEqual(self.page.locator("#localStatus img").count(), 0)
        self.assertEqual(self.errors, [])

    def test_refused_offers_no_apply(self):
        self.show({"refused": True}, available=False)
        c = self.card()
        self.assertEqual((c["badge"], c["line"], c["apply"]), ("not signed", "Not signed", False))
        self.assertEqual([k for k, _ in c["boxes"]], ["err"])
        self.assertIn("so it can't be installed. It has no signature. Download", c["boxes"][0][1])
        self.assertFalse(self.page.locator("#localInstructions").is_visible())

    def test_nothing_to_say(self):
        for signature, kw in ((None, {}),                    # an older server
                              (None, {"available": False, "update_version": None, "staged": "none"})):
            self.show(signature, **kw)
            self.assertFalse(self.card()["lineShown"])
            self.assertNotIn("signed", " ".join(t for _, t in self.card()["boxes"]))


class TestTextContrast(BrowserCase):
    """WCAG AA (4.5:1) for themed text, measured in the browser from live
    computed styles: each element's `color` against the first opaque
    `background-color` found by walking up from it."""

    AA = 4.5

    def themed(self, theme):
        """A fresh /config page with `theme` saved and the OS scheme matching."""
        self.context.close()
        self.context = self.browser.new_context(
            timezone_id=self.TIMEZONE, service_workers="block", color_scheme=theme)
        self.page = self.context.new_page()
        self.page.set_default_timeout(15000)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.site = Site(self.page)
        self.page.clock.install(time=self.START)
        self.page.add_init_script(f"localStorage.setItem('aerodrome-theme', '{theme}')")
        self.open("/config")

    def assertAA(self, selector, theme, what):
        r = self.page.evaluate(_CONTRAST_JS, selector)
        self.assertIsNotNone(r, f"nothing on the page matches {selector}")
        self.assertGreaterEqual(r, self.AA,
                                f"{what} in {theme} theme: {r:.2f}:1 < {self.AA}:1")

    def test_alert_modal_titles_and_ok_button_meet_aa_in_both_themes(self):
        for theme in ("light", "dark"):
            self.themed(theme)
            for kind in ("error", "warning", "success", "info"):
                with self.subTest(theme=theme, kind=kind):
                    # A dismissed dialog is a resolved promise; dismiss any a
                    # failed subTest left open so each kind measures its own.
                    self.page.evaluate(
                        "() => document.querySelectorAll('.alert-modal-ok')"
                        ".forEach(b => b.click())")
                    # Braces so the arrow returns undefined, not the dialog's
                    # promise — that one only resolves when the user dismisses.
                    self.page.evaluate(f"() => {{ alertModal('Title', 'Body', '{kind}'); }}")
                    self.assertAA(".alert-modal .modal-title", theme, f"{kind} dialog title")
                    self.assertAA(".alert-modal .alert-modal-ok", theme, f"{kind} OK button")
                    self.page.click(".alert-modal-ok")

    def test_copy_feedback_text_meets_aa_in_both_themes(self):
        for theme in ("light", "dark"):
            self.themed(theme)
            self.page.evaluate("""() => {
                try {
                    Object.defineProperty(navigator, 'clipboard',
                                          {value: undefined, configurable: true});
                } catch (e) {}
                const btn = document.createElement('button');
                btn.className = 'btn'; btn.id = 'contrastCopyBtn';
                btn.textContent = 'Copy';
                document.body.appendChild(btn);
            }""")
            for copied, label in ((True, "✓ copied!"), (False, "✗ blocked")):
                with self.subTest(theme=theme, result=label):
                    self.page.evaluate("ok => { document.execCommand = () => ok; }", copied)
                    self.page.evaluate("""() => {
                        copyToClipboard('x', document.getElementById('contrastCopyBtn'));
                    }""")
                    self.page.wait_for_timeout(250)   # the 150ms color transition settles
                    self.assertEqual(self.text("#contrastCopyBtn"), label)
                    self.assertAA("#contrastCopyBtn", theme, f"copy feedback {label!r}")

    def test_light_primary_button_meets_aa(self):
        self.themed("light")
        self.page.evaluate("""() => {
            const btn = document.createElement('button');
            btn.className = 'btn btn-primary'; btn.id = 'contrastPrimaryBtn';
            btn.textContent = 'Save';
            document.body.appendChild(btn);
        }""")
        self.assertAA("#contrastPrimaryBtn", "light", "primary button")


if __name__ == "__main__":
    unittest.main()
