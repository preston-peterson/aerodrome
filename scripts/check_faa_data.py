#!/usr/bin/env python3
"""Release gate: the three lists built from the FAA aircraft registry are recent.

    python3 scripts/check_faa_data.py [ROOT]     exit 1 when one is too old
    python3 scripts/check_faa_data.py --refresh  download the registry once (about
                                                 75 MB) and rebuild all three

faa_types.csv (what type a US plane is), faa_years.csv (when it was built) and
pia.py (the privacy addresses) only change when a release brings new ones, and
about 500 US planes a month get a new airworthiness certificate. So a release
doesn't go out with a copy more than MAX_AGE days old. bump-version.sh runs the
check as a REQUIRED gate (no skip flag, no network).
"""
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_AGE = 30          # days
LISTS = ("faa_types.csv", "faa_years.csv", "pia.py")
_BUILT = re.compile(r"^# Built from the registry(?: file)? of (\d{4}-\d\d-\d\d)", re.M)


def problems(root, today):
    """[what's wrong with each list], and prints each one's age. [] when all are recent."""
    out = []
    for name in LISTS:
        try:
            m = _BUILT.search((Path(root) / name).read_text(encoding="utf-8"))
            built = date.fromisoformat(m.group(1)) if m else None
        except (OSError, ValueError):
            built = None
        if built is None:
            out.append(f"{name}: missing, or doesn't say which registry it was built from")
            continue
        age = (today - built).days
        if age > MAX_AGE:
            out.append(f"{name}: built from the registry of {built}, {age} days ago (the limit is {MAX_AGE})")
        else:
            print(f"  ✓ {name}: registry of {built}, {max(age, 0)} days old")
    return out


def refresh():
    sys.path.insert(0, str(ROOT / "scripts"))
    import gen_faa_types
    import gen_faa_years
    import gen_pia
    if not gen_faa_types.DOC_PATH.exists():      # before the download, not after it
        sys.exit(gen_faa_types.NO_DOC)
    with tempfile.TemporaryDirectory(dir="/var/tmp") as tmp:
        print("Downloading the FAA registry (about 75 MB)...")
        zip_path = gen_faa_years.download(Path(tmp) / "ReleasableAircraft.zip")
        return max(gen.main(["--zip", zip_path]) for gen in (gen_pia, gen_faa_years, gen_faa_types))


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
        print("  Rebuild all three:  python3 scripts/check_faa_data.py --refresh\n"
              "  Then run the tests again. (A version already applied somewhere stays as it is.)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
