# Search Syntax

The Search tab supports a free-form text query that the parser interprets
into one or more filters plus optional free-text matching. Multiple
filters AND together (an aircraft must match all of them), with one
exception: several Category words OR together, and so do several
emergency codes.

## Field types

### Aircraft type
Four-character ICAO type designator. Common examples:

- `B738` — Boeing 737-800
- `A320` — Airbus A320
- `C172` — Cessna 172
- `B38M` — Boeing 737 MAX 8
- `CRJ9` — Bombardier CRJ-900

The parser recognizes any code in the project's aircraft type table
(roughly 1,500 designators).

### Country
Country of registration, derived from the aircraft's ICAO 24-bit address.

- `Canada`
- `United States`
- `Germany`
- `United Kingdom`

Multi-word countries work — the parser greedy-matches longest country
names first, so `B738 United States` parses as type=B738 + country=United States,
not type=B738 + free-text "United" + free-text "States".

### Operator
The airline derived from a callsign's 3-letter prefix. Search matches
both the ICAO code and the full airline name:

- `UAL` or `United Airlines` — same airline. The full name becomes an
  Operator chip. Close spellings work too: `Delta Airlines` finds Delta Air Lines.
- `Delta` or `DAL`
- `Southwest` or `SWA`
- `JetBlue` or `JBU`

### Callsign
Full or partial flight callsign:

- `UAL2024` — exact match
- `ACA192` — Air Canada flight 192

### Tail number (registration)
Aircraft registration code:

- `N12345` — US tail
- `G-XYZA` — UK tail
- `D-ABCD` — German tail
- `JA-001A` — Japanese tail

Only US-style N-numbers (`N12345`) and tails with a dash after one or two
letters get a Tail chip. A tail written without a dash, like `JA001A`, is
searched as free text instead.

### ICAO hex
Six-character hex aircraft address:

- `A12345`
- `C05044`

### Military
Match aircraft classified as military by the install's configuration:

- `mil`
- `military`

Both keywords mean the same thing. The match uses the same logic as the
MIL pill rendered on row data — an aircraft matches if its ICAO is in
the configured `military.special_aircraft` list, its ICAO starts with a
configured `military.icao_prefixes` entry, or its callsign starts with
a configured `military.callsign_prefixes` entry. Combine with other
tokens to narrow further:

- `mil C130` — military C-130 Hercules aircraft
- `mil United States` — US military aircraft

If your install hasn't configured any military prefixes or special
aircraft, this filter returns no results — the system can't classify
aircraft as military without rules to apply.

### Privacy addresses (PIA)
Match aircraft broadcasting one of the FAA's Privacy ICAO Addresses — stand-in
addresses the FAA issues through its privacy program, so the aircraft's
registration and owner aren't published:

- `pia`

These are the aircraft marked PIA in the lists and on the map. Combine with
other tokens to narrow further:

- `pia today` — privacy-address aircraft seen today
- `pia B738` — Boeing 737-800s broadcasting a privacy address

Search uses the list of privacy addresses that ships with Aerodrome, checked
when you search. A plane the map marks PIA only because your receiver's feed
flagged it (an address newer than that list) is marked while it's in range,
but `pia` won't find it afterwards.

### Emergency squawks
Match aircraft that squawked an emergency code, from the same records the
Emergencies tab lists:

- `7700` — general emergency
- `7600` — radio failure
- `7500` — hijack
- `emergency` (or `emergencies`) — any of the three

`squawk` beside a code or beside `emergency` is just a word: `squawk 7700`
means the same as `7700`. Several codes together match **any** of them, like
the category words: `7600 7700` finds radio failures and general
emergencies. Combine with other tokens as usual:

- `7700 today` — planes that squawked a general emergency today
- `emergency C172` — Cessna 172s that have squawked any emergency code

When the query has a date (or `today`), the window applies to the
**emergency itself**, not to the sighting: `7700 today` won't list a plane
that was seen today but squawked 7700 back in June. An emergency counts if any
part of it overlaps the window. The Emergencies tab shows when each squawk
happened and how it ended.

### Category
Match aircraft by broad category:

- `commercial`
- `general_aviation` or `ga`
- `helicopter` or `heli`
- `unknown`

Unlike other tokens, several category words together match **any** of
them: `commercial heli` returns commercial aircraft and helicopters. They
combine with other tokens as usual:

- `ga Canada` — Canadian general-aviation aircraft
- `heli today` — helicopters seen today

### Watchlist
Match aircraft on your configured watchlist:

- `watchlist`
- `wl`

Both keywords mean the same thing. The match uses the same logic as the
orange watchlist label on the Watchlist tab — an aircraft matches if
its ICAO, callsign prefix, or model substring is in your `watchlist`
config. Combine with other tokens to narrow further:

