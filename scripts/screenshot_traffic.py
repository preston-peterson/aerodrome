"""Invented air traffic around San Francisco Bay, for scripts/screenshots.py.

history() plays DAYS days of it through the real collector into a throwaway
database, and Sky.aircraft_json() goes on answering as the receiver would. The
app then shows what it would show for traffic like this: flights, takeoffs and
landings, stats, emergencies. Nothing is made up for a page by hand, so the
pictures can't fall behind the app.

No aircraft here is real. US tail numbers are ones the FAA has no record of
(TAILS), the others come from parts of each country's block that aren't
handed out, and the receiver is in the middle of the bay.
"""
import bisect
import json
import math
import random
import time
from pathlib import Path
from unittest import mock

import aircraft_age
import collector
import faa_types
import hexdb_resolver
import pia

REPO = Path(__file__).resolve().parent.parent
RECEIVER = (37.5, -122.1)
TIMEZONE = "America/Los_Angeles"
DAYS = 8
POLL = 60
SEED = 42

# callsign prefix: (tail suffix, registered owner, [(type, description, category, how many)])
AIRLINES = {
    "UAL": ("UA", "United Airlines Inc", [("B739", "BOEING 737-900", "A3", 10), ("B738", "BOEING 737-800", "A3", 9),
                                          ("A320", "AIRBUS A-320", "A3", 7), ("B77W", "BOEING 777-300ER", "A5", 5)]),
    "SWA": ("WN", "Southwest Airlines Co", [("B738", "BOEING 737-800", "A3", 16), ("B38M", "BOEING 737 MAX 8", "A3", 14),
                                            ("B737", "BOEING 737-700", "A3", 12)]),
    "ASA": ("AS", "Alaska Airlines Inc", [("B739", "BOEING 737-900", "A3", 10), ("B39M", "BOEING 737 MAX 9", "A3", 7)]),
    "SKW": ("SY", "SkyWest Airlines Inc", [("E75L", "EMBRAER ERJ-170-200 (long wing)", "A3", 18),
                                           ("CRJ7", "BOMBARDIER CRJ-700", "A3", 8)]),
    "DAL": ("DN", "Delta Air Lines Inc", [("A321", "AIRBUS A-321", "A3", 12), ("BCS3", "AIRBUS A-220-300", "A3", 8)]),
    "AAL": ("NN", "American Airlines Inc", [("A21N", "AIRBUS A-321neo", "A3", 10), ("B738", "BOEING 737-800", "A3", 10)]),
    "JBU": ("JB", "JetBlue Airways Corp", [("A320", "AIRBUS A-320", "A3", 8)]),
    "FDX": ("FD", "Federal Express Corp", [("B77L", "BOEING 777-F", "A5", 4), ("B763", "BOEING 767-300", "A5", 5)]),
}
# Tail numbers nobody had: registered, reserved or deregistered, in the FAA's full files of December 2026.
# us_plane() skips one that has since turned up in the lists Aerodrome ships.
TAILS = {
    "UA": ("267 275 276 277 279 282 286 289 343 363 380 391 397 506 507 531 580 581 582 583 584 585 586 594 703 705 707 710 947 "
           "948 965"),
    "WN": ("353 361 363 384 387 395 505 512 536 541 571 582 593 596 621 626 631 635 668 674 707 712 740 746 769 794 798 803 809 "
           "811 813 817 822 824 841 852 873 874 882 890 989 991"),
    "AS": "197 460 498 499 507 567 630 670 728 764 773 806 909 913 942 985 994",
    "SY": "362 372 385 386 388 390 397 442 455 484 597 605 619 622 664 667 669 671 689 795 939 944 950 964 966 997",
    "DN": "268 269 297 401 411 436 542 554 572 599 659 725 746 753 760 763 772 782 791 981",
    "NN": "279 295 366 377 380 393 396 437 438 454 465 484 514 542 679 706 725 745 758 784",
    "JB": "367 673 841 846 853 854 862 880",
    "FD": "283 326 588 589 591 592 594 642 699",
    "GA": """
        1044X 1265K 4363Q 4472V 4510X 4518X 4529V 4547P 4968Q 5329E 5370K 5374Q 5378X 5410X 5482V 5491Q 5492X 5758X 5815K 5843P
        5861Q 5895X 5901K 5904K 5911K 5922Q 5934K 5942V 5954K 5979V 5989K 6244Q 6452V 6473V 6487E 6515P 6520V 6595X 6610H 6660P
        6746H 6759P 6759V 6791V 6793V 6873Q 7093Q 7245Q 7278H 7296H 7438Q 7546V 7628H 7739X 7761Q 7810Q 7831K 7837E 7837K 7847K
        7852Q 7853Q 7869K 8087Q 8383X 8412H 8438Q 8719K 9271X 9346V 9385P 9419Q 9421Q 9683E 9760Q 9838X 9849X 9851Q 9870X 9884X
        9893X 9905X 9907K 9908X 9910H 9922E 9928X 9948X 9964X 9988Q""",
    "MD": "954",
    "HB": "763",
}
# From abroad: callsign prefix: (address block nobody uses yet, airline, type, description, category)
FOREIGN = {"ACA": (0xC1F200, "Air Canada", "B789", "BOEING 787-9 Dreamliner", "A5"), "WJA": (0xC1F500, "WestJet", "B38M", "BOEING 737 MAX 8", "A3"),
           "JAL": (0x87F300, "Japan Airlines", "B789", "BOEING 787-9 Dreamliner", "A5"), "BAW": (0x42F400, "British Airways", "A388", "AIRBUS A-380-800", "A5")}
