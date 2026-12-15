"""A stage an outage, stale readings or a restart paused resumes by itself after a stable window.

AutoResume over a real WorkflowService, the in-memory FakeControl and FakeClock: the runtime
calls ``step`` once a second, so these tests do too.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    ChannelPlan,
    ManualTask,
    Ownership,
    RightKind,
    SamplingPlan,
)
from growbridge.executor.freshness import AUTO_CHECK_SECONDS, readings_fresh
from growbridge.observer.alerts import AlertBook
from growbridge.ports import (
    Actor,
    Denied,
    Difference,
    PumpOffClearance,
    Reading,
    StageEvent,
    StageEventKind,
)
from growbridge.runtime_auto import CONDITIONS, AutoResume
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.workflow.service import WorkflowService

STAGE = "stage-1"
EXPERIMENT = f"experiment-{STAGE}"
WINDOW = 300.0  # production: sampling.interval_seconds
MAX_GAP = 900.0
MAX_WAIT = 3600.0
DIFF = Difference(channel=Channel.LIGHT, field="level", expected=60, actual=0)
KNOWN_CODES = Path(__file__).resolve().parent / "web" / "fixtures" / "known-codes.json"


class LinkControl(FakeControl):
    """A FakeControl whose link delivers a fresh reading whenever it is up and not silent."""

    def __init__(self, clock: FakeClock):
        super().__init__(clock)
        self.silent = False  # connected, but no reading arrives (stale readings)
        self.last_reading: float | None = None

    def readings(self) -> tuple[Reading, ...]:
        if self.is_connected and not self.silent:
            self.last_reading = self.clock.monotonic()
        if self.last_reading is None:
            return ()
        reading = Reading(
            sensor="temp", value=21.0, unit="C", at=self.clock.now(), mono=self.last_reading
        )
        return (reading,)


class Rig:
    def __init__(self, tmp_path: Path):
        self.clock = FakeClock()
        self.control = LinkControl(self.clock)
        self.dbs = (Database(tmp_path / "workflow.db"), Database(tmp_path / "alerts.db"))
        self.workflow = WorkflowService(
            self.dbs[0], self.clock, self.control, check_treatments=False
        )
        self.book = AlertBook(self.dbs[1], self.clock, "dev")
        self.raised: list[tuple[str, str, str | None, dict]] = []
        self.auto = AutoResume(
            self.workflow, self.control, self.clock, self.alert, self.book.resolve
        )
        self.events = 0

    def alert(self, kind, key, message, severity="critical", scope=None, *, code=None, params=None):
        self.raised.append((kind, severity, code, dict(params or {})))
        self.book.raise_alert(kind, key, severity, message, scope, code=code, params=params)
        return True

    @property
    def op(self) -> Actor:
        return Actor(kind="operator", id="op-1", reauth_at=self.clock.now())

    async def running(self, **fields) -> None:
        project = self.workflow.create_project("lettuce light series", self.op)
        protocol = make_protocol(project_id=project)
        self.workflow.save_protocol(protocol, self.op)
        round_id = self.workflow.create_round(project, protocol.id, self.op)
        defaults = {
            "id": f"sheet-{STAGE}",
            "project_id": project,
            "experiment_id": EXPERIMENT,
            "stage_id": STAGE,
            "sampling": SamplingPlan(interval_seconds=WINDOW, max_gap_seconds=MAX_GAP),
            "max_wait_seconds": MAX_WAIT,
        }
        sheet = make_run_sheet(**{**defaults, **fields})
        findings = self.workflow.submit_run_sheet(round_id, sheet, self.op)
        assert not [finding for finding in findings if finding.blocking], findings
        self.workflow.approve(STAGE, self.op)
        await self.workflow.start_stage(STAGE, self.op)

    async def report(self, kind: StageEventKind, **detail) -> None:
        self.events += 1
        event = StageEvent(
            kind=kind,
            stage_id=STAGE,
            event_id=f"ev-{self.events}",
            at=self.clock.now(),
            detail=detail,
        )
        await self.workflow.report(event)

    async def outage_pause(self, **fields) -> None:
        """Running, then paused by a long outage the executor noticed when the link came back."""
        await self.running(**fields)
        await self.report(StageEventKind.DISCONNECT_AFFECTS, seconds=12300.0)
        assert self.state() == "paused"

    async def run(self, seconds: float, step: float = 1.0) -> None:
        """``seconds`` of runtime ticks: time passes, then the watcher steps."""
        for _ in range(round(seconds / step)):
            self.clock.advance(step)
            await self.auto.step()

    def state(self) -> str:
        return self.workflow.stage(STAGE).state.value

    def events_of(self) -> list[str]:
        return [row["event"] for row in self.workflow.history(STAGE)]

    def open_codes(self) -> set[str]:
        return {alert.code for alert in self.book.open() if alert.code is not None}

    def raised_with(self, code: str) -> list[tuple[str, str, str | None, dict]]:
        return [entry for entry in self.raised if entry[2] == code]


@pytest.fixture
def rig(tmp_path):
    made = Rig(tmp_path)
    yield made
    for db in made.dbs:
        db.close()


def unknown_action(clock: FakeClock) -> ActionRecord:
    return ActionRecord(
        request_id="r-1",
        state=ActionState.UNKNOWN,
        channel=Channel.LIGHT,
        planned_level=60,
        right_number=1,
        right_kind=RightKind.STAGE,
        trigger="light-on",
        created_at=clock.now(),
    )


# --- the stable window ---------------------------------------------------------------------------


async def test_resumes_after_one_stable_window(rig):
    await rig.outage_pause()
    await rig.auto.step()  # the link is back: the window starts here

    await rig.run(290)
    assert rig.state() == "paused"

    await rig.run(40)
    assert rig.state() == "running"
    assert rig.events_of()[-2:] == ["disconnect_affects", "auto_resume"]
    detail = rig.workflow.history(STAGE)[-1]["detail"]
    assert (detail["reason"], detail["window_seconds"]) == ("disconnect_affects", WINDOW)


async def test_flapping_link_restarts_the_window(rig):
    """2026-12-01: back at 12:31, dropped again at 12:33, stable from 12:42."""
    await rig.outage_pause()
    await rig.auto.step()

    await rig.run(120)  # up for 2 minutes
    rig.control.is_connected = False
    await rig.run(540)  # down for 9 minutes
    rig.control.is_connected = True
    assert rig.state() == "paused"

    await rig.run(290)  # 950 s since the first return: only the last stretch counts
    assert rig.state() == "paused"
    await rig.run(40)
    assert rig.state() == "running"
    assert rig.events_of().count("auto_resume") == 1


async def test_a_pump_off_cleared_pause_restarts_its_window_when_the_interlock_is_set_again(rig):
    await rig.running()
    await rig.report(StageEventKind.PUMP_OFF_UNCONFIRMED)
    assert rig.state() == "recovery_check"
    rig.clock.advance(60)
    now = rig.clock.now()
    rig.control.clearance = PumpOffClearance("pumpoff_1", now, "run-1", now, now - 2)
    rig.control.diffs = (DIFF,)
    await rig.workflow.try_exit_recovery(STAGE)
    assert rig.state() == "paused"
    await rig.auto.step()

    await rig.run(200)
    rig.control.interlock = True  # the pump-off is unconfirmed again
    await rig.run(30)
    rig.control.interlock = False
    await rig.run(290)
    assert rig.state() == "paused"  # only the stretch after the interlock counts
    await rig.run(40)

    assert rig.state() == "running"
    detail = rig.workflow.history(STAGE)[-1]["detail"]
    assert (rig.events_of()[-1], detail["reason"]) == ("auto_resume", "pump_off_cleared")


async def readback_only_pause(rig) -> None:
    """The recovery was left on the read-back alone: the device matched before the edge's
    report was taken (the runtime takes it after the recovery check and this watcher)."""
    await rig.running()
    await rig.report(StageEventKind.PUMP_OFF_UNCONFIRMED)
    rig.clock.advance(60)
    rig.control.clearance = PumpOffClearance("pumpoff_1", rig.clock.now(), "run-1")
    await rig.workflow.try_exit_recovery(STAGE)
    assert rig.state() == "paused"
    assert rig.workflow.history(STAGE)[-1]["detail"]["clearance"] == "readback_only"


def edge_report(rig) -> None:
    """The edge's report of the run is recorded: the evidence now counts."""
    now = rig.clock.now()
    rig.control.clearance = replace(rig.control.clearance, edge_received_at=now, edge_off_at=now)


