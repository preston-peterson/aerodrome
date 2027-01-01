#!/usr/bin/env python3
"""Release gate: the software Aerodrome is built on was checked for known security problems lately.

    python3 scripts/check_components.py [ROOT]          exit 1 when the last check is too old
    venv/bin/python3 scripts/check_components.py --refresh   check now (needs the internet)

An install only gets newer Python packages when requirements.txt asks for them: an
update runs pip only when those lines change, and pip leaves a package alone when it
already meets the minimum. So the minimums are what carries a security fix to people,
and every one has to be a version with no known problem.

--refresh asks osv.dev, which collects the published advisories, about each minimum,
about the packages those pull in, and about the bundled Leaflet. Only package names and
versions are sent. When nothing is wrong it writes the date into requirements.txt;
otherwise it says which line to change. bump-version.sh runs the plain check as a
REQUIRED gate (no skip flag, no network): at most MAX_AGE days old, and the list
unchanged since.
"""
import hashlib
import json
import re
import sys
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_AGE = 30          # days
_CHECKED = re.compile(r"^# Checked for known security problems on (\d{4}-\d\d-\d\d), list ([0-9a-f]{8})\.$", re.M)
_LINE = re.compile(r"^([A-Za-z0-9._-]+)>=([0-9][0-9.]*)$")
_TIMEOUT = 30


def _name(n):
    return re.sub(r"[-_.]+", "-", n).lower()


