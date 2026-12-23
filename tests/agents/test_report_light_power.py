"""The round report checks treatment delivery with the light's switched outlet: a dimmed light
without mains power is a treatment that never ran (design 2026-12-01-light-outlet-power)."""

import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from growbridge.agents import handlers_report
from growbridge.sim.fixtures import make_protocol
from growbridge.vocab import load_catalog, packaged_text

HIGH = next(t for t in make_protocol().treatments if t.id == "high")  # light 70
UNPOWERED = {"light": {"level": 70, "on": 1}, "outlet": {"O1": {"on": 0}}}


def test_the_report_checks_delivery_with_the_light_outlet(monkeypatch):
    monkeypatch.setattr(handlers_report, "_samples", lambda *args: [(0.0, UNPOWERED)] * 5)
    monkeypatch.setattr(handlers_report, "allocated", lambda protocol, number: HIGH)
    caps = SimpleNamespace(light_power_outlet=1)
    store = SimpleNamespace(experiment_timezone=lambda experiment_id: None)
    deps = SimpleNamespace(
        archive=SimpleNamespace(root=Path("archive")),
        control=SimpleNamespace(capabilities=lambda: caps),
        workflow=SimpleNamespace(catalog=load_catalog(packaged_text()), store=store),
    )
    frozen = SimpleNamespace(snaps=[SimpleNamespace(experiment_id="e1")], round_of={"e1": 1})
    context = handlers_report._check_context(deps, frozen)

    check = handlers_report._treatment_check(context, None, frozen, Event())

    assert check.failed == frozenset({"e1"})
    assert check.details[0]["problems"][0]["recorded"] == [0]


def test_samples_without_a_capture_time_use_the_receive_time(tmp_path):
    folder = tmp_path / "snapshots" / "s1"
    folder.mkdir(parents=True)
    lines = [
        {"captured_at": None, "received_at": 100.0, "data": {"a": 1}},
        {"captured_at": 50.0, "received_at": 100.0, "data": {"a": 2}},
    ]
    (folder / "samples.jsonl").write_text("\n".join(json.dumps(line) for line in lines))
    context = SimpleNamespace(folder=tmp_path / "snapshots")

    found = handlers_report._samples(context, SimpleNamespace(id="s1"), Event())

    assert found == [(100.0, {"a": 1}), (50.0, {"a": 2})]