async def test_a_readback_only_pause_resumes_once_the_edge_report_is_in(rig):
    await readback_only_pause(rig)
    await rig.auto.step()  # the tick that left recovery: no report yet
    assert rig.raised_with("auto_resume_pending") == []
    edge_report(rig)  # the same tick's auto step takes it, after this watcher

    await rig.run(AUTO_CHECK_SECONDS)  # the pause is asked about again
    assert "auto_resume_pending" in rig.open_codes()
    await rig.run(WINDOW + 10)

    assert rig.state() == "running"
    detail = rig.workflow.history(STAGE)[-1]["detail"]
    assert (rig.events_of()[-1], detail["reason"]) == ("auto_resume", "pump_off_cleared")
    assert (detail["clearance"], detail["run_request_id"]) == ("edge_confirmed", "run-1")


async def test_a_readback_only_pause_without_the_edge_report_waits_for_a_person(rig):
    await readback_only_pause(rig)
    before = len(rig.control.clearance_asked)

    await rig.run(600)

    assert rig.state() == "paused"
    assert rig.raised_with("auto_resume_pending") == [] and rig.raised_with("auto_resumed") == []
    asked = len(rig.control.clearance_asked) - before
    assert 600 / AUTO_CHECK_SECONDS - 1 <= asked <= 600 / AUTO_CHECK_SECONDS + 1  # not each tick