- `wl B738` — Boeing 737-800s on your watchlist
- `mil watchlist` — military aircraft on your watchlist

Tail-number-only watchlist entries (entries that specify only `tail:` and
not `icao:`) match once their tail is resolved. US tail numbers resolve
straight away; others need a hexdb.io lookup, and the entry's chip on the
Watchlist tab says if that failed.

### First seen today
Match aircraft whose first-ever sighting on this receiver was today:

- `first_seen_today`

The window is today's local-day boundary based on `stats.timezone` in
your config (same window as the Stats tab's "First time seen today"
card). An aircraft matches if `first_seen_at` falls within today's
window; aircraft seen previously and again today do not match. Combine:

- `first_seen_today military` — military aircraft seen for the first time today
- `first_seen_today B738` — 737-800s seen for the first time today
- `today first_seen_today` — aircraft seen today AND first seen today
  (equivalent to `first_seen_today` since "first seen today" implies
  "seen today"; the extra `today` token costs nothing but is redundant)

Backs the **View all in Search →** button on the Stats tab's "First
time seen today" card — that card shows the first ~10 ICAOs and a
"+N more" counter; clicking the button opens Search with this filter
active and the full list paginated as normal Search results.

### Peak today
Match aircraft seen during today's peak simultaneous moment:

- `peak_today`

