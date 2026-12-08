"""A photoperiod factor entry for tests: it is not in the packaged catalog."""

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