async def test_a_readback_only_pause_restarts_its_window_when_the_interlock_is_set_again(rig):
    await readback_only_pause(rig)
    edge_report(rig)
    await rig.auto.step()

    await rig.run(200)
    rig.control.interlock = True  # the evidence no longer holds
    await rig.run(30)
    rig.control.interlock = False
    await rig.run(290)
    assert rig.state() == "paused"  # only the stretch after the interlock counts
    await rig.run(AUTO_CHECK_SECONDS + 40)

    assert rig.state() == "running"
    detail = rig.workflow.history(STAGE)[-1]["detail"]
    assert (rig.events_of()[-1], detail["reason"]) == ("auto_resume", "pump_off_cleared")


async def test_no_resume_while_readings_are_stale(rig):
    await rig.outage_pause()
    rig.control.silent = True  # connected, but no reading has arrived

    await rig.run(600)
    assert rig.state() == "paused"

    rig.control.silent = False  # readings arrive again: a full window from here
    await rig.run(290)
    assert rig.state() == "paused"
    await rig.run(40)
    assert rig.state() == "running"


async def test_no_resume_while_state_unreadable(rig):
    await rig.outage_pause()
    rig.control.differences_error = Denied("not_connected", "no answer", reason="state_unreadable")

    await rig.run(600)
    assert rig.state() == "paused"

    rig.control.differences_error = None  # the device answers again: a full window from here
    await rig.run(290)
    assert rig.state() == "paused"
    await rig.run(40)
    assert rig.state() == "running"


async def test_no_resume_with_unsettled_actions(rig):
    await rig.outage_pause()
    rig.control.unsettled = (unknown_action(rig.clock),)

    await rig.run(600)

    assert rig.state() == "paused"
    assert "auto_resume" not in rig.events_of()
    assert ("reconcile",) in rig.control.log  # settling was tried before giving up


async def test_no_resume_while_interlocked(rig):
    await rig.outage_pause()
    rig.control.interlock = True

    await rig.run(600)

    assert rig.state() == "paused"
    assert "auto_resume" not in rig.events_of()


async def test_no_resume_while_controls_disabled(rig):
    await rig.outage_pause()
    rig.control.controls = False

    await rig.run(600)

    assert rig.state() == "paused"
    assert "auto_resume" not in rig.events_of()