MILITARY = [("RCH", 0xAEE100, "C17", "BOEING C-17 Globemaster 3", "A5"), ("NAVY", 0xAEE200, "P8", "BOEING P-8 Poseidon", "A3"),
            ("ARMY", 0xAEE300, "H60", "SIKORSKY UH-60 Black Hawk", "A7"), ("GRZLY", 0xAEE400, "C30J", "LOCKHEED C-130J Hercules", "A3")]
GA = [("C172", "CESSNA 172 Skyhawk", "A1", 105, 10), ("P28A", "PIPER PA-28 Cherokee", "A1", 105, 6),
      ("SR22", "CIRRUS SR-22", "A1", 160, 5), ("C182", "CESSNA 182 Skylane", "A1", 130, 4), ("BE36", "BEECH 36 Bonanza", "A1", 155, 3)]
GA_OWNERS = ("Example Aviation LLC", "Bay Example Flying Club Inc", "Sample Air Services Inc")

# (airport, runways for landing, runways for takeoff, arrivals a day)
AIRPORTS = [("KSFO", ("28L", "28R"), ("1L", "1R", "28R"), 95), ("KOAK", ("30",), ("30",), 48), ("KSJC", ("30L",), ("30R",), 42)]
GA_FIELDS = [("KPAO", "31"), ("KSQL", "30"), ("KHWD", "28L"), ("KLVK", "25R")]
CITIES = {  # the other end of a flight: name, the way it lies from here
    "KSEA": ("Seattle", 345), "KPDX": ("Portland", 345), "KLAX": ("Los Angeles", 140), "KSAN": ("San Diego", 140), "KPHX": ("Phoenix", 120),
    "KLAS": ("Las Vegas", 110), "KDEN": ("Denver", 75), "KORD": ("Chicago", 70), "KJFK": ("New York", 68), "KDFW": ("Dallas-Fort Worth", 100),
    "KSLC": ("Salt Lake City", 65), "KATL": ("Atlanta", 95), "PHNL": ("Honolulu", 240), "KBOI": ("Boise", 35), "KMSP": ("Minneapolis", 62)}
