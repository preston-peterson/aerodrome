"""The Python Aerodrome runs on: the oldest it supports, and how long each version
keeps getting security fixes."""
import sys
from datetime import date

# The oldest Python this release runs on. updater.check_python() reads this line
# out of the release being installed, before any of it runs, so keep it in this form.
MINIMUM = (3, 10)
# What the next release will need, when that's already decided; else None.
NEXT_MINIMUM = (3, 11)

# The last day of security fixes (PEP 619, 664, 693, 719, 745).
SUPPORT_ENDS = {
    (3, 10): date(2026, 10, 31),
    (3, 11): date(2027, 10, 31),
    (3, 12): date(2028, 10, 31),
    (3, 13): date(2029, 10, 31),
    (3, 14): date(2030, 10, 31),
}


def status(today=None, running=None):
    """What the Status and Updates pages say about this computer's Python."""
    today = today or date.today()
    running = tuple(running or sys.version_info[:2])
    ends = SUPPORT_ENDS.get(running)
    return {
        "version": "%d.%d" % running,
        "next_minimum": "%d.%d" % NEXT_MINIMUM if NEXT_MINIMUM else None,
        "too_old_for_next": bool(NEXT_MINIMUM and running < NEXT_MINIMUM),
        "support_ends": ends.isoformat() if ends else None,
        "support_ended": bool(ends and today > ends),
    }