async def test_observe_only_stage_resumes_with_controls_disabled(rig):
    """Review focus 1: a run sheet that writes nothing does not need device controls."""
    device = Ownership.DEVICE
    observe_only = {
        "channels": (
            ChannelPlan(channel=Channel.LIGHT, ownership=device),
            ChannelPlan(channel=Channel.EXHAUST, ownership=device),
            ChannelPlan(channel=Channel.FAN, ownership=device),
            ChannelPlan(channel=Channel.PUMP, ownership=Ownership.HOST, retained_level=0),
        ),
        "timed_actions": (),
        "care_rules": (),
        "end_actions": (),
    }
    await rig.outage_pause(**observe_only)
    rig.control.controls = False

    await rig.auto.step()
    await rig.run(330)

    assert rig.state() == "running"


@pytest.mark.parametrize("untrusted", ["unsynced", "stepped"])
async def test_no_resume_while_clock_untrusted(rig, untrusted):
    """Review focus 2: the host says its clock is not synchronised, or wall time jumps."""
    await rig.outage_pause()
    await rig.auto.step()
    await rig.run(150)  # half a window with a good clock
    if untrusted == "unsynced":
        rig.clock.synced = False
    else:
        rig.clock.jump(120)  # an NTP step or a manual change: no time passes

    await rig.run(600)
    assert rig.state() == "paused"

    rig.clock.synced = False
    await rig.auto.step()
    rig.clock.synced = True  # the host reports a fresh synchronisation
    await rig.run(290)
    assert rig.state() == "paused"  # the window starts again from the synchronisation
    await rig.run(40)
    assert rig.state() == "running"


async def test_no_resume_after_takeover(rig):
    await rig.outage_pause()
    await rig.auto.step()
    assert "auto_resume_pending" in rig.open_codes()

    await rig.workflow.takeover(STAGE, rig.op)  # how an operator keeps a stage from resuming
    await rig.run(600)

    assert rig.state() == "manual"
    assert "auto_resume" not in rig.events_of()
    assert "auto_resume_pending" not in rig.open_codes()


async def test_no_resume_after_a_pause_signal_dropped_while_paused(rig):
    await rig.outage_pause()
    await rig.auto.step()
    await rig.report(StageEventKind.ALERT_PAUSE)  # arrives while paused: dropped, still binding

    await rig.run(600)

    assert rig.state() == "paused"
    assert "auto_resume" not in rig.events_of()
    assert "auto_resume_pending" not in rig.open_codes()


async def test_no_resume_for_an_operator_pause(rig):
    await rig.running()
    await rig.workflow.pause_stage(STAGE, rig.op, "checking the tent")

    await rig.run(600)

    assert rig.state() == "paused"
    assert rig.raised == []


# --- alerts --------------------------------------------------------------------------------------


async def test_pending_alert_then_resumed_alert_naming_the_channels_put_back(rig):
    await rig.outage_pause()
    rig.control.diffs = (DIFF,)  # the light is off where the run sheet has it on

    await rig.auto.step()
    (pending,) = rig.raised_with("auto_resume_pending")
    assert pending[:2] == ("auto_resume_pending", "info")
    assert pending[3] == {
        "stage_id": STAGE,
        "reason": "disconnect_affects",
        "window_seconds": WINDOW,
    }
    await rig.run(330)

    assert rig.state() == "running"
    assert "auto_resume_pending" not in rig.open_codes()
    (resumed,) = rig.raised_with("auto_resumed")
    assert resumed[:2] == ("auto_resumed", "info")
    assert resumed[3] == {
        "stage_id": STAGE,
        "reason": "disconnect_affects",
        "gap_seconds": 12300.0,
        "channels": ["light"],
    }
    kinds = [row["kind"] for row in rig.workflow.interventions(EXPERIMENT)]
    assert kinds == ["outage_realign"]


async def test_resumed_alert_is_closed_once_it_is_announced(rig):
    await rig.outage_pause()
    await rig.auto.step()
    await rig.run(330)

    assert len(rig.raised_with("auto_resumed")) == 1  # its notification went out on raising
    assert "auto_resumed" not in rig.open_codes()  # a notice: the history event is the record
    await rig.report(StageEventKind.DISCONNECT_AFFECTS, seconds=1200.0)
    await rig.auto.step()
    assert len(rig.raised_with("auto_resume_pending")) == 2  # a new pause, a new notice


