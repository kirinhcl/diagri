"""Persistently refused writes raise one alert per stage, channel and reason."""

from types import SimpleNamespace

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import Channel
from growbridge.executor.engine import TickReport, WriteRefusal
from growbridge.observer.alerts import AlertBook
from growbridge.runtime_refusals import ALERT_KIND, PERSISTENT_CODES, execute_step, refusal_alerts
from growbridge.sim.clock import FakeClock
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


def test_every_lasting_refusal_has_console_text():
    import json
    from pathlib import Path

    known = Path(__file__).resolve().parent / "web" / "fixtures" / "known-codes.json"
    reasons = set(json.loads(known.read_text(encoding="utf-8"))["writeRefused.reason"])
    assert reasons == PERSISTENT_CODES
