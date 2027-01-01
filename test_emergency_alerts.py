"""v3.4.215: emergency alerts. The Emergencies tab's count (emergencies.summary), the message
to the phone (one per emergency, sent later if it was held back), its settings, and the three
settings that config.yaml lost because the Configuration page has one that does the job."""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")

import yaml  # noqa: E402

import collector  # noqa: E402
import emergencies  # noqa: E402
import main  # noqa: E402
import notifier  # noqa: E402
from config_validator import requires_restart, validate_config  # noqa: E402
from test_emergencies import HEX, PLANE, _Case  # noqa: E402

REPO = Path(__file__).resolve().parent


class TestSummary(_Case):

    def summary(self, now):
        import sqlite3
        conn = sqlite3.connect(self.db)
        try:
            return emergencies.summary(conn, self.cfg, int(now))
        finally:
            conn.close()

    def same_as_the_list(self, now):
        got, rows = self.summary(now), [e for e in self.listed(now)["emergencies"] if not e["brief"]]
        self.assertEqual(got, {"count": len(rows), "latest_at": max((e["started_at"] for e in rows), default=None),
                               "last_at": max((e["ended_at"] for e in rows), default=None)})
        return got["count"]

    def test_it_says_what_the_list_says(self):
        self.assertEqual(self.same_as_the_list(self.clock), 0)
        self.fly("7700")                                               # just started: shown while it's going on
        self.assertEqual(self.same_as_the_list(self.clock), 1)
        self.assertEqual(self.same_as_the_list(self.clock + 3600), 0)  # one sighting, long gone: a short one
        self.fly("1200")
        self.assertEqual(self.same_as_the_list(self.clock), 0)
        self.poll([dict(PLANE, hex="c0f00e", squawk="7600")])
        for _ in range(5):
            self.poll([dict(PLANE, hex="c0f00e", squawk="7600")])
        self.assertEqual(self.same_as_the_list(self.clock + 3600), 1)

    def test_only_what_the_list_can_hold(self):
        self.q("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 520) INSERT INTO emergencies "
               "(started_at, icao, code, ended_at, callsign) SELECT i * 1000, 'C0F00D', '7700', i * 1000 + 300, '' FROM n")
        self.assertEqual(self.same_as_the_list(self.clock), emergencies.MAX_LISTED)

    def test_the_api(self):
        import server
        self.fly(*["7700"] * 6)
        app = server.get_app(self.cfg, os.devnull)
        ask = lambda path: next(r.endpoint for r in app.routes if getattr(r, "path", "") == path)()
        with mock.patch("server.time.time", return_value=self.clock):
            self.assertEqual(json.loads(json.dumps(ask("/api/emergencies/summary"))),
                             {"count": 1, "latest_at": int(self.clock) - 75, "last_at": int(self.clock), "last_updated": int(self.clock)})
        self.assertEqual(ask("/api/ui-config")["emergency_alerts"],
                         {"enabled": True, "trigger": "continuous_dismissable", "effect": "pulse_dot", "color": "#ef4444"})