The peak moment is the 60-second window with the highest
`COUNT(DISTINCT icao)` of any minute today (same definition as the
Stats tab's "Peak simultaneous" card). The filter resolves the peak
bucket at query time and includes every aircraft whose sightings fall
in that minute. On tied days (multiple minutes share the maximum
count), the earliest minute wins — the same tiebreaker the Stats
drill panel uses, so both surfaces always agree on which moment to
highlight. Combine:

- `peak_today military` — military aircraft at the peak moment
- `peak_today watchlist` — watchlist aircraft at the peak moment
- `peak_today B738` — 737-800s at the peak moment

The chip on the result page reads "Peak today (15 aircraft at 14:32)"
when resolution succeeds, so you can see what moment was selected.

Backs the **View in Search →** button on the Stats tab's "Peak
simultaneous" card. Before v2.82.0 that button fell back to today's
full list because Search had no peak-moment filter; the chip strip
showed `today` only and users couldn't tell whether they were looking
at the peak set or the day's set. With this token the redirect lands
on exactly the aircraft the drill panel shows.

### Date
The parser accepts multiple date formats. **ISO format is always
accepted regardless of the configured locale.** Slash-separated formats
depend on the `display.date_format` setting in your `config.yaml` (also
configurable from the Configuration → Display tab).

| Setting | Accepted slash format | ISO formats (always) |
|---------|----------------------|---------------------|
| `MDY` (default) | `4/29/26`, `4/29/2026` | `2026-04-29`, `2026-04`, `2026` |
| `DMY` | `29/4/26`, `29/4/2026` | `2026-04-29`, `2026-04`, `2026` |
| `ISO` | (none — strict) | `2026-04-29`, `2026-04`, `2026` |

Two-digit years follow POSIX strptime convention: `00`-`69` resolve to
2000-2069, `70`-`99` resolve to 1970-1999.

A date matches aircraft seen during that window (day, month, or year), in
the timezone set by `stats.timezone`, or the system's timezone if that's empty.
Hourly history is kept past the raw-sighting retention period, so old dates
still work. Combining a date with another filter narrows results further:

- `B738 2026-04-29` — Boeing 737-800s seen on April 29
- `Canada 2026-04` — Canadian aircraft seen during April 2026
- `Delta 2026` — Delta aircraft seen at any point in 2026

A date that isn't on the calendar, like `2026-02-30`, is treated as free text.

The bare `today` token resolves to today's local-day window. Same window
the Stats tab's "today" sections use. `last:7d` is today and the 6 calendar
days before it (any number of days works).

While a date is active, each result's count reads like `12 in range`, the
Sightings sort goes by that count, and the CSV export adds a
`sightings_in_range` column. Hover over the count for the lifetime total.

### Hour of day
Filter to a specific hour bucket of today, or of a single date you add:

- `hour:14` — aircraft seen during 14:00–14:59 today
- `2026-04-29 hour:14` — aircraft seen during 14:00–14:59 on that date
- `hour:8-10` — aircraft seen during 08:00–10:59 today (inclusive on
  both ends — the window covers all of hours 8, 9, AND 10)
- `hour:0-23` — full day, equivalent to `today`

The hour value follows the configured `stats.timezone` so the bucket
matches the Stats tab's hourly histogram exactly. `hour:14` without
`today` still applies to today (single-hour windows narrower than a
day; "today" is implicit). With a window of several days (`2026-04 hour:14`)
there's no single day to apply it to, so it shows as a dashed free-text chip.
Wraparound (`hour:23-1`) is rejected — run two queries instead.

Range syntax is **inclusive on both ends** because hour ranges read
as calendar intervals ("hours 14 through 16" naturally includes hour
16). This differs from `distance:LO-HI` below, which is
**inclusive-exclusive** (matches bucket UX where `50-100` is a
50-mile-wide bucket, not 51 miles wide).

### Distance
Filter by distance from the receiver, in your configured unit
(`receiver.distance_unit` — mi/km/nmi):

- `distance:50-100` — between 50 and 100 (inclusive lo, exclusive hi)
- `distance:<100` — under 100 (exclusive)
- `distance:>200` — over 200 (exclusive)
- `distance:0-25` — within 25 of the receiver

Distance comparison is exclusive on both `<` and `>` operators
(`distance:<100` matches exactly under 100, not equal to or under 100).
Bounds must be non-negative numbers.

Aircraft with no last-known position (rare but possible) are excluded
from distance-filtered results.

### Airports
Type the code of an airport near your receiver — `KDFW` or `DFW` — and
Search shows a link to that airport's page above the aircraft list. The
word is still searched like any other, so the aircraft results are the same
as without the link.

## Combining tokens

All tokens space-separated; conditions AND together:

```
B738 Canada 2026-04
```

Returns: Boeing 737-800s registered in Canada seen during April 2026.

Tokens that don't match any field type fall through to free-text
search, which uses SQLite FTS5 against the searchable columns
(operator, callsign, tail, type description, etc.). Words match by how they
start, so `Sky` finds SkyWest. Country has its own token (`Canada`,
`United States`) rather than being part of free text, so `United Airlines`
doesn't also match every US aircraft.

## Filter chips

After running a query, chips appear below the search box showing what
the parser understood:

- **Solid border, cyan value** — recognized as a specific filter type
  (Type, Country, Operator, etc.)
- **Dashed border, italic value** — fell through to free-text. Useful
  for spotting typos: typing `Canda` shows a dashed chip rather than
  silently returning nothing.

Click the `×` on any chip to remove that filter and re-run.

## Date format setting

The `display.date_format` config option controls which slash-date
locale the search parser accepts. Located in:

- **UI:** Configuration page → Display tab → Date format
- **File:** `config.yaml` under the `display` section

Change is live — no restart required. The `?` button next to the search
input shows examples matching the current setting.

## Examples

| Query | Returns |
|-------|---------|
| `B738` | All Boeing 737-800s ever seen |
| `Canada` | All Canadian-registered aircraft |
| `Delta` | All Delta Airlines aircraft (matches operator `DAL`) |
| `UAL2024` | Specific United Airlines flight |
| `N12345` | Aircraft with that exact tail number |
| `A12345` | Aircraft with that ICAO hex address |
| `B738 Canada` | Canadian Boeing 737-800s |
| `Delta 2026-04` | Delta aircraft seen in April 2026 |
| `2026-04-29` | All aircraft seen on April 29, 2026 |
| `4/29/26` (MDY locale) | Same as above |
| `29/4/26` (DMY locale) | Same as above |

## Output options

- **Cards** — clickable, expand to drill into per-aircraft detail
- **Sightings table** (inside drill panel) — click `N sightings ↗` to
  see individual sighting rows; defaults to last 30 days, expandable
  to lifetime
- **Track ↗** — opens the aircraft in your configured external tracker
  (set via `receiver.track_link_provider`)
- **Export ▾** — CSV export of current page or all matches up to 5,000
  rows. The columns are fixed: ICAO, registration, callsign, type, type
  description, operator, country, sighting count, last position, and first
  and last seen (UTC), plus `sightings_in_range` when a date is active.
- **Date presets** — after your first search, a **Today / Last 7 days /
  Last 30 days / Custom range** bar appears. A preset replaces any date typed
  in the query.
- **Sorting** — click a column header to sort (click again to change direction). On a
  phone, use the **Sort** menu instead. The default is **Relevance**.
- **Hash URL** — every search updates `#search?q=...` so links are
  shareable

## Limits

- **5,000 rows** — hard cap on "Export all matches" CSV
- **2,000 sightings** — hard cap on lifetime sightings drill in the
  Search results panel. For unbounded sighting history per aircraft,
  click the ICAO to open the aircraft detail page (`/aircraft/{ICAO}`),
  which paginates the full sighting history via "Load more".
- **16 tokens** — query parser truncates beyond this (defense against
  pasted paragraphs)
- **500** — maximum per-page result limit (default 100; the Rows: menu
  offers 100, 200 and 500)