def _ver(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def minimums(text):
    """{package: lowest version allowed}, as requirements.txt has them."""
    out = {}
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            m = _LINE.match(ln)
            if not m:
                raise ValueError(f"requirements.txt: can't read {ln!r}; every line must be name>=version")
            out[_name(m.group(1))] = m.group(2)
    return out


def leaflet_version(root):
    m = re.search(r"Leaflet (\d+\.\d+\.\d+)", (Path(root) / "static/leaflet/leaflet.js").read_text(encoding="utf-8")[:400])
    return m.group(1) if m else None


def digest(mins, leaflet):
    listed = [f"{n}>={v}" for n, v in sorted(mins.items())] + [f"leaflet {leaflet}"]
    return hashlib.sha256("\n".join(listed).encode()).hexdigest()[:8]


def problems(root, today):
    """[what stops a release], and prints the age of the last check. [] when it's recent."""
    try:
        text = (Path(root) / "requirements.txt").read_text(encoding="utf-8")
        now = digest(minimums(text), leaflet_version(root))
        m = _CHECKED.search(text)
        when = date.fromisoformat(m.group(1)) if m else None
    except (OSError, ValueError) as e:
        return [str(e)]
    if when is None:
        return ["requirements.txt doesn't say when its packages were last checked"]
    if m.group(2) != now:
        return [f"the packages or Leaflet changed since they were checked on {when}"]
    age = (today - when).days
    if age > MAX_AGE:
        return [f"last checked for known security problems on {when}, {age} days ago (the limit is {MAX_AGE})"]
    print(f"  ✓ checked for known security problems on {when}, {max(age, 0)} days ago")
    return []


# ---------- --refresh ----------

def _fetch(url, body=None):
    req = urllib.request.Request(url, None if body is None else json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        return json.load(r)


def advisories(name, version=None, ecosystem="PyPI"):
    """The published problems of one package: of `version`, or of any version it ever had."""
    ask = {"package": {"name": name, "ecosystem": ecosystem}}
    if version:
        ask["version"] = version
    found = [v for v in _fetch("https://api.osv.dev/v1/query", ask).get("vulns", []) if not v.get("withdrawn")]
    # The same problem is listed under several ids (GHSA-…, PYSEC-…); keep the first.
    seen, out = set(), []
    for v in found:
        ids = {v["id"], *v.get("aliases", [])}
        if not ids & seen:
            out.append(v)
        seen |= ids
    return out


def fixed_in(vuln, name):
    """The highest version that fixes it, or None while there is no fix."""
    fixes = [e["fixed"] for a in vuln.get("affected", []) if _name(a.get("package", {}).get("name", "")) == name
             for r in a.get("ranges", []) if r.get("type") != "GIT" for e in r.get("events", []) if "fixed" in e]
    return max(fixes, key=_ver, default=None)


def pulled_in(names):
    """What those packages need in turn, by the metadata of the ones installed here."""
    from importlib import metadata
    todo, seen = list(names), set(names)
    while todo:
        name = todo.pop()
        try:
            needs = metadata.requires(name) or []
        except metadata.PackageNotFoundError:
            if name in names:
                sys.exit(f"{name} isn't installed for this Python. Run it with venv/bin/python3.")
            continue
        for need in needs:
            dist = _name(re.match(r"[A-Za-z0-9._-]+", need).group(0))
            if "extra ==" not in need and dist not in seen:
                seen.add(dist)
                todo.append(dist)
    return sorted(seen - set(names))


def lowest_python(root):
    """The oldest Python Aerodrome supports, from python_support.py."""
    m = re.search(r"^MINIMUM = \((\d+), (\d+)\)", (Path(root) / "python_support.py").read_text(encoding="utf-8"), re.M)
    return int(m.group(1)), int(m.group(2))


def refresh(root=ROOT, today=None):
    path = Path(root) / "requirements.txt"
    text = path.read_text(encoding="utf-8")
    mins, leaflet, wrong = minimums(text), leaflet_version(root), []
    oldest = lowest_python(root)

    def fix_line(name, vulns, have):
        fixes = [fixed_in(v, name) for v in vulns]
        want = max((f for f in fixes if f), key=_ver, default=None)
        for v, f in zip(vulns, fixes):
            print(f"      {v['id']}: {v.get('summary') or 'no summary'} (fixed in {f or 'nothing yet'})")
        wrong.append(f"{name}: needs the line {name}>={want}" if want else f"{name} {have}: no fixed version yet")

    for name, low in mins.items():
        info = _fetch(f"https://pypi.org/pypi/{name}/json")["info"]
        needs = _fetch(f"https://pypi.org/pypi/{name}/{low}/json")["info"].get("requires_python") or ""
        found = advisories(name, low)
        print(f"  {'✗' if found else '✓'} {name}: minimum {low}, newest {info['version']}")
        if found:
            fix_line(name, found, low)
        m = re.search(r">=\s*(\d+)\.(\d+)", needs)
        if m and (int(m.group(1)), int(m.group(2))) > oldest:
            wrong.append(f"{name} {low} needs Python {m.group(1)}.{m.group(2)}, and Aerodrome still supports "
                         f"{oldest[0]}.{oldest[1]}: an install on that Python couldn't update")
    for name in pulled_in(mins):
        found = advisories(name)      # no line of its own, so an install may have any old version
        if found:
            print(f"  ✗ {name}: pulled in by another package, without a minimum")
            fix_line(name, found, "")
    found = advisories("leaflet", leaflet, "npm")
    newest = _fetch("https://registry.npmjs.org/leaflet/latest")["version"]
    print(f"  {'✗' if found else '✓'} leaflet (bundled): {leaflet}, newest {newest}")
    if found:
        fix_line("leaflet", found, leaflet)
    if wrong:
        print("\nTo fix before the next release:")
        for w in wrong:
            print(f"  ✗ {w}")
        print("Then run the tests on those versions, and --refresh again.")
        return 1
    line = f"# Checked for known security problems on {today or date.today()}, list {digest(mins, leaflet)}."
    path.write_text(_CHECKED.sub(line, text) if _CHECKED.search(text) else text.rstrip("\n") + "\n" + line + "\n",
                    encoding="utf-8")
    print(f"\nNothing known. Dated in requirements.txt: {today or date.today()}")
    return 0


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args == ["--refresh"]:
        return refresh()
    if len(args) > 1 or (args and args[0].startswith("-")):
        print(__doc__)
        return 0 if args[0] in ("-h", "--help") else 2
    found = problems(args[0] if args else ROOT, date.today())
    for p in found:
        print(f"  ✗ {p}")
    if found:
        print("  Check them now:  venv/bin/python3 scripts/check_components.py --refresh")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