class TestPhoneMessage(_Case):
    """The real collector and the real notifier; only the post to ntfy is replaced."""

    def setUp(self):
        super().setUp()
        self.sent, self.works = [], True
        self.n = notifier.Notifier(dict(self.settings(), rate_limit_per_hour=0))
        def post(url, title, body, priority, tags=None, click_url=None, actions=None):
            if self.works:
                self.sent.append((title, body, click_url))
            return (True, 200, "") if self.works else (False, 0, "down")
        for p in (mock.patch.object(self.n, "_post_ntfy", side_effect=post),
                  mock.patch.object(collector, "_notifier", self.n),
                  mock.patch.dict(collector._emergency_by_icao, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def settings(self, **more):
        return {"enabled": True, "url": "http://ntfy.example/topic", "public_url": "http://aerodrome.example",
                "events": {"emergency_squawk": True}, "cooldown_minutes": {"emergency_squawk": 0}, **more}

    def test_one_message_per_emergency_even_with_no_cooldown(self):
        self.fly("1200", "7700", "7700", "", "7700", "1200", "7700")   # dialed away and back: the same one
        self.assertEqual(len(self.sent), 1)
        title, body, tap = self.sent[0]
        self.assertEqual(title, "Emergency squawk 7700 - DEMO1")
        self.assertEqual(body, f"DEMO1 ({HEX}) is squawking 7700 (general emergency). Type: unknown. "
                               f"Altitude: {PLANE['alt_baro']:,} ft.")
        self.assertEqual(tap, f"http://aerodrome.example/?tab=emergencies&icao={HEX}&highlight=1")
        self.assertEqual(len(self.kept()), 1)                          # as the tab lists it
        self.fly("7600")
        self.assertEqual([t for t, *_ in self.sent[1:]], ["Emergency squawk 7600 - DEMO1"])

    def test_the_cooldown_holds_the_next_one_and_then_lets_it_go(self):
        self.n.update_config(self.settings(cooldown_minutes={"emergency_squawk": 1}))
        self.fly("7700", "7600")
        self.assertEqual(len(self.sent), 1)
        self.fly("7600", "7600", "7600")
        self.assertEqual([t[:21] for t, *_ in self.sent], ["Emergency squawk 7700", "Emergency squawk 7600"])

    def test_one_held_by_quiet_hours_goes_out_after_them(self):
        with mock.patch.object(self.n, "_in_quiet_hours", return_value=True):
            self.fly("7700", "7700", "7700")
        self.assertEqual(self.sent, [])
        self.assertEqual([r["reason"] for r in self.n._recent], ["quiet_hours"])       # one line in the log, not three
        self.fly("7700", "7700")
        self.assertEqual(len(self.sent), 1)

    def test_one_that_ended_in_quiet_hours_is_never_sent(self):
        with mock.patch.object(self.n, "_in_quiet_hours", return_value=True):
            self.fly("7700", "7700", "1200")
        self.fly("1200", "1200")
        self.assertEqual(self.sent, [])

    def test_a_failed_send_is_tried_again_after_a_wait(self):
        self.works = False
        self.fly("7700", "7700", "7700")
        self.assertEqual(self.n._post_ntfy.call_count, 1)              # not once per poll
        self.works = True
        self.fly(*["7700"] * 4)                                        # a minute later
        self.assertEqual(len(self.sent), 1)

    def test_a_server_that_just_failed_doesnt_hold_the_first_try(self):
        self.n._send_hold_until = self.clock + 9999
        self.fly("7700")
        self.assertEqual(len(self.sent), 1)

    def test_back_after_leaving_range_is_a_new_one(self):
        self.fly("7700")
        self.clock += emergencies.OUT_OF_RANGE + 60
        self.fly("7700")
        self.assertEqual(len(self.sent), 2)
        self.clock += emergencies.OUT_OF_RANGE + 60
        self.poll([dict(PLANE, hex="c0f00e", squawk="1200")])
        self.assertEqual(collector._emergency_by_icao, {})             # forgotten once it can't go on

    def test_off_sends_nothing(self):
        self.n.update_config(self.settings(events={"emergency_squawk": False}))
        self.fly("7700", "7700")
        self.assertEqual(self.sent, [])

    def test_the_route_when_lookups_for_alerts_are_on(self):
        with mock.patch.object(collector, "_alert_route_line", return_value=lambda: "Route: KAAA → KBBB") as line:
            self.fly("7700")
        self.assertEqual(line.call_args.args[1], "DEMO1")
        self.assertTrue(self.sent[0][1].endswith("\nRoute: KAAA → KBBB"))


class TestOneSwitchPerMessage(unittest.TestCase):

    def send(self, event, cfg):
        n = notifier.Notifier(dict({"enabled": True, "url": "http://ntfy.example/topic"}, **cfg))
        with mock.patch.object(n, "_post_ntfy", return_value=(True, 200, "")):
            return n.notify(event, "t", "b")

    def test_the_switch_on_the_page_is_enough(self):
        for event in ("update_available", "capacity_recovered"):
            for events in ({}, {event: False}):
                with self.subTest(event=event, events=events):
                    self.assertTrue(self.send(event, {"events": events}))
                    self.assertFalse(self.send(event, {"events": events, "enabled": False}))
        self.assertFalse(self.send("watchlist_hit", {"events": {}}))

    def test_what_remembers_sent_messages_doesnt_grow(self):
        n = notifier.Notifier({"enabled": True, "url": "http://ntfy.example/topic", "rate_limit_per_hour": 0,
                               "events": {"emergency_squawk": True}})
        with mock.patch.object(n, "_post_ntfy", return_value=(True, 200, "")):
            for i in range(notifier.ONCE_REMEMBERED + 20):
                n.notify("emergency_squawk", "t", "b", once=str(i))
        self.assertEqual(len(n._once), notifier.ONCE_REMEMBERED)


class TestSettings(unittest.TestCase):

    def setUp(self):
        self.cfg = yaml.safe_load((REPO / "config.yaml.example").read_text())

    def problems(self, **alerts):
        return [p for p, _ in validate_config(dict(self.cfg, emergency_alerts=alerts)) if p.startswith("emergency")]

    def test_validation(self):
        self.assertEqual(validate_config(self.cfg), [])
        for trigger in ("continuous", "continuous_dismissable", "live"):
            self.assertEqual(self.problems(trigger=trigger, effect="flash", enabled=False, color="#123456"), [])
        for key, bad in (("trigger", "new"), ("effect", "spin"), ("enabled", "yes"), ("color", "red")):
            self.assertEqual(self.problems(**{key: bad}), [f"emergency_alerts.{key}"])
        self.assertTrue(validate_config(dict(self.cfg, emergency_alerts=["x"])))

    def test_notifications_can_be_turned_off_with_update_messages_on(self):
        self.cfg["updates"]["github"]["notify"]["ntfy"] = True
        self.cfg["notifications"].update(enabled=False)
        self.assertEqual(validate_config(self.cfg), [])

    def test_no_restart(self):
        self.assertFalse(requires_restart(["emergency_alerts.color", "emergency_alerts"]))

    def test_an_older_file_is_still_accepted(self):
        old = copy.deepcopy(self.cfg)
        old["notifications"]["events"].update(update_available=True, capacity_recovered=False)
        old["notifications"]["cooldown_minutes"]["update_available"] = 1440
        self.assertEqual(validate_config(old), [])


class TestOldSettingsGoAway(unittest.TestCase):
    """The start after the update: a config.yaml as 3.4.214 wrote it."""

    EVENTS = """    capacity_low: true         # mine: the disk
    capacity_recovered: {recovered}   # mine: and back
    update_available: false    # mine: updates
                               # second line of it

  # Mine: how often.
  cooldown_minutes:
    watchlist_hit: 10
    special_aircraft: 30
    emergency_squawk: 45
    update_available: 1440     # mine: a day

  # Mine: at most.
"""

    def migrate(self, recovered="true"):
        d = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        path = d / "config.yaml"
        example = (REPO / "config.yaml.example").read_text()
        a, b = example.index("    capacity_low: true"), example.index("  rate_limit_per_hour:")
        ea, eb = example.index("# --- Emergency alerts ---"), example.index("# --- Notifications (ntfy")
        path.write_text(example[:ea] + example[eb:a] + self.EVENTS.replace("{recovered}", recovered) + example[b:])
        self.before = yaml.safe_load(path.read_text())
        with mock.patch.object(main, "CONFIG_PATH", path), contextlib.redirect_stdout(io.StringIO()) as out:
            got = main.migrate_config(copy.deepcopy(self.before))
            text = path.read_text()
            self.assertEqual(yaml.safe_load(text), got)
            main.migrate_config(copy.deepcopy(got))
        self.assertEqual(path.read_text(), text)                       # the next start changes nothing
        self.out = out.getvalue()
        return got, text

    def test_they_go_and_everything_else_stays(self):
        got, text = self.migrate()
        want = copy.deepcopy(self.before)
        del want["notifications"]["events"]["capacity_recovered"], want["notifications"]["events"]["update_available"]
        del want["notifications"]["cooldown_minutes"]["update_available"]
        want["emergency_alerts"] = {"enabled": True, "trigger": "continuous_dismissable", "effect": "pulse_dot", "color": "#ef4444"}
        self.assertEqual(got, want)
        self.assertIn("removed 3 deprecated", self.out)
        # The comments above the settings that come next are still there, once.
        for comment in ("# mine: the disk", "  # Mine: how often.\n  cooldown_minutes:", "  # Mine: at most.\n  rate_limit_per_hour:"):
            self.assertEqual(text.count(comment), 1, comment)
        self.assertNotIn("mine: updates", text)

    def test_back_to_normal_turned_off_by_hand_stays_off(self):
        self.assertTrue(self.migrate()[0]["notifications"]["capacity"]["recovery_notification"])
        self.assertFalse(self.migrate("false")[0]["notifications"]["capacity"]["recovery_notification"])

    def test_without_ruamel(self):
        cfg = copy.deepcopy(yaml.safe_load((REPO / "config.yaml.example").read_text()))
        cfg["notifications"]["events"]["capacity_recovered"] = False
        self.assertEqual(main._strip_deprecated_keys(cfg), ["notifications.events.capacity_recovered"])
        self.assertFalse(cfg["notifications"]["capacity"]["recovery_notification"])
        self.assertEqual(main._strip_deprecated_keys({"notifications": None}), [])


if __name__ == "__main__":
    unittest.main()
