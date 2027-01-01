"""AI apps (mcp_server.py): the protocol, the nine lookups, and what an answer may hold.

The lookups run against a real app and database holding invented aircraft. What must never
get out is planted in every place it could come from, then looked for in every answer.
"""
import asyncio
import base64
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import yaml

os.environ.setdefault("AERODROME_NO_UPDATE_CHECK", "1")   # get_app() below must never reach GitHub

import collector                                             # noqa: E402
import mcp_server as M                                       # noqa: E402
import server                                                # noqa: E402
from config_validator import requires_restart, validate_config  # noqa: E402
from schema_migrations import apply_schema_migrations        # noqa: E402
from test_request_limits_offload import _asgi, _with_ticker  # noqa: E402

REPO = Path(__file__).resolve().parent
V = M.MODERN
META = {"io.modelcontextprotocol/protocolVersion": V, "io.modelcontextprotocol/clientCapabilities": {}}


class FakeLookups:
    def __init__(self):
        self.calls = []

    def tools(self):
        return M.TOOLS

    def call(self, name, args):
        self.calls.append((name, args))
        if args == {"fail": 1}:
            raise M.Refused("not that one")
        if args == {"crash": 1}:
            raise RuntimeError("/secret/path")
        return '{"ok":1}'


class TestProtocol(unittest.TestCase):

    def setUp(self):
        self.lookups = FakeLookups()
        self.now = 1000.0
        self.srv = M.Server(self.lookups, "9.9.9", clock=lambda: self.now)

    def modern(self, method, params=None, headers=None, meta=META, **kw):
        h = {"mcp-protocol-version": V, "mcp-method": method}
        if (params or {}).get("name"):
            h["mcp-name"] = params["name"]
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        return self.srv.handle(h, json.dumps({"jsonrpc": "2.0", "id": 7, "method": method,
                                              "params": {**(params or {}), "_meta": meta}, **kw}).encode())

    def legacy(self, method, params=None, version="2025-06-18", **kw):
        return self.srv.handle({"MCP-Protocol-Version": version} if version else {},
                               json.dumps({"jsonrpc": "2.0", "id": "a", "method": method, "params": params or {}, **kw}).encode())

    def test_modern_discover_list_and_call(self):
        status, r = self.modern("server/discover")
        self.assertEqual((status, r["id"], r["result"]["supportedVersions"], r["result"]["capabilities"]), (200, 7, [V], {"tools": {}}))
        status, r = self.modern("tools/list")
        self.assertEqual((status, len(r["result"]["tools"]), r["result"]["ttlMs"]), (200, 9, 0))
        status, r = self.modern("tools/call", {"name": "overhead_now", "arguments": {"limit": 1}})
        self.assertEqual((status, r["result"]["content"], r["result"]["isError"]), (200, [{"type": "text", "text": '{"ok":1}'}], False))
        self.assertEqual(self.lookups.calls, [("overhead_now", {"limit": 1})])
        for r in (self.modern("server/discover"), self.modern("tools/list")):
            self.assertEqual(r[1]["result"]["resultType"], "complete")
            self.assertEqual(r[1]["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["version"], "9.9.9")

    def test_modern_requests_that_are_refused(self):
        call = {"name": "overhead_now", "arguments": {}}
        b64 = "=?base64?" + base64.b64encode(b"overhead_now").decode() + "?="
        self.assertEqual(self.modern("tools/call", call, {"mcp-name": b64})[0], 200)
        for what, got, status, code in (
                ("no version header", self.modern("tools/list", headers={"mcp-protocol-version": None}), 400, -32020),
                ("another version in the header", self.modern("tools/list", headers={"mcp-protocol-version": "2025-06-18"}), 400, -32020),
                ("no method header", self.modern("tools/list", headers={"mcp-method": None}), 400, -32020),
                ("another method", self.modern("tools/list", headers={"mcp-method": "tools/call"}), 400, -32020),
                ("no name header", self.modern("tools/call", call, {"mcp-name": None}), 400, -32020),
                ("another name", self.modern("tools/call", call, {"mcp-name": "statistics"}), 400, -32020),
                ("a name in other case", self.modern("tools/call", call, {"mcp-name": "Overhead_Now"}), 400, -32020),
                ("broken base64", self.modern("tools/call", call, {"mcp-name": "=?base64?!!?="}), 400, -32020),
                ("no _meta", self.modern("tools/list", meta=None), 400, -32602),
                ("no capabilities", self.modern("tools/list", meta={"io.modelcontextprotocol/protocolVersion": V}), 400, -32602),
                ("an unknown method", self.modern("resources/list"), 404, -32601)):
            with self.subTest(what):
                self.assertEqual((got[0], got[1]["error"]["code"], got[1]["id"]), (status, code, 7))
        old = {**META, "io.modelcontextprotocol/protocolVersion": "1999-01-01"}
        status, r = self.modern("tools/list", headers={"mcp-protocol-version": "1999-01-01"}, meta=old)
        self.assertEqual((status, r["error"]["code"], r["error"]["data"]), (400, -32022, {"supported": [V], "requested": "1999-01-01"}))
        self.assertEqual(self.lookups.calls, [("overhead_now", {})])
        self.assertEqual(self.srv.last_used, 1000.0)

    def test_legacy(self):
        for asked, got in (("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"), ("2031-01-01", "2025-11-25"), (None, "2025-11-25")):
            status, r = self.legacy("initialize", {"protocolVersion": asked}, version=None)
            self.assertEqual((status, r["result"]["protocolVersion"], r["id"]), (200, got, "a"))
        self.assertEqual(self.legacy("ping"), (200, {"jsonrpc": "2.0", "id": "a", "result": {}}))
        for version in (None, *M.LEGACY):
            self.assertEqual(set(self.legacy("tools/list", version=version)[1]["result"]), {"tools"})
        r = self.legacy("tools/call", {"name": "statistics"})[1]["result"]
        self.assertEqual(r, {"content": [{"type": "text", "text": '{"ok":1}'}], "isError": False})
        self.assertEqual(self.legacy("resources/list")[1]["error"]["code"], -32601)
        self.assertEqual(self.legacy("tools/list", version="1999-01-01")[0], 400)

    def test_notifications_get_no_answer(self):
        body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        self.assertEqual(self.srv.handle({}, body), (202, None))
        self.assertIsNone(self.srv.last_used)

    def test_bodies_that_arent_requests(self):
        for body, code in ((b"", -32700), (b"{", -32700), (b"\xff\xfe", -32700), (b"[" * 200000, -32700), (b"[]", -32600), (b'"x"', -32600),
                           (b'{"id":1,"method":"ping"}', -32600), (b'{"jsonrpc":"2.0","id":1}', -32600),
                           (b'{"jsonrpc":"2.0","id":null,"method":"ping"}', -32600), (b'{"jsonrpc":"2.0","id":true,"method":"ping"}', -32600),
                           (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[1]}', -32602)):
            with self.subTest(body[:40]):
                status, r = self.srv.handle({}, body)
                self.assertEqual((status, r["error"]["code"]), (400, code))
        self.assertIsNone(self.srv.last_used)

    def test_what_goes_wrong_in_a_lookup_is_told_without_details(self):
        r = self.legacy("tools/call", {"name": "statistics", "arguments": {"fail": 1}})[1]["result"]
        self.assertEqual((r["isError"], r["content"][0]["text"]), (True, "not that one"))
        with self.assertLogs("adsb.mcp", "ERROR"):
            r = self.legacy("tools/call", {"name": "statistics", "arguments": {"crash": 1}})[1]["result"]
        self.assertTrue(r["isError"])
        self.assertNotIn("secret", json.dumps(r))
        for name in ("nope", None, 5, "_call", "call"):
            self.assertEqual(self.legacy("tools/call", {"name": name})[1]["error"]["code"], -32602)

    def test_every_lookup_says_it_only_reads(self):
        self.assertEqual(len(M.TOOLS), 9)
        for t in M.TOOLS:
            self.assertEqual((t["annotations"]["readOnlyHint"], t["annotations"]["destructiveHint"]), (True, False))
            self.assertTrue(callable(getattr(M.Lookups, "_" + t["name"])))
            self.assertIs(t["inputSchema"]["additionalProperties"], False)


RX = (40.123456, -100.654321)             # the middle of nowhere
SECRET = "do-not-share"
PLANES = [  # hex, callsign, type, lat, lon, altitude, speed, more
    ("A00001", "DAL101", "B738", 40.2, -100.6, 35000, 450, {"baro_rate": 1200, "track": 90}),
    ("A00002", "N12345", "C172", 40.13, -100.65, 1200, 95, {"squawk": "7700", "baro_rate": -600}),
    ("AE0003", "RCH303", "C17", 40.9, -100.1, 28000, 400, {"track": 181}),
    ("A00004", "", "", None, None, None, None, {}),
]


def feed():
    out = []
    for icao, cs, typ, lat, lon, alt, gs, more in PLANES:
        ac = {"hex": icao.lower(), "flight": cs, "t": typ, "lat": lat, "lon": lon, "alt_baro": alt, "gs": gs, "seen": 0, **more}
        out.append({k: v for k, v in ac.items() if v is not None})
    return {"now": time.time(), "aircraft": out}


class TestLookups(unittest.TestCase):
    """The app's own functions behind it, over HTTP."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.db = str(self.dir / "history.db")
        collector.init_db(self.db)
        collector.ensure_lookup_indexes(self.db)
        conn = sqlite3.connect(self.db)
        apply_schema_migrations(conn, "test")
        now = int(time.time())
        for icao, cs, typ, lat, lon, alt, gs, _ in PLANES:
            for ago in (120, 60):
                conn.execute("INSERT INTO all_sightings (icao, callsign, aircraft_type, lat, lon, speed, altitude, seen_at) "
                             "VALUES (?,?,?,?,?,?,?,?)", (icao, cs, typ, lat, lon, gs, alt, now - ago))
            conn.execute("INSERT INTO sightings_hourly (icao, hour_bucket, sighting_count, first_seen_at, last_seen_at, last_altitude, last_speed) "
                         "VALUES (?,?,2,?,?,?,?)", (icao, (now - 60) // 3600 * 3600, now - 120, now - 60, alt, gs))
            conn.execute("INSERT INTO seen_aircraft (icao, registration, last_callsign, aircraft_type, last_lat, last_lon, "
                         "first_seen_at, last_seen_at, country, sighting_count) VALUES (?,?,?,?,?,?,?,?,'United States',2)",
                         (icao, cs if cs.startswith("N") else None, cs, typ, lat, lon, now - 90000, now - 60))
        conn.execute("INSERT INTO watchlist_sightings (icao, callsign, aircraft_type, lat, lon, speed, altitude, seen_at, watchlist_label) "
                     "VALUES ('A00002','N12345','C172',40.13,-100.65,95,1200,?,?)", (now - 60, f"{SECRET}-label"))
        conn.commit()
        conn.close()
        cfg = yaml.safe_load((REPO / "config.yaml.example").read_text())
        cfg["data"]["db_file"] = self.db
        cfg["stats"]["timezone"] = "America/Chicago"
        cfg["receiver"].update(ip="192.0.2.77", port=8078, latitude=RX[0], longitude=RX[1])
        cfg["watchlist"] = [{"icao": "A00002", "label": f"{SECRET}-label"}]
        cfg["military"]["special_aircraft"] = {"AE0003": {"label": f"{SECRET}-military", "color": "#123456"}}
        cfg["flightaware"]["api_key"] = "donotsharekey"
        cfg["map"]["carto_api_key"] = f"{SECRET}-carto"
        cfg["notifications"]["topic"] = f"{SECRET}-topic"
        cfg["display"]["show_routes"] = False
        cfg["mcp"] = {"enabled": True, "watchlist": False}
        self.cfg = cfg
        self.app = server.get_app(cfg, os.devnull)
        self.live = mock.Mock(side_effect=lambda *a, **kw: mock.Mock(json=feed, raise_for_status=lambda: None, status_code=200))
        p = mock.patch.object(server.req, "get", self.live)
        p.start()
        self.addCleanup(p.stop)

    def post(self, body, headers=(), method="POST", path="/mcp"):
        status, raw = asyncio.run(_asgi(self.app, method, path, json.dumps(body).encode() if body is not None else b"",
                                        [(b"content-type", b"application/json"), *headers]))
        return status, json.loads(raw) if raw else None

    def ask(self, tool, **args):
        status, r = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        self.assertEqual(status, 200)
        r = r["result"]
        text = r["content"][0]["text"]
        return text if r["isError"] else json.loads(text)

    @staticmethod
    def clock(ago, form="%Y-%m-%dT%H:%M"):
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(time.time() - ago, ZoneInfo("America/Chicago")).strftime(form)

    def everything(self):
        """Every answer there is, as text."""
        calls = [("overhead_now", {}), ("overhead_now", {"military_only": True}), ("search_aircraft", {"query": "today"}),
                 ("search_aircraft", {"query": "mil"}), ("search_aircraft", {"query": "7700"}), ("search_aircraft", {"query": "peak_today"}),
                 ("search_aircraft", {"query": "distance:<50"}), ("airport", {}), ("airport", {"airport": "KMCK"}),
                 ("overhead_earlier", {"time": self.clock(60)}), ("overhead_earlier", {"time": self.clock(60), "sort": "lowest"}),
                 ("airport_movements", {"airport": "KMCK"}), ("statistics", {}), ("receiver_status", {}), ("watchlist_sightings", {})]
        calls += [("aircraft_details", {"aircraft": p[0]}) for p in PLANES]
        out = {f"{n} {a}": self.ask(n, **a) for n, a in calls}
        out["tools/list"] = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[1]
        return out

    def test_off_is_a_404_and_turning_it_on_needs_no_restart(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        for off in ({"enabled": False}, {}, None, {"enabled": "yes"}):
            self.cfg["mcp"] = off
            for method in ("POST", "GET", "DELETE"):
                self.assertEqual(self.post(ping, method=method)[0], 404)
            self.assertEqual(self.post(None, method="GET", path="/api/mcp/status")[1], {"enabled": False, "last_used_seconds_ago": None})
        self.cfg["mcp"] = {"enabled": True}
        self.assertEqual(self.post(ping), (200, {"jsonrpc": "2.0", "id": 1, "result": {}}))
        self.assertEqual(self.post(None, method="GET", path="/api/mcp/status")[1]["enabled"], True)
        self.assertLess(self.post(None, method="GET", path="/api/mcp/status")[1]["last_used_seconds_ago"], 5)
        self.assertEqual([self.post(None, method=m)[0] for m in ("GET", "DELETE")], [405, 405])
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, None))

    def test_another_sites_page_and_an_unknown_name_are_refused(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(ping, [(b"origin", b"https://elsewhere.example")])[0], 403)
        self.assertEqual(self.post(ping, [(b"origin", b"http://127.0.0.1:18299")])[0], 200)

        async def rebound(scope, receive, send):
            await self.app({**scope, "headers": [(b"host", b"rebind.example")]}, receive, send)
        status, raw = asyncio.run(_asgi(rebound, "POST", "/mcp", json.dumps(ping).encode()))
        self.assertIn(status, (400, 403, 421))
        self.assertNotIn(b"result", raw)

    def test_overhead_now(self):
        j = self.ask("overhead_now")
        self.assertEqual([a["icao"] for a in j["aircraft"]], ["A00002", "A00001", "AE0003", "A00004"])      # nearest first
        near, airliner, mil, _ = j["aircraft"]
        self.assertEqual({k: near[k] for k in ("altitude_ft", "speed_kt", "distance", "vertical", "emergency")},
                         {"altitude_ft": 1200, "speed_kt": 95, "distance": 0, "vertical": "descending", "emergency": "7700 (general emergency)"})
        self.assertEqual((airliner["operator"], airliner["vertical"], airliner["heading"]), ("Delta Air Lines", "climbing", "E"))
        self.assertEqual((mil["military"], mil["heading"], mil["direction"]), (True, "S", "NNE"))
        self.assertNotIn("military", near)
        self.assertEqual([a["icao"] for a in self.ask("overhead_now", military_only=True)["aircraft"]], ["AE0003"])
        self.assertEqual([a["icao"] for a in self.ask("overhead_now", within=10)["aircraft"]], ["A00002", "A00001"])
        self.assertEqual((len(self.ask("overhead_now", limit=1)["aircraft"]), self.ask("overhead_now", limit=1)["matching"]), (1, 4))
        self.live.side_effect = OSError("http://192.0.2.77:8078 refused")
        self.assertIn("receiver didn't answer", self.ask("overhead_now"))
        self.assertNotIn("192.0.2.77", json.dumps(self.ask("overhead_now")))

    def test_what_flew_by_earlier_goes_by_how_it_flew_then(self):
        """Not by where it was last seen: that named the wrong plane for “that low plane around 3 pm”."""
        then = int(time.time()) - 86400
        conn = sqlite3.connect(self.db)
        conn.executemany("INSERT INTO all_sightings (icao, callsign, aircraft_type, lat, lon, speed, altitude, seen_at) VALUES (?,?,?,?,?,?,?,?)", [
            ("A00001", "DAL77", "B738", 40.30, -100.65, 180, 2500, then - 300),      # low then, high today
            ("A00001", "DAL77", "B738", 40.15, -100.65, 170, 900, then),
            ("A00001", "DAL77", "B738", 40.15, -100.60, 0, 0, then + 60),            # on the ground isn't low
            ("A00002", "N12345", "C172", 40.124, -100.654, 95, 4000, then + 120),    # low today, higher then
            ("AE0003", "RCH303", "C17", 40.9, -100.1, 400, 500, then + 86000)])      # another time
        conn.commit()
        conn.close()
        j = self.ask("overhead_earlier", time=self.clock(86400), sort="lowest")
        self.assertEqual([(a["icao"], a["callsign"]) for a in j["aircraft"]], [("A00001", "DAL77"), ("A00002", "N12345")])
        low = j["aircraft"][0]
        self.assertEqual((low["nearest"]["altitude_ft"], low["nearest"]["distance"], low["nearest"]["direction"]), (900, 2, "N"))
        self.assertNotIn("lowest", low)                                   # the same moment isn't said twice
        self.assertEqual((j["aircraft"][1]["tail"], j["matching"]), ("N12345", 2))
        self.assertEqual([a["icao"] for a in self.ask("overhead_earlier", time=self.clock(86400))["aircraft"]], ["A00002", "A00001"])
        self.assertEqual([a["icao"] for a in self.ask("overhead_earlier", time=self.clock(86400), within=1)["aircraft"]], ["A00002"])
        # A bare time is the last one there was, so a minute from now means yesterday.
        self.assertEqual(self.ask("overhead_earlier", time=self.clock(-120, "%H:%M"))["from"][:10], self.clock(86400 + 1800 - 120, "%Y-%m-%d"))
        self.assertEqual(self.ask("overhead_earlier", time=self.clock(6 * 3600))["matching"], 0)
        self.assertIn("no longer has that much detail", self.ask("overhead_earlier", time="2020-04-29T15:00"))
        for bad in ("25:00", "3 pm", "9999999-01-01"):
            self.assertIn("must be a time", self.ask("overhead_earlier", time=bad))

    def test_search(self):
        j = self.ask("search_aircraft", query="last:7d", sort="altitude", direction="asc")
        self.assertEqual(j["total"], 4)
        self.assertEqual([a["icao"] for a in j["aircraft"]][:3], ["A00002", "AE0003", "A00001"])
        self.assertRegex(j["aircraft"][0]["last_seen"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d-0[56]:00$")             # the receiver's own time
        self.assertEqual(self.ask("search_aircraft", query="N12345")["understood"][0], "registration: N12345")
        self.assertEqual(self.ask("search_aircraft", query="zzzz")["total"], 0)

    def test_one_aircraft_by_tail_hex_or_callsign(self):
        for what in ("N12345", "n12345", "A00002", " a00002 "):
            self.assertEqual(self.ask("aircraft_details", aircraft=what)["icao"], "A00002")
        j = self.ask("aircraft_details", aircraft="DAL101")
        self.assertEqual((j["icao"], j["sightings"], j["overhead_now"]["altitude_ft"]), ("A00001", 2, 35000))
        for what in ("N99999", "ABCDEF", "'; DROP TABLE"):
            self.assertIn("recorded here", self.ask("aircraft_details", aircraft=what))
        self.live.side_effect = OSError("down")                     # its history is still there
        self.assertNotIn("overhead_now", self.ask("aircraft_details", aircraft="N12345"))

    def test_the_route_comes_from_what_is_already_known_and_never_a_paid_lookup(self):
        self.cfg["display"]["show_routes"] = True
        found = {"found": True, "airports": [{"icao": "KMSP", "name": "Minneapolis", "lat": 44.9, "lon": -93.2},
                                             {"icao": "KDEN", "name": "Denver", "lat": 39.9, "lon": -104.7}],
                 "origin_icao": "KMSP", "origin_name": "Minneapolis", "dest_icao": "KDEN", "dest_name": "Denver"}
        import flightaware
        import route_resolver
        with mock.patch.object(route_resolver, "resolve_route", return_value=found), \
                mock.patch.object(route_resolver, "fitting_legs", return_value=[0]), \
                mock.patch.object(flightaware.Client if hasattr(flightaware, "Client") else flightaware.FlightAware, "lookup") as paid:
            j = self.ask("aircraft_details", aircraft="DAL101")
        self.assertEqual(j["route"], {"from": "KMSP", "from_name": "Minneapolis", "to": "KDEN", "to_name": "Denver"})
        paid.assert_not_called()

    def test_airports_and_statistics_and_status(self):
        self.assertIn("isn't an airport near", self.ask("airport", airport="EGLL"))
        self.assertIn("isn't an airport near", self.ask("airport_movements", airport="EGLL"))
        self.assertIn("must be a time", self.ask("airport_movements", airport="KMCK", before="soon"))
        self.assertEqual(self.ask("airport", airport="KMCK")["code"], "KMCK")
        self.assertEqual(self.ask("airport_movements", airport="mck")["airport"], "KMCK")
        self.assertIsInstance(self.ask("statistics")["today"]["aircraft"], int)
        self.assertEqual(self.ask("receiver_status")["receiver_answering"], True)
        self.cfg["stats"]["enabled"] = False
        self.assertIn("turned off", self.ask("statistics"))

    def test_bad_arguments_name_the_one_thats_wrong(self):
        for tool, args, says in (("overhead_now", {"limit": "5"}, "limit must be an integer"), ("overhead_now", {"limit": True}, "limit must be"),
                                 ("overhead_now", {"limit": 0}, "at least 1"), ("overhead_now", {"military_only": 1}, "must be a boolean"),
                                 ("overhead_now", {"zzz": 1}, "takes no 'zzz'"), ("search_aircraft", {}, "query is needed"),
                                 ("search_aircraft", {"query": "x" * 201}, "too long"), ("search_aircraft", {"query": "a", "sort": "icao"}, "must be one of"),
                                 ("statistics", {"a": 1}, "takes no 'a'")):
            with self.subTest(tool=tool, args=args):
                self.assertIn(says, self.ask(tool, **args))
        self.assertEqual(len(self.ask("overhead_now", limit=5000)["aircraft"]), 4)          # too many is just capped
        self.assertEqual(len(self.ask("overhead_now", limit=2.0)["aircraft"]), 2)

    def test_nothing_private_is_ever_in_an_answer(self):
        for watchlist in (False, True):
            self.cfg["mcp"]["watchlist"] = watchlist
            for what, answer in self.everything().items():
                text = json.dumps(answer)
                with self.subTest(what, watchlist=watchlist):
                    for private in ("40.1", "-100.6", "100.65", "192.0.2.77", "8078", str(self.dir), "history.db", "donotshare",
                                    f"{SECRET}-military", f"{SECRET}-carto", f"{SECRET}-topic", "#123456"):
                        self.assertNotIn(private, text)
                    self.assertNotRegex(text, r'"(lat|lon|latitude|longitude|last_lat|last_lon|path|url|host|ip|install_dir)"')
                    if not watchlist:
                        self.assertNotIn(SECRET, text)
                        self.assertNotRegex(text, r'"(on_)?watchlist"')
                    for km in re.findall(r'"(?:last_)?distance": ?([\d.]+)', text):
                        self.assertNotIn(".", km)

    def test_the_watchlist_only_when_its_own_box_is_ticked(self):
        names = lambda: [t["name"] for t in self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[1]["result"]["tools"]]
        self.assertNotIn("watchlist_sightings", names())
        for call in (("watchlist_sightings", {}), ("search_aircraft", {"query": "wl"}), ("search_aircraft", {"query": "C172 Watchlist today"})):
            self.assertIn("isn't shared with AI apps", self.ask(call[0], **call[1]))
        self.cfg["mcp"]["watchlist"] = True
        self.assertIn("watchlist_sightings", names())
        j = self.ask("watchlist_sightings")
        self.assertEqual([(a["icao"], a["watchlist"]) for a in j["aircraft"]], [("A00002", f"{SECRET}-label")])
        self.assertEqual([a["icao"] for a in self.ask("search_aircraft", query="wl")["aircraft"]], ["A00002"])
        self.assertEqual(self.ask("overhead_now")["aircraft"][0]["watchlist"], f"{SECRET}-label")

    def test_a_long_answer_is_cut_and_says_so(self):
        rows = [{"icao": f"A{i:05X}", "callsign": "é" * 8, "type_desc": "x" * 200, "distance": i} for i in range(40)]
        text = M._text({"aircraft": rows, "total": 40})
        j = json.loads(text)
        self.assertLessEqual(len(text), M.MAX_CHARS)
        self.assertIn("left out", j["shortened"])
        self.assertEqual(j["aircraft"][0]["icao"], "A00000")
        self.assertNotIn("shortened", M._text({"aircraft": rows[:3]}))

    def test_a_slow_lookup_holds_nobody_else_up(self):
        def slow(*a, **kw):
            time.sleep(0.4)
            return mock.Mock(json=feed, raise_for_status=lambda: None, status_code=200)
        self.live.side_effect = slow
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "overhead_now"}}).encode()
        (status, _), stall = asyncio.run(_with_ticker(_asgi(self.app, "POST", "/mcp", body)))
        self.assertEqual(status, 200)
        self.assertLess(stall, 0.2)

    def test_nothing_is_written(self):
        before = Path(self.db).read_bytes()
        self.everything()
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM all_sightings").fetchone()[0], 8)
        self.assertEqual(Path(self.db).read_bytes(), before)


class TestSettings(unittest.TestCase):

    def test_validation_and_no_restart(self):
        cfg = yaml.safe_load((REPO / "config.yaml.example").read_text())
        self.assertEqual(cfg["mcp"], {"enabled": False, "watchlist": False})
        self.assertEqual(validate_config(cfg), [])
        for bad, path in (("on", "mcp"), ({"enabled": "yes"}, "mcp.enabled"), ({"watchlist": 1}, "mcp.watchlist")):
            self.assertIn(path, [p for p, _ in validate_config({**cfg, "mcp": bad})])
        self.assertFalse(requires_restart(["mcp.enabled", "mcp.watchlist"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
