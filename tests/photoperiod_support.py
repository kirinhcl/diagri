"""A photoperiod factor entry for tests: it is not in the packaged catalog."""

from datetime import datetime
from zoneinfo import ZoneInfo

from growbridge.archive.models import Allocation, ResearchProtocol, Treatment
from growbridge.sim.fixtures import make_protocol
from growbridge.vocab import Catalog, load_catalog, packaged_text

PHOTOPERIOD = {
    "id": "photoperiod",
    "kind": "factor",
    "label_en": "Photoperiod",
    "label_zh": "光周期",
    "quantity": "duration",
    "unit": "h/d",
    "min": 0,
    "max": 24,
    "applies": {"channel": "light", "measure": "daily_hours"},
}

PHOTOPERIOD_TOML = """
[[variable]]
id = "photoperiod"
kind = "factor"
label_en = "Photoperiod"
label_zh = "光周期"
quantity = "duration"
unit = "h/d"
min = 0
max = 24
applies = { channel = "light", measure = "daily_hours" }
"""


def photoperiod_catalog() -> Catalog:
    return load_catalog(packaged_text() + PHOTOPERIOD_TOML)


SHORT = Treatment(id="short", name="photoperiod 9 h", factors={"light": 80, "photoperiod": 9})
LONG = Treatment(id="long", name="photoperiod 18 h", factors={"light": 80, "photoperiod": 18})


def photoperiod_protocol() -> ResearchProtocol:
    """Rounds 1 and 4 are short, rounds 2 and 3 long (``make_protocol``'s block structure)."""
    order = ("short", "long", "long", "short")
    allocations = tuple(
        Allocation(round=n, block=1 if n <= 2 else 2, unit="tent-1", treatment_id=t)
        for n, t in enumerate(order, start=1)
    )
    return make_protocol(
        treatments=(SHORT, LONG), allocations=allocations, control_treatment_id="short"
    )


HEL = "Europe/Helsinki"
STEP = 600  # a sample every ten minutes


def epoch(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(HEL)).timestamp()


def light_points(start, end, on=("06:00", "15:00"), skip=None, extra=None):
    """(time, level) every ten minutes from ``start`` to ``end`` (Helsinki); the light is 80
    between ``on`` hours of each day (``extra`` maps a date to other on-hours)."""
    points = []
    t = epoch(start)
    while t < epoch(end):
        local = datetime.fromtimestamp(t, ZoneInfo(HEL))
        lo, hi = (extra or {}).get(local.date(), on)
        clock = local.strftime("%H:%M")
        if not (skip and skip[0] <= t < skip[1]):
            points.append((t, 80 if lo <= clock < hi else 0))
        t += STEP
    return points


def timed(points):
    return [(t, {"light": {"level": level}, "outlet": {}}) for t, level in points]