async def test_a_pause_device_control_blocks_names_that_switch_instead_of_a_resume(rig):
    await rig.outage_pause()
    rig.control.controls = False

    await rig.auto.step()

    assert rig.raised_with("auto_resume_pending") == []  # no promise of a resume
    (notice,) = rig.raised_with("auto_resume_blocked")
    assert notice[:2] == ("auto_resume_pending", "info")  # the same notice, closed the same way
    assert notice[3] == {
        "stage_id": STAGE,
        "reason": "disconnect_affects",
        "condition": "controls_disabled",
    }


async def test_a_pause_the_automatic_irrigation_switch_blocks_names_that_switch(rig):
    rig.control.auto_irrigation = True  # on when the stage started
    water = ManualTask(id="water", kind="irrigation", at="08:00", seconds=30, automatic=True)
    await rig.outage_pause(manual_tasks=(water,))
    rig.control.auto_irrigation = False  # the service came back with it off

    await rig.auto.step()
    await rig.run(600)

    (notice,) = rig.raised_with("auto_resume_blocked")
    assert notice[3]["condition"] == "auto_irrigation_disabled"
    assert rig.state() == "paused" and "auto_resume" not in rig.events_of()


async def test_expiry_raises_auto_resume_expired_with_the_failing_condition(rig):
    await rig.outage_pause()
    await rig.auto.step()
    rig.control.is_connected = False  # the link never comes back

    await rig.run(MAX_WAIT + 10, step=5.0)
    assert rig.raised_with("auto_resume_expired") == []
    await rig.report(StageEventKind.MAX_WAIT_EXPIRED)  # what the executor reports
    await rig.run(AUTO_CHECK_SECONDS)

    assert rig.events_of()[-1] == "max_wait_expired" and rig.state() == "paused"
    (expired,) = [a for a in rig.book.open() if a.code == "auto_resume_expired"]
    assert expired.severity == "critical"
    assert expired.params == {"stage_id": STAGE, "condition": "link_down"}
    assert "auto_resume_pending" not in rig.open_codes()

    rig.control.is_connected = True  # too late: the wait is over, a person decides
    await rig.run(600)
    assert rig.state() == "paused"

    await rig.workflow.resume_stage(STAGE, rig.op)
    await rig.auto.step()
    assert "auto_resume_expired" not in rig.open_codes()


async def test_expiry_that_stops_the_stage_still_names_the_condition(rig):
    await rig.outage_pause(on_expiry="stop")
    await rig.auto.step()
    rig.control.interlock = True

    await rig.run(MAX_WAIT + 10, step=5.0)
    await rig.report(StageEventKind.MAX_WAIT_EXPIRED)
    await rig.auto.step()

    assert rig.state() == "stopped"
    (expired,) = rig.raised_with("auto_resume_expired")
    assert expired[3] == {"stage_id": STAGE, "condition": "interlocked"}


# --- cost --------------------------------------------------------------------------------------


async def test_device_read_at_most_every_30_seconds(rig):
    await rig.outage_pause()
    await rig.auto.step()
    before = len(rig.control.expected_seen)

    await rig.run(120)

    reads = len(rig.control.expected_seen) - before
    assert 4 <= reads <= 5


# --- pieces ------------------------------------------------------------------------------------


def reading(mono: float, value: float | None = 21.0, quality: str = "ok") -> Reading:
    return Reading(sensor="temp", value=value, unit="C", at=0.0, mono=mono, quality=quality)


def test_readings_fresh_needs_a_valid_reading_within_the_limit():
    assert readings_fresh((reading(100.0),), 1000.0, 900.0)
    assert not readings_fresh((reading(99.0),), 1000.0, 900.0)
    assert not readings_fresh((), 1000.0, 900.0)
    assert not readings_fresh((reading(990.0, value=None),), 1000.0, 900.0)
    assert not readings_fresh((reading(990.0, quality="suspect"),), 1000.0, 900.0)
    assert readings_fresh((reading(50.0), reading(990.0)), 1000.0, 900.0)


def test_every_condition_has_console_text():
    known = json.loads(KNOWN_CODES.read_text(encoding="utf-8"))
    assert set(CONDITIONS) == set(known["autoResume.condition"])
