"""Persistently refused writes raise one alert per stage, channel and reason."""

from types import SimpleNamespace

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import LEVEL_RANGES, Channel, Condition, ProtectionRule, RuleAction
from growbridge.executor.engine import TickReport, WriteRefusal
from growbridge.observer.alerts import AlertBook
from growbridge.ports import Capabilities
from growbridge.runtime_refusals import (
    ALERT_KIND,
    PERSISTENT_CODES,
    UNSETTLED,
    execute_step,
    refusal_alerts,
    safety_minimum_step,
)
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_safety
from growbridge.workflow.states import StageState

STAGE = "stage-1"


class FakeRuntime:
    def __init__(self, tmp_path, state=StageState.RUNNING):
        self.book = AlertBook(Database(tmp_path / "alerts.sqlite3"), FakeClock(now=1000.0), "dev")
        self.state = state
        self.workflow = SimpleNamespace(stage=lambda _id: SimpleNamespace(state=self.state))
        self.notified = 0
        self.report = TickReport(at=0.0)
        self.executor = SimpleNamespace(tick=self._tick)
        no_minimum = SimpleNamespace(min_running_levels={})
        self.unknown: list[Channel] = []  # channels with an action whose result is unknown
        self.control = SimpleNamespace(
            safety=lambda: None,
            capabilities=lambda: no_minimum,
            unsettled_actions=lambda: tuple(SimpleNamespace(channel=c) for c in self.unknown),
        )

    async def _tick(self):
        return self.report

    def alert(self, kind, key, message, severity="critical", scope=None, *, code=None, params=None):
        row = self.book.raise_alert(kind, key, severity, message, scope, code=code, params=params)
        self.notified += row.count == 1  # the runtime announces only a new row

    def resolve_alert(self, kind, key, scope=None):
        return self.book.resolve(kind, key, scope)

    def open(self):
        return [a for a in self.book.open() if a.kind == ALERT_KIND]


def refused(code="controls_disabled", channel=Channel.LIGHT):
    return TickReport(
        at=0.0,
        refusals=(WriteRefusal(stage_id=STAGE, channel=channel, code=code, cause="start"),),
    )


@pytest.fixture
def runtime(tmp_path):
    return FakeRuntime(tmp_path)


def test_repeated_refusals_open_one_alert(runtime):
    for _ in range(60):
        refusal_alerts(runtime, refused())

    (alert,) = runtime.open()
    assert alert.scope == ("stage", STAGE)
    assert alert.count == 60
    assert alert.code == "write_refused"
    assert set(alert.params) == {"stage_id", "channel", "refusal", "cause"}
    assert alert.params["refusal"] == "controls_disabled"


def test_a_write_on_the_channel_closes_the_alert(runtime):
    refusal_alerts(runtime, refused())
    refusal_alerts(runtime, TickReport(at=0.0, written=((STAGE, Channel.EXHAUST),)))
    assert len(runtime.open()) == 1  # another channel does not close it

    refusal_alerts(runtime, TickReport(at=0.0, written=((STAGE, Channel.LIGHT),)))

    assert runtime.open() == []


def test_alert_stays_open_while_nothing_is_attempted(runtime):
    refusal_alerts(runtime, refused())

    refusal_alerts(runtime, TickReport(at=0.0))  # an outage: no refusal, no write

    assert len(runtime.open()) == 1


def test_alert_closes_when_the_stage_leaves_running(runtime):
    refusal_alerts(runtime, refused())
    runtime.state = StageState.PAUSED

    refusal_alerts(runtime, TickReport(at=0.0))

    assert runtime.open() == []


@pytest.mark.parametrize("code", ["not_connected", "interlock", "stale"])
def test_transient_codes_raise_no_alert(runtime, code):
    assert code not in PERSISTENT_CODES

    refusal_alerts(runtime, refused(code))

    assert runtime.open() == []


