"""A photoperiod factor entry for tests: it is not in the packaged catalog."""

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
