"""The round report checks treatment delivery with the light's switched outlet: a dimmed light
without mains power is a treatment that never ran (design 2026-12-01-light-outlet-power)."""

from types import SimpleNamespace

from growbridge.agents import handlers_report
from growbridge.sim.fixtures import make_protocol

HIGH = next(t for t in make_protocol().treatments if t.id == "high")  # light 70
UNPOWERED = {"light": {"level": 70, "on": 1}, "outlet": {"O1": {"on": 0}}}


def test_the_report_checks_delivery_with_the_light_outlet(monkeypatch):
    monkeypatch.setattr(handlers_report, "_samples", lambda deps, snap: [UNPOWERED] * 5)
    monkeypatch.setattr(handlers_report, "allocated", lambda protocol, number: HIGH)
    caps = SimpleNamespace(light_power_outlet=1)
    deps = SimpleNamespace(control=SimpleNamespace(capabilities=lambda: caps))
    frozen = SimpleNamespace(snaps=[SimpleNamespace(experiment_id="e1")], round_of={"e1": 1})

    check = handlers_report._treatment_check(deps, None, frozen)

    assert check.failed == frozenset({"e1"})
    assert check.details[0]["problems"][0]["recorded"] == [0]