async def test_execute_step_ticks_the_executor_and_raises_the_alert(runtime):
    runtime.report = refused()

    report = await execute_step(runtime)

    assert report is runtime.report
    assert len(runtime.open()) == 1


def test_a_persistent_refusal_on_a_paused_stage_keeps_one_alert_open(runtime, caplog):
    runtime.state = StageState.PAUSED  # a protection write is still sent for a paused stage

    with caplog.at_level("WARNING", logger="growbridge.runtime_refusals"):
        for _ in range(60):
            refusal_alerts(runtime, refused("storage_guard"))

    (alert,) = runtime.open()
    assert alert.count == 60
    assert runtime.notified == 1
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


def test_the_paused_stage_alert_closes_when_the_refusals_stop(runtime):
    runtime.state = StageState.PAUSED
    refusal_alerts(runtime, refused())

    refusal_alerts(runtime, TickReport(at=0.0))

    assert runtime.open() == []


def test_a_tick_leaves_an_open_startup_alert_alone(tmp_path):
    runtime = FakeRuntime(tmp_path, state=StageState.RECOVERY_CHECK)
    key = f"{STAGE}:startup:controls_disabled"
    runtime.alert(ALERT_KIND, key, "startup", "critical", ("stage", STAGE))

    refusal_alerts(runtime, TickReport(at=0.0))

    assert [a.key for a in runtime.open()] == [key]


def test_a_controls_refusal_raises_nothing_while_the_startup_alert_is_open(runtime):
    startup = f"{STAGE}:startup:controls_disabled"
    runtime.alert(ALERT_KIND, startup, "startup", "critical", ("stage", STAGE))
    notified = runtime.notified

    for _ in range(3):
        refusal_alerts(runtime, refused())  # the startup alert already says so for every channel
    refusal_alerts(runtime, refused(code="storage_guard"))  # another reason still raises its own

    assert {a.key for a in runtime.open()} == {startup, f"{STAGE}:light:storage_guard"}
    assert runtime.notified == notified + 1


def test_an_alert_stays_open_while_its_stage_cannot_be_read(runtime, caplog):
    refusal_alerts(runtime, refused())

    def unreadable(_stage_id):
        raise RuntimeError("database is locked")

    runtime.workflow = SimpleNamespace(stage=unreadable)
    refusal_alerts(runtime, TickReport(at=0.0))

    assert len(runtime.open()) == 1  # not known to have stopped: the refusal may still go on
    assert "database is locked" in caplog.text


def held(stage_id=None, channel=Channel.LIGHT, cause=None, reason="unknown_result"):
    """A care (stage) or idle (no stage) write held because its channel has an unknown result."""
    if cause is None:
        cause = f"idle:{channel.value}" if stage_id is None else "care:step-1"
    refusal = WriteRefusal(
        stage_id=stage_id, channel=channel, code="unsettled", cause=cause, reason=reason
    )
    return TickReport(at=0.0, refusals=(refusal,))


@pytest.mark.parametrize("cause", ["experiment_action:a1", "rule:r1", "end:light"])
@pytest.mark.parametrize("unknown", [[Channel.EXHAUST], [Channel.LIGHT]])
def test_an_ordinary_write_held_on_an_unknown_result_raises_no_alert(runtime, cause, unknown):
    runtime.unknown = unknown  # on another channel, or on its own: still no held-channel alert

    refusal_alerts(runtime, held(STAGE, cause=cause))

    assert runtime.open() == []


@pytest.mark.parametrize("reason", ["still_starting", "old_path_running"])
@pytest.mark.parametrize("stage_id", [None, STAGE])
def test_an_unsettled_refusal_for_another_reason_raises_no_alert(runtime, reason, stage_id):
    runtime.unknown = [Channel.LIGHT]

    refusal_alerts(runtime, held(stage_id, reason=reason))

    assert runtime.open() == []


