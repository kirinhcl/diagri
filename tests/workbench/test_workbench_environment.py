"""The live environment view: newest reading, channel levels, trends and the running stage."""

import pytest

from growbridge.archive.models import Channel, SampleRecord
from growbridge.workflow.states import StageState


def reading(bench, name, at, light=60, pump_on=1, experiment="experiment-stage-1", **extra):
    data = {
        "light": {"level": light, "on": int(light > 0)},
        "blower": {"level": 25, "on": 1},
        "fan": {"level": 1, "on": 1},
        "outlet": {"O4": {"on": pump_on}},
        "sensor": {"temp": 22.5, "humi": 55.0, "co2": 500},
        **extra,
    }
    bench.archive.append_sample(
        SampleRecord(
            id=name,
            experiment_id=experiment,
            stage_id=None,
            device_id="d1",
            captured_at=at,
            received_at=at,
            clock_synced=True,
            data=data,
        )
    )


def running(bench, started_at, state=StageState.RUNNING):
    bench.pending()
    store = bench.workflow.store
    store.update_stage(store.find_stage("stage-1"), state=state, started_at=started_at)


def test_the_view_needs_a_logged_in_operator(bench):
    assert bench.lan.get("/wb/environment").status_code == 401
    assert bench.lan.get("/wb/environment", headers=bench.model()).status_code == 403


def test_without_samples_there_is_no_reading_and_no_trend(operator):
    body = operator.get("/wb/environment").json()

    assert body["latest"] is None and body["stage"] is None
    assert body["readings"]["samples"] == []
    assert body["min_running_levels"] == {}


def test_the_view_lists_the_controller_minimums(bench, operator):
    bench.control.min_running_levels = {Channel.EXHAUST: 25}

    body = operator.get("/wb/environment").json()

    assert body["min_running_levels"] == {"exhaust": 25}


def test_the_newest_sample_gives_readings_levels_and_its_age(bench, operator, monkeypatch):
    caps = bench.control.capabilities().model_copy(update={"outlets": {Channel.PUMP: 4}})
    monkeypatch.setattr(bench.control, "capabilities", lambda: caps)
    reading(bench, "old", 1000.0, light=0, experiment=None)
    reading(bench, "new", 1060.0, light=70, pump_on=0)
    bench.clock.wall = 1075.0

    latest = operator.get("/wb/environment").json()["latest"]

    assert latest["timestamp"] == 1060.0 and latest["age_seconds"] == pytest.approx(15.0)
    assert latest["sensors"] == {"temp": 22.5, "humi": 55.0, "co2": 500}
    channels = latest["channels"]
    assert channels["light"] == {"level": 70.0, "on": True}
    assert channels["exhaust"]["level"] == 25.0 and channels["fan"]["level"] == 1.0
    assert channels["pump"] == {"level": 0.0, "on": False}


def test_a_switched_light_without_power_reads_off(bench, operator, monkeypatch):
    update = {"outlets": {Channel.PUMP: 4}, "light_power_outlet": 1}
    caps = bench.control.capabilities().model_copy(update=update)
    monkeypatch.setattr(bench.control, "capabilities", lambda: caps)
    reading(bench, "dark", 1000.0, light=70, outlet={"O1": {"on": 0}, "O4": {"on": 1}})
    bench.clock.wall = 1010.0

    dark = operator.get("/wb/environment").json()["latest"]["channels"]["light"]
    reading(bench, "lit", 1020.0, light=70, outlet={"O1": {"on": 1}, "O4": {"on": 1}})
    bench.clock.wall = 1030.0
    lit = operator.get("/wb/environment").json()["latest"]["channels"]["light"]

    assert dark == {"level": 0.0, "on": False}
    assert lit == {"level": 70.0, "on": True}


def test_the_levels_chart_draws_an_unpowered_light_as_off(bench, operator, monkeypatch):
    update = {"outlets": {Channel.PUMP: 4}, "light_power_outlet": 1}
    caps = bench.control.capabilities().model_copy(update=update)
    monkeypatch.setattr(bench.control, "capabilities", lambda: caps)
    reading(bench, "dark", 3500.0, light=70, outlet={"O1": {"on": 0}, "O4": {"on": 1}})
    bench.clock.wall = 4000.0

    samples = operator.get("/wb/environment?window=3600").json()["readings"]["samples"]

    assert [s["data"]["light"] for s in samples] == [{"level": 0, "on": 0}]
    assert samples[0]["data"]["blower"] == {"level": 25, "on": 1}


def test_trends_cover_samples_in_and_outside_stages_within_the_window(bench, operator):
    reading(bench, "too-old", 100.0, experiment=None)
    reading(bench, "between-stages", 3000.0, experiment=None)
    reading(bench, "in-a-stage", 3500.0)
    bench.clock.wall = 4000.0

    body = operator.get("/wb/environment?window=3600").json()["readings"]

    assert [s["timestamp"] for s in body["samples"]] == [3000.0, 3500.0]
    assert body["window"]["start"] == pytest.approx(400.0)


@pytest.mark.parametrize("query", ["window=10", "window=999999999", "points=1", "points=5000"])
def test_out_of_range_windows_are_rejected(operator, query):
    assert operator.get(f"/wb/environment?{query}").status_code == 422


def test_a_running_stage_says_what_each_channel_should_be_at_now(bench, operator):
    running(bench, started_at=0.0)
    bench.clock.wall = 12 * 3600.0  # noon UTC: the bench sheet's light-on (06:00, 60) applies

    stage = operator.get("/wb/environment").json()["stage"]

    assert stage["stage_id"] == "stage-1" and stage["state"] == "running"
    assert stage["channels"]["light"] == {"ownership": "host", "expected": 60}
    assert stage["ends_at"] == pytest.approx(7 * 86400.0)


@pytest.mark.parametrize(
    "state",
    [StageState.PAUSED, StageState.MANUAL, StageState.RECOVERY_CHECK, StageState.ENDED],
)
def test_a_stage_that_is_not_running_expects_no_level(bench, operator, state):
    running(bench, started_at=0.0, state=state)
    bench.clock.wall = 12 * 3600.0  # the run sheet would say light 60 if the stage were running

    stage = operator.get("/wb/environment").json()["stage"]

    assert stage["state"] == state.value
    assert stage["channels"]["light"] == {"ownership": "host", "expected": None}


def test_open_alerts_are_counted_by_severity(bench, operator):
    bench.alerts.raise_alert("sensor", "temp", "warning", "temperature high")
    bench.alerts.raise_alert("sensor", "humi", "warning", "humidity high")

    assert operator.get("/wb/environment").json()["alerts"] == {"warning": 2}