OVER = [    # overflights: (airlines, from, to, the way they fly past here, how many of each 10)
    (("ASA", "UAL", "SWA", "DAL", "SKW"), "KSEA", "KLAX", 155, 2.5), (("ASA", "UAL", "SWA", "DAL", "SKW"), "KLAX", "KSEA", 335, 2.5),
    (("SWA", "ASA", "AAL", "FDX"), "KPDX", "KSAN", 152, 1.5), (("SWA", "ASA", "AAL", "FDX"), "KSAN", "KPDX", 332, 1.5),
    (("UAL", "DAL", "AAL"), "PHNL", "KDEN", 62, .6), (("UAL", "DAL", "AAL"), "KDEN", "PHNL", 242, .6), (("ACA", "WJA"), "CYVR", "KLAX", 156, .4),
    (("JAL",), "RJTT", "KLAX", 128, .2), (("BAW",), "KLAX", "EGLL", 18, .2)]
NAMES = {"KSFO": "San Francisco", "KOAK": "Oakland", "KSJC": "San Jose", "CYVR": "Vancouver", "RJTT": "Tokyo", "EGLL": "London",
         **{code: name for code, (name, _) in CITIES.items()}}
HOURLY = (2, 1, 1, 1, 2, 5, 9, 11, 12, 12, 11, 11, 11, 11, 11, 11, 11, 11, 11, 10, 9, 8, 6, 4)    # traffic by hour of the day


def offset(point, bearing, nm):
    b, lat = math.radians(bearing), math.radians(point[0])
    return point[0] + nm * math.cos(b) / 60, point[1] + nm * math.sin(b) / 60 / math.cos(lat)


def leg(a, b):
    """(NM, bearing) from a to b."""
    x, y = (b[1] - a[1]) * 60 * math.cos(math.radians(a[0])), (b[0] - a[0]) * 60
    return math.hypot(x, y), math.degrees(math.atan2(x, y)) % 360


def runways():
    """{airport: (elevation, {runway name: (threshold, far end)})}"""
    out = {}
    for a in json.loads((REPO / "static" / "airports.json").read_text(encoding="utf-8"))["airports"]:
        out[a[0]] = (a[5] or 0, {n: ends for r in a[4] for n, ends in ((r[4], (r[:2], r[2:4])), (r[5], (r[2:4], r[:2])))})
    return out


class Flight:
    """points: [(lat, lon, ft, kt)], flown at those speeds from `start`."""

    def __init__(self, plane, callsign, start, points, squawk="1200", route=None, codes=()):
        for _ in range(2):      # round the corners off
            points = [points[0]] + [tuple(p + (q - p) * f for p, q in zip(a, b))
                                    for a, b in zip(points, points[1:]) for f in (.25, .75)] + [points[-1]]
        self.plane, self.callsign, self.points, self.squawk, self.route, self.codes = plane, callsign, points, squawk, route, codes
        self.at = [start]
        for a, b in zip(points, points[1:]):
            self.at.append(self.at[-1] + leg(a, b)[0] / max((a[3] + b[3]) / 2, 5) * 3600)
        self.start, self.end = start, self.at[-1]

    def state(self, t):
        i = min(max(bisect.bisect_right(self.at, t) - 1, 0), len(self.points) - 2)
        a, b, span = self.points[i], self.points[i + 1], max(self.at[i + 1] - self.at[i], 1)
        f = (t - self.at[i]) / span
        lat, lon, alt, kt = (p + (q - p) * f for p, q in zip(a, b))
        kt += 3 * math.sin(t / 97 + self.start)      # nobody holds a speed to the decimal
        squawk = next((c for c, frm, to in self.codes if frm <= (t - self.start) / (self.end - self.start) <= to), self.squawk)
        return dict(self.plane, flight=self.callsign.ljust(8), lat=round(lat, 5), lon=round(lon, 5), alt_baro=int(alt / 25) * 25,
                    gs=round(kt, 1), track=round(leg(a, b)[1], 1), baro_rate=int((b[2] - a[2]) / span * 60 / 64) * 64,
                    squawk=squawk, seen=0.4, seen_pos=0.6, messages=900 + int(t) % 5000, rssi=-14.2)