@pytest.mark.parametrize("stage_id", [None, STAGE])
def test_a_care_write_held_by_no_unknown_action_on_its_channel_raises_no_alert(runtime, stage_id):
    runtime.unknown = [Channel.EXHAUST]  # never names the light: the alert would be wrong

    refusal_alerts(runtime, held(stage_id))

    assert runtime.open() == []


def test_an_idle_channel_held_on_an_unknown_result_raises_one_critical_alert(runtime):
    runtime.unknown = [Channel.LIGHT]

    for _ in range(5):
        refusal_alerts(runtime, held())

    (alert,) = runtime.open()
    assert alert.key == "idle:light:unsettled" and alert.scope is None
    assert alert.severity == "critical" and alert.code == "write_refused"
    assert alert.params["channel"] == "light" and alert.params["refusal"] == "unsettled"
    assert alert.count == 5 and runtime.notified == 1


@pytest.mark.parametrize("stage_id", [None, STAGE])
def test_a_held_channel_alert_stays_open_until_the_unknown_action_is_settled(runtime, stage_id):
    runtime.state = StageState.PAUSED  # care runs while the stage is paused
    runtime.unknown = [Channel.LIGHT, Channel.EXHAUST]
    refusal_alerts(runtime, held(stage_id))

    refusal_alerts(runtime, TickReport(at=0.0))  # nothing tried: the hold goes on
    runtime.unknown = [Channel.EXHAUST]  # another channel's unknown action does not keep it open
    assert len(runtime.open()) == 1

    refusal_alerts(runtime, TickReport(at=0.0))

    assert runtime.open() == []


def test_every_lasting_refusal_has_console_text():
    import json
    from pathlib import Path

    known = Path(__file__).resolve().parent / "web" / "fixtures" / "known-codes.json"
    reasons = set(json.loads(known.read_text(encoding="utf-8"))["writeRefused.reason"])
    assert reasons == PERSISTENT_CODES | {UNSETTLED}


# --- an approved safety rule below the controller's minimum (design 2026-12-07-exhaust-minimum) ---


def damp_vent(level):
    return ProtectionRule(
        id="damp-vent",
        sensor="humi",
        unit="%",
        validity_seconds=20,
        trigger=Condition(op=">", value=85),
        duration_seconds=30,
        action=RuleAction(channel=Channel.EXHAUST, level=level),
    )


def in_force(runtime, level, minimum=25):
    safety = make_safety(rules=(damp_vent(level),))
    minimums = {Channel.EXHAUST: minimum} if minimum else {}
    caps = Capabilities(
        version="v",
        sensors={},
        level_ranges=dict(LEVEL_RANGES),
        outlets={},
        min_running_levels=minimums,
    )
    runtime.control = SimpleNamespace(safety=lambda: safety, capabilities=lambda: caps)


def minimum_alerts(runtime):
    return [a for a in runtime.book.open() if a.kind == "safety_below_minimum"]


def test_an_in_force_safety_rule_below_the_minimum_raises_one_critical_alert(runtime):
    in_force(runtime, 20)

    safety_minimum_step(runtime)
    safety_minimum_step(runtime)

    (alert,) = minimum_alerts(runtime)
    assert alert.severity == "critical" and alert.code == "safety_below_minimum"
    assert alert.params == {"names": ["damp-vent"], "channel": "exhaust", "min": 25}
    assert alert.scope is None and runtime.notified == 1


def test_the_safety_alert_closes_once_a_corrected_set_is_in_force(runtime):
    in_force(runtime, 20)
    safety_minimum_step(runtime)

    in_force(runtime, 25)
    safety_minimum_step(runtime)

    assert minimum_alerts(runtime) == []


async def test_execute_step_also_flags_safety_rules_below_the_minimum(runtime):
    in_force(runtime, 20)

    await execute_step(runtime)

    assert len(minimum_alerts(runtime)) == 1


def test_without_a_minimum_no_safety_alert_is_raised(runtime):
    in_force(runtime, 20, minimum=0)

    safety_minimum_step(runtime)

    assert minimum_alerts(runtime) == []
