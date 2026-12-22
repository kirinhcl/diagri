"""The round report checks catalog factors that name the device channel applying them: levels
as well as hours a day (final review of device-applied factors)."""

from pathlib import Path
from threading import Event
from types import SimpleNamespace

from photoperiod_support import HEL, light_points, photoperiod_catalog, timed

from growbridge.agents import handlers_report
from growbridge.archive.models import Treatment
from growbridge.planning.treatment import delivered, delivered_hours, unread, unread_hours
from growbridge.vocab import load_catalog, packaged_text

FACTORS_TOML = """
[[variable]]
id = "fan_speed"
kind = "factor"
label_en = "Fan speed"
label_zh = "风扇速度"
quantity = "level"
unit = "%"
min = 0
max = 100
applies = { channel = "fan", measure = "level" }

[[variable]]
id = "pump_flow"
kind = "factor"
label_en = "Pump flow"
label_zh = "水泵流量"
quantity = "level"
unit = "%"
min = 0
max = 100
applies = { channel = "pump", measure = "level" }

[[variable]]
id = "pump_hours"
kind = "factor"
label_en = "Pump hours"
label_zh = "水泵时长"
quantity = "duration"
unit = "h/d"
min = 0
max = 24
applies = { channel = "pump", measure = "daily_hours" }
"""
CATALOG = load_catalog(packaged_text() + FACTORS_TOML)
FAN_50 = Treatment(id="t", name="fan 50", factors={"fan_speed": 50})
PUMP_50 = Treatment(id="p", name="pump 50", factors={"pump_flow": 50})
PUMP_H = Treatment(id="h", name="pump 6 h", factors={"pump_hours": 6})


def _rows(level, n=10):
    return [{"fan": {"level": level}}] * n


def test_a_catalog_level_factor_recorded_at_another_level_is_not_delivered():
    problems = delivered(_rows(90), FAN_50, catalog=CATALOG)

    assert [(p["channel"], p["kind"], p["level"]) for p in problems] == [("fan", "never_at", 50)]


def test_a_catalog_level_factor_recorded_at_its_level_is_delivered():
    assert delivered(_rows(50), FAN_50, catalog=CATALOG) == []
    assert unread(_rows(50), FAN_50, catalog=CATALOG) == []


def test_without_a_catalog_a_non_channel_factor_asks_nothing():
    assert delivered(_rows(90), FAN_50) == []
    assert unread(_rows(90), FAN_50) == []


def test_a_level_on_a_channel_the_device_cannot_read_is_unread():
    assert unread(_rows(50), PUMP_50, catalog=CATALOG) == ["pump"]
    assert delivered(_rows(50), PUMP_50, catalog=CATALOG) == []


def test_hours_on_a_channel_the_device_cannot_read_are_unread():
    points = timed(light_points("2026-05-01T00:00", "2026-05-03T00:00"))

    assert unread_hours(points, PUMP_H, CATALOG, None, HEL) == ["pump"]
    assert delivered_hours(points, PUMP_H, CATALOG, None, HEL) == []


def _deps(catalog, zone, monkeypatch, samples, treatment):
    monkeypatch.setattr(handlers_report, "_samples", lambda *args: samples)
    monkeypatch.setattr(handlers_report, "allocated", lambda protocol, number: treatment)
    store = SimpleNamespace(experiment_timezone=lambda experiment_id: zone)
    return SimpleNamespace(
        archive=SimpleNamespace(root=Path("archive")),
        control=SimpleNamespace(capabilities=lambda: SimpleNamespace(light_power_outlet=None)),
        workflow=SimpleNamespace(catalog=catalog, store=store),
    )


FROZEN = SimpleNamespace(snaps=[SimpleNamespace(experiment_id="e1")], round_of={"e1": 1})


def _check(deps):
    context = handlers_report._check_context(deps, FROZEN)
    return handlers_report._treatment_check(context, None, FROZEN, Event())


def test_the_report_fails_a_round_whose_catalog_level_factor_was_not_applied(monkeypatch):
    samples = [(float(i * 600), row) for i, row in enumerate(_rows(90, 20))]
    deps = _deps(CATALOG, HEL, monkeypatch, samples, FAN_50)

    check = _check(deps)

    assert check.failed == frozenset({"e1"})
    assert check.details[0]["problems"][0]["channel"] == "fan"


def test_the_report_passes_a_round_whose_catalog_level_factor_was_applied(monkeypatch):
    samples = [(float(i * 600), row) for i, row in enumerate(_rows(50, 20))]
    deps = _deps(CATALOG, HEL, monkeypatch, samples, FAN_50)

    check = _check(deps)

    assert check.failed == frozenset()
    assert check.unverified == ()


def _short_treatment():
    return Treatment(id="s", name="photoperiod 9 h", factors={"light": 80, "photoperiod": 9})


def test_the_report_flags_days_off_the_photoperiod_with_the_stage_timezone(monkeypatch):
    # light on 06:00-18:00 (12 h) against a wanted 9 h
    samples = timed(light_points("2026-05-01T00:00", "2026-05-04T00:00", on=("06:00", "18:00")))
    deps = _deps(photoperiod_catalog(), HEL, monkeypatch, samples, _short_treatment())

    check = _check(deps)

    assert check.failed == frozenset({"e1"})
    problem = next(p for p in check.details[0]["problems"] if p["kind"] == "daily_hours")
    assert problem["hours"] == 9 and problem["days"]


def test_the_report_lists_the_channel_as_unverified_without_a_stage_timezone(monkeypatch):
    samples = timed(light_points("2026-05-01T00:00", "2026-05-04T00:00"))
    deps = _deps(photoperiod_catalog(), None, monkeypatch, samples, _short_treatment())

    check = _check(deps)

    assert check.failed == frozenset()
    assert check.unverified[0]["channels"] == ["light"]