class Sky:
    def __init__(self, now, days=DAYS, midnight=None):
        self.rng = random.Random(SEED)
        self.free_at, self.flights = {}, []
        self.tails = {group: numbers.split() for group, numbers in TAILS.items()}
        self.fields = runways()
        self.midnight = midnight if midnight is not None else now - now % 86400
        self.fleet = {}
        for prefix, (suffix, owner, types) in AIRLINES.items():
            self.fleet[prefix] = [self.us_plane(suffix, t, d, c, owner, (2001, 2024)) for t, d, c, n in types for _ in range(n)]
        for prefix, (block, _, t, d, c) in FOREIGN.items():
            self.fleet[prefix] = [{"hex": f"{block + i:06x}", "t": t, "desc": d, "category": c} for i in range(8)]
        self.ga = [dict(self.us_plane("GA", t, d, c, self.rng.choice(GA_OWNERS), (1968, 2019)), kt=kt)
                   for t, d, c, kt, n in GA for _ in range(n)]
        self.military = [{"hex": f"{block + i:06x}", "t": t, "desc": d, "category": c, "dbFlags": 1, "cs": f"{cs}{self.rng.randint(10, 99)}"}
                         for cs, block, t, d, c in MILITARY for i in range(3)]
        self.medevac = self.us_plane("MD", "EC35", "AIRBUS HELICOPTERS EC-135", "A7", "Example Air Medical Inc", (2009, 2016))
        self.private = {"hex": f"{pia._STARTS[len(pia._STARTS) // 2]:06x}", "t": "GLF6", "desc": "GULFSTREAM G650", "category": "A3"}
        self.balloon = self.us_plane("HB", "BALL", "Balloon", "B2", "Example Balloon Co", (2022, 2024))
        self.timetable = self.make_timetable()
        for day in range(-days - 1, 2):
            self.fly_day(day, self.midnight + day * 86400)
        self.emergencies(now)
        self.right_now(now)
        self.flights.sort(key=lambda f: f.start)
        self.starts = [f.start for f in self.flights]
        self.longest = max(f.end - f.start for f in self.flights)

    def us_plane(self, group, kind, desc, category, owner, years):
        while True:
            number = self.tails[group].pop(0)
            tail = f"N{number}{'' if group == 'GA' else group}"
            address = collector._n_number_to_icao(tail)
            if address and aircraft_age.faa_record(address) == (None, None) and faa_types.faa_type(address) is None and not pia.is_pia(address):
                return {"hex": address.lower(), "r": tail, "t": kind, "desc": desc, "category": category, "ownOp": owner,
                        "year": str(self.rng.randint(*years))}

    def pick(self, planes, start, end):
        """A plane that's free then, preferring none in particular."""
        ready = [p for p in planes if self.free_at.get(p["hex"], 0) < start - 1500] or planes
        plane = self.rng.choice(ready)
        self.free_at[plane["hex"]] = max(end, self.free_at.get(plane["hex"], 0))
        return plane

    def minute(self):
        return self.rng.choices(range(24), HOURLY)[0] * 60 + self.rng.randrange(60)

    def make_timetable(self):
        """The same flights every day: (kind, minute, airline, flight number(s), airport, city)."""
        rows, numbers = [], iter(self.rng.sample(range(101, 2990), 1200))
        shares = {"KSFO": ("UAL",) * 9 + ("ASA",) * 4 + ("SKW",) * 5 + ("DAL", "DAL", "AAL", "AAL", "JBU"),
                  "KOAK": ("SWA",) * 10 + ("ASA", "FDX", "FDX"), "KSJC": ("SWA",) * 7 + ("ASA", "ASA", "DAL", "AAL", "SKW")}
        for airport, _, _, n in AIRPORTS:
            for _ in range(n):
                rows.append(("turn", self.minute(), self.rng.choice(shares[airport]), (next(numbers), next(numbers)), airport,
                             (self.rng.choice(list(CITIES)), self.rng.choice(list(CITIES)))))
        for _ in range(260):
            way = self.rng.choices(OVER, [w[4] for w in OVER])[0]
            rows.append(("over", self.minute(), self.rng.choice(way[0]), (next(numbers),), None, way[1:4]))
        return rows

    def fly_day(self, day, midnight):
        r = self.rng
        for kind, minute, airline, numbers, airport, where in self.timetable:
            if r.random() < .12:
                continue            # doesn't fly every day
            start = midnight + minute * 60 + r.gauss(0, 420)
            planes = self.fleet[airline]
            if kind == "over":
                self.add(self.pick(planes, start, start + 3600), f"{airline}{numbers[0]}", start, self.crossing(where[2] + r.gauss(0, 3), r),
                         where[:2])
                continue
            plane = self.pick(planes, start, start + 9000)
            _, land, depart, _ = next(a for a in AIRPORTS if a[0] == airport)
            first = self.add(plane, f"{airline}{numbers[0]}", start, self.arrival(airport, r.choice(land), CITIES[where[0]][1] + r.gauss(0, 7)),
                             (where[0], airport))
            self.add(plane, f"{airline}{numbers[1]}", first.end + r.uniform(2700, 5400),
                     self.departure(airport, r.choice(depart), CITIES[where[1]][1] + r.gauss(0, 7)), (airport, where[1]))
        for _ in range(38):
            start = midnight + min(max(r.gauss(13, 3), 6.5), 20) * 3600
            plane = self.pick(self.ga, start, start + 5400)
            self.add({k: v for k, v in plane.items() if k != "kt"}, plane["r"], start, self.local(r.choice(GA_FIELDS), plane["kt"]))
        for n in range(5):      # visitors, never seen before
            kind = r.choice(GA)
            plane = self.us_plane("GA", *kind[:3], r.choice(GA_OWNERS), (1968, 2019))
            start = midnight + r.uniform(1 + 2.5 * n, 3 + 2.5 * n) * 3600
            self.add(plane, plane["r"], start, self.crossing(r.uniform(0, 360), r, low=True))
        for _ in range(7):
            start = midnight + r.uniform(7, 21) * 3600
            plane = self.pick(self.military, start, start + 5400)
            self.add({k: v for k, v in plane.items() if k != "cs"}, plane["cs"], start, self.crossing(r.uniform(0, 360), r, low=plane["t"] in ("H60", "C30J")))
        for hour in (8.2, 9.8, 11.5, 13.4, 15.2, 17.1, 19.3):
            here = offset(RECEIVER, r.uniform(0, 360), 8)
            hops = [offset(here, r.uniform(0, 360), r.uniform(4, 11)) for _ in range(6)]
            self.add(self.medevac, self.medevac["r"], midnight + (hour + r.uniform(-.4, .4)) * 3600,
                     [(*p, 700 + r.uniform(0, 600), 118) for p in hops])
        if day % 2:
            self.add(self.balloon, "HBAL617", midnight + 6 * 3600, [(*offset(RECEIVER, 250, 90), 61000, 14), (*offset(RECEIVER, 40, 9), 58500, 16),
                                                                    (*offset(RECEIVER, 65, 95), 60200, 18)])
        self.add(self.private, "", midnight + r.uniform(7, 9) * 3600, self.crossing(r.uniform(100, 160), r))

    def add(self, plane, callsign, start, points, route=None, codes=()):
        squawk = "1200" if plane["category"] in ("A1", "A7", "B2") else f"{self.rng.randint(0o1001, 0o6777):04o}"
        self.flights.append(Flight(plane, callsign, start, points, squawk, route, codes))
        return self.flights[-1]

    def arrival(self, airport, runway, bearing):
        elev, names = self.fields[airport]
        end, far = names[runway]
        out = leg(far, end)[1]          # back out along the approach
        reach = self.rng.uniform(95, 190)
        final, side = offset(end, out, 10), 45 if (bearing - out) % 360 < 180 else -45
        return [(*offset(end, bearing, reach), 36000, 455), (*offset(end, bearing, 70), 27000, 420), (*offset(end, bearing, 32), 12500, 300),
                (*offset(final, out + side, 8), 6000, 230), (*final, elev + 3200, 180), (*offset(end, out, 4), elev + 1300, 145), (*end, elev + 60, 132)]

    def departure(self, airport, runway, bearing):
        elev, names = self.fields[airport]
        end, far = names[runway]
        ahead = leg(end, far)[1]
        return [(*far, elev + 180, 150), (*offset(far, ahead, 4), elev + 2300, 205), (*offset(far, ahead, 9), 5200, 250),
                (*offset(far, bearing, 34), 15000, 340), (*offset(far, bearing, 75), 27500, 430), (*offset(far, bearing, self.rng.uniform(100, 200)), 35000, 460)]

    def crossing(self, bearing, r, low=False):
        middle = offset(RECEIVER, bearing + 90, r.uniform(-55, 55))
        alt, kt = (r.choice((2500, 6500, 9500)), 170) if low else (r.choice(range(29000, 42000, 1000)), r.uniform(430, 495))
        reach = 45 if low else r.uniform(110, 215)
        return [(*offset(middle, bearing + 180, reach), alt, kt), (*middle, alt, kt), (*offset(middle, bearing, reach), alt, kt)]

    def local(self, field, kt):
        airport, runway = field
        elev, names = self.fields[airport]
        end, far = names[runway]
        ahead, r = leg(end, far)[1], self.rng
        turns = [(*offset(end, ahead + r.uniform(-120, 120), r.uniform(6, 22)), r.uniform(1800, 4500), kt) for _ in range(r.randint(2, 4))]
        return ([(*far, elev + 80, 65), (*offset(far, ahead, 1.5), elev + 900, 80)] + turns
                + [(*offset(end, ahead + 180, 4), elev + 1300, 90), (*offset(end, ahead + 180, 2), elev + 700, 75), (*end, elev + 40, 62)])

    def emergencies(self, now):
        """Past ones, each ending a different way. None is going on now."""
        for days, hour, airline, number, code, frm, to, airport in (
                (1, 9.4, "ASA", 1187, "7700", .35, 1.0, "KSFO"), (2, 16.2, "SWA", 2204, "7600", .3, .62, "KOAK"),
                (4, 11.1, "UAL", 583, "7700", .55, 1.0, None), (6, 19.7, "DAL", 942, "7600", .2, .5, "KSJC"), (3, 14.5, "SKW", 5331, "7500", .5, .5, None)):
            start = self.midnight - days * 86400 + hour * 3600
            points = self.arrival(airport, {"KSFO": "28R", "KOAK": "30", "KSJC": "30L"}[airport], 75) if airport else self.crossing(140, self.rng)
            flight = self.add(self.pick(self.fleet[airline], start, start + 5400), f"{airline}{number}", start, points,
                              ("KSEA", airport) if airport else None)
            if frm == to:           # one poll only: a pilot dialing past the code
                to = frm + POLL / (flight.end - flight.start)
            flight.codes = ((code, frm, to),)

    def right_now(self, now):
        """Enough close by at the moment of the pictures, whatever the hour is: some
        of everything, on its way somewhere for the next few minutes."""
        r = self.rng
        def join(plane, callsign, points, part, route=None, days=1):
            """In the air already, `part` of the way along, and at the same time on the `days` - 1 before."""
            whole = Flight(plane, callsign, 0, points).end
            self.free_at[plane["hex"]] = now + 7200
            for then in (now - 86400 * day for day in range(days)):
                for other in [f for f in self.flights if f.plane["hex"] == plane["hex"] and f.end > then - 1800 and f.start < then + 7200]:
                    self.flights.remove(other)
                self.add(plane, callsign, then - whole * part + (r.gauss(0, 200) if then != now else 0), points, route)
        for n, (airline, airport, runway, city, part) in enumerate((
                ("UAL", "KSFO", "28R", "KDEN", .62), ("ASA", "KSFO", "28L", "KSEA", .7), ("SKW", "KSFO", "28R", "KBOI", .5), ("JBU", "KSFO", "28L", "KJFK", .55),
                ("SWA", "KOAK", "30", "KLAS", .66), ("SWA", "KOAK", "30", "KLAX", .5), ("SWA", "KSJC", "30L", "KSAN", .6), ("DAL", "KSJC", "30L", "KSLC", .45))):
            join(self.fleet[airline][-1 - n % 4], f"{airline}{1200 + 37 * n}", self.arrival(airport, runway, CITIES[city][1]), part, (city, airport), days=DAYS)
        for n, (airline, airport, runway, city, part) in enumerate((
                ("UAL", "KSFO", "1R", "KORD", .12), ("AAL", "KSFO", "1L", "KDFW", .22), ("ASA", "KOAK", "30", "KPDX", .1), ("SWA", "KSJC", "30R", "KPHX", .16),
                ("FDX", "KOAK", "30", "KATL", .28))):
            join(self.fleet[airline][n % 4], f"{airline}{2310 + 41 * n}", self.departure(airport, runway, CITIES[city][1]), part, (airport, city))
        for n, field in enumerate(GA_FIELDS):
            plane = {k: v for k, v in self.ga[(0, 11, 17, 5)[n]].items() if k != "kt"}
            join(plane, plane["r"], self.local(field, 105), .35 + n * .08)
        for n, (bearing, part) in enumerate(((150, .45), (330, .4))):
            plane = {k: v for k, v in self.military[(0, 9)[n]].items() if k != "cs"}
            join(plane, self.military[(0, 9)[n]]["cs"], [(*offset(offset(RECEIVER, bearing + 90, 12 - 20 * n), bearing + 180, 50), 6500, 190),
                                                        (*offset(offset(RECEIVER, bearing + 90, 12 - 20 * n), bearing, 50), 5500, 190)], part)
        join(self.medevac, self.medevac["r"], [(*offset(RECEIVER, b, d), 900, 118) for b, d in ((300, 9), (350, 12), (60, 8), (120, 10))], .4)

    def aircraft_json(self, t):
        first, last = bisect.bisect_left(self.starts, t - self.longest), bisect.bisect_right(self.starts, t)
        planes = {f.plane["hex"]: f.state(t) for f in self.flights[first:last] if f.start <= t <= f.end}
        return {"now": round(t, 1), "messages": int(t * 40) % 10 ** 9, "aircraft": list(planes.values())}

    def route(self, callsign):
        """What /api/callsign/{callsign}/route would say."""
        f = next((f for f in self.flights if f.callsign == callsign and f.route), None)
        if f is None:
            return {"ok": True, "found": False, "callsign": callsign}
        ends = [{"icao": c, "name": NAMES[c]} for c in f.route]
        return {"ok": True, "found": True, "callsign": callsign, "airline": {**AIRLINES, **FOREIGN}[callsign[:3]][1], "origin_icao": ends[0]["icao"],
                "origin_name": ends[0]["name"], "dest_icao": ends[1]["icao"], "dest_name": ends[1]["name"], "airports": ends, "current_leg": None}


class _Answer:
    status_code, headers = 200, {"Content-Type": "application/json"}

    def __init__(self, data):
        self.data, self.text = data, json.dumps(data)

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


def history(sky, config, since):
    """Poll the invented sky from `since` until now, as fast as it goes, into the config's database."""
    clock, real = since, time.time
    lookup = collector.build_watchlist_lookup(config)
    collector.set_session_track_config(config["stats"]["timezone"], config["stats"].get("track_gap_minutes"))
    with mock.patch("time.time", lambda: clock), mock.patch.object(hexdb_resolver, "enqueue", return_value=False), \
            mock.patch.object(hexdb_resolver, "start_worker"), \
            mock.patch.object(collector.requests, "get", lambda *a, **k: _Answer(sky.aircraft_json(clock))):
        while clock < real():
            collector.fetch_and_store(config, lookup)
            clock += POLL
