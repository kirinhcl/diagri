"""A planned irrigation marked automatic runs at its time when both switches are on.

AutoIrrigation over the real control service on the simulated AC5, a real WorkflowService,
Archive and AlertBook, and a FakeClock: the runtime calls ``step`` every tick, so these tests do
too. A "restart" is a new control service, workflow and AutoIrrigation over the same databases
and device: whatever the old process held in memory is gone.
"""

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import Channel, ManualTask, TaskRecord
from growbridge.archive.store import Archive
from growbridge.auto_irrigation import (
    AUTO_OPERATOR,
    CONDITIONS,
    MISSED,
    STOPPED_BY_PUMP_OFF,
    AutoIrrigation,
)
from growbridge.config import Settings
from growbridge.control import refusals
from growbridge.control.priority_gate import NORMAL
from growbridge.control.service import ControlService
from growbridge.executor.freshness import AUTO_CHECK_SECONDS
from growbridge.executor.watchdog import PumpWatchdog
from growbridge.irrigation_run import planned_request_id, run_planned_irrigation
from growbridge.observer.alerts import AlertBook
from growbridge.observer.stage_checks import STAGE_KINDS
from growbridge.planning.manual_tasks import ON_TIME_SECONDS, occurrences
from growbridge.ports import (
    ActionRequest,
    Actor,
    Denied,
    PumpOffRequest,
    StageEvent,
    StageEventKind,
)
from growbridge.readiness import CONDITIONS as READINESS
from growbridge.runtime_auto import CONDITIONS as RESUME_CONDITIONS
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import TIMEZONE, make_protocol, make_run_sheet, make_safety
from growbridge.workflow.service import WorkflowService

STAGE = "stage-1"
EXPERIMENT = f"experiment-{STAGE}"
HOST = "host-a"
ZONE = ZoneInfo(TIMEZONE)
STARTED = datetime(2027, 1, 15, 7, 0, tzinfo=ZONE).timestamp()
DUE = datetime(2027, 1, 15, 8, 0, tzinfo=ZONE).timestamp()
PUMP_SECONDS = 0.05  # the pump is held on the event loop's own clock: keep the tests short
STEP_LIMIT = 2.0  # a step returns well within this (real seconds), whatever the pump does
KNOWN_CODES = Path(__file__).resolve().parent / "web" / "fixtures" / "known-codes.json"


def automatic(task_id="water", at="08:00", seconds=PUMP_SECONDS, **fields) -> ManualTask:
    return ManualTask(
        id=task_id, kind="irrigation", at=at, seconds=seconds, automatic=True, **fields
    )


async def until(condition, limit: float = 3.0) -> None:
    for _ in range(round(limit / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


class Rig:
    """A stage running on the simulated device, with its workflow, archive and auto irrigation."""

    def __init__(self, tmp_path: Path, settings: Settings):
        self.settings = settings
        self.clock = FakeClock(now=STARTED)
        self.sim = SimulatedTransport()
        self.bridge = Bridge(settings, lambda _: self.sim, clock=self.clock)
        self.bridge.request_timeout = 0.2
        self.bridge.readback_interval = 0.01
        names = ("control", "workflow", "archive", "alerts")
        self.dbs = {name: Database(tmp_path / f"{name}.sqlite3") for name in names}
        self.archive = Archive(self.dbs["archive"], tmp_path / "archive", self.clock)
        self.book = AlertBook(self.dbs["alerts"], self.clock, "SIMULATED")
        self.raised: list[tuple[str, str, str, str | None, dict]] = []
        self.control: ControlService
        self.workflow: WorkflowService
        self.auto: AutoIrrigation

    async def open(self) -> None:
        await self.bridge.start()
        for _ in range(100):
            if self.bridge.identity:
                break
            await asyncio.sleep(0.01)
        await self.restart(register=True)

    async def restart(self, register: bool = False) -> None:
        self.control = ControlService(self.bridge, self.dbs["control"], self.clock, HOST)
        if register:
            self.control.register_host()
        await self.control.startup()
        self.workflow = WorkflowService(
            self.dbs["workflow"], self.clock, self.control, check_treatments=False
        )
        self.use_settings()

    def use_settings(self, **fields) -> None:
        """A new AutoIrrigation (nothing remembered) whose local switches are ``fields``."""
        settings = self.settings.model_copy(update=fields)
        self.auto = AutoIrrigation(
            self.workflow,
            self.control,
            self.archive,
            self.clock,
            self.alert,
            settings,
            self.book.resolve,
        )

    def alert(self, kind, key, message, severity="critical", scope=None, *, code=None, params=None):
        self.raised.append((kind, key, severity, code, dict(params or {})))
        self.book.raise_alert(kind, key, severity, message, scope, code=code, params=params)
        return True

    @property
    def op(self) -> Actor:
        return Actor(kind="operator", id="op-1", reauth_at=self.clock.now())

    async def running(self, *tasks: ManualTask) -> None:
        flow = self.workflow
        project = flow.create_project("lettuce light series", self.op)
        protocol = make_protocol(project_id=project)
        flow.save_protocol(protocol, self.op)
        round_id = flow.create_round(project, protocol.id, self.op)
        sheet = make_run_sheet(
            id=f"sheet-{STAGE}",
            project_id=project,
            experiment_id=EXPERIMENT,
            stage_id=STAGE,
            duration_seconds=2 * 86400,
            manual_tasks=tasks,
        )
        findings = flow.submit_run_sheet(round_id, sheet, self.op)
        assert not [finding for finding in findings if finding.blocking], findings
        flow.approve(STAGE, self.op)
        await flow.start_stage(STAGE, self.op)

    async def refresh(self) -> None:
        await self.bridge.request("getDevSta")

    async def at(self, moment: float) -> None:
        """Time jumps to ``moment``, a status arrives, the auto irrigation steps once and the
        run it started (if any) ends."""
        self.clock.advance(moment - self.clock.now())
        await self.refresh()
        await self.auto.step()
        await self.idle()

    async def at_step(self, moment: float) -> None:
        """As ``at``, without waiting for the run it started."""
        self.clock.advance(moment - self.clock.now())
        await self.refresh()
        await self.step_once()

    async def tick(self, seconds: float = 1.0, step: float = 1.0) -> None:
        """``seconds`` of runtime ticks: time passes, a status arrives, the step runs, and the
        run it started (if any) ends before the next tick."""
        for _ in range(max(1, round(seconds / step))):
            self.clock.advance(step)
            await self.refresh()
            await self.auto.step()
            await self.idle()

    async def step_once(self) -> None:
        """One step, which must return while a run it started still holds the pump."""
        await asyncio.wait_for(self.auto.step(), STEP_LIMIT)

    async def idle(self) -> None:
        """Wait (real time) until no automatic run is in flight."""
        await until(lambda: not self.auto.running())

    def hold_pump(self) -> asyncio.Event:
        """The pump stays on until the returned event is set or the run is ended (a stopping
        runtime ends it through the control service); the service's own hold follows."""
        release = asyncio.Event()
        hold = self.control._hold

        async def held(cycle, seconds):
            waits = [asyncio.ensure_future(release.wait()), asyncio.ensure_future(cycle.wait())]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
            return await hold(cycle, seconds)

        self.control._hold = held
        return release

    def pump_writes(self) -> list[int]:
        writes = [c for c in self.sim.commands if c["method"] == "setConfigField"]
        return [c["params"]["O4"]["mOnOff"] for c in writes if "O4" in c["params"]]

    def records(self) -> list[TaskRecord]:
        return list(self.archive.task_records(EXPERIMENT))

    def missed(self) -> list[tuple]:
        return [row for row in self.raised if row[0] == MISSED]

    def open_missed(self) -> list:
        return [alert for alert in self.book.open() if alert.kind == MISSED]

    async def close(self) -> None:
        await self.bridge.stop()
        for db in self.dbs.values():
            db.close()


@pytest_asyncio.fixture
async def build(tmp_path):
    made: list[Rig] = []

    async def factory(**fields) -> Rig:
        defaults = {
            "device": "SIMULATED",
            "token": "x" * 32,
            "data_dir": tmp_path,
            "controls_enabled": True,
            "auto_irrigation": True,
            "pump_cooldown_seconds": 0,
        }
        folder = tmp_path / f"rig-{len(made)}"
        folder.mkdir()
        rig = Rig(folder, Settings(**{**defaults, **fields}))
        made.append(rig)
        await rig.open()
        return rig

    yield factory
    for rig in made:
        await rig.close()


@pytest_asyncio.fixture
async def rig(build):
    return await build()


def key_of(task_id="water", due_at=DUE) -> str:
    return f"{STAGE}:{task_id}:{round(due_at)}"


# --- it runs, once ---------------------------------------------------------------------------


async def test_due_automatic_irrigation_runs_once(rig):
    await rig.running(automatic())
    await rig.at(DUE - 1)
    assert rig.pump_writes() == []

    await rig.tick()

    assert rig.pump_writes() == [1, 0]
    (record,) = rig.records()
    assert (record.outcome, record.operator) == ("done", "system:auto-irrigation")
    assert record.irrigation_request_id == planned_request_id(STAGE, "water", DUE, 1)
    assert PUMP_SECONDS <= record.ran_seconds < PUMP_SECONDS + 1.0  # measured on the loop clock
    assert record.done_at is not None
    receipt = rig.control.receipt(record.irrigation_request_id)
    assert (receipt.operator, receipt.trigger) == (AUTO_OPERATOR, "automatic irrigation water")
    await rig.tick(ON_TIME_SECONDS + 600, step=60)
    assert rig.pump_writes() == [1, 0]  # the next steps never start the pump again
    assert len(rig.records()) == 1 and rig.missed() == []


async def test_a_tick_returns_while_the_pump_runs_and_a_later_tick_records_the_run_once(rig):
    await rig.running(automatic())
    release = rig.hold_pump()
    await rig.at(DUE - 1)
    rig.clock.advance(1)
    await rig.refresh()

    await rig.step_once()  # starts the run and returns: the tick goes on

    await until(lambda: rig.pump_writes() == [1] and rig.control.irrigating())
    for _ in range(3):  # the runtime keeps ticking while the pump runs
        rig.clock.advance(AUTO_CHECK_SECONDS)
        await rig.refresh()
        await rig.step_once()
    assert rig.auto.running() and rig.records() == [] and rig.pump_writes() == [1]
    release.set()
    await rig.idle()
    for _ in range(5):
        rig.clock.advance(AUTO_CHECK_SECONDS)
        await rig.refresh()
        await rig.step_once()
    (record,) = rig.records()
    assert (record.outcome, record.operator) == ("done", AUTO_OPERATOR)
    assert rig.pump_writes() == [1, 0] and rig.missed() == []


async def test_only_one_automatic_run_is_in_flight_at_a_time(rig):
    await rig.running(automatic("water-a"), automatic("water-b"))
    release = rig.hold_pump()
    await rig.at(DUE - 1)
    for _ in range(4):  # checks come due while the first run holds the pump
        rig.clock.advance(AUTO_CHECK_SECONDS)
        await rig.refresh()
        await rig.step_once()
        await asyncio.sleep(0.05)
    assert rig.pump_writes() == [1]  # the second never started beside the first

    release.set()
    await rig.tick(2 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS)

    assert rig.pump_writes() == [1, 0, 1, 0]
    assert sorted(r.task_id for r in rig.records()) == ["water-a", "water-b"]


async def test_manual_irrigation_task_is_not_run_automatically(rig):
    await rig.running(ManualTask(id="water", kind="irrigation", at="08:00", seconds=PUMP_SECONDS))
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 600, step=60)

    assert rig.pump_writes() == []
    assert rig.records() == [] and rig.raised == []  # a person's task: no system record


@pytest.mark.parametrize(
    ("switch", "condition", "alerts"),
    [
        ("auto_irrigation", "auto_irrigation_disabled", 0),  # a deliberate state: no alert
        ("controls_enabled", "controls_disabled", 1),
    ],
)
async def test_switch_off_never_runs(rig, switch, condition, alerts):
    await rig.running(automatic())
    if switch == "auto_irrigation":
        rig.use_settings(auto_irrigation=False)
    else:  # device control off in the configuration the control service reads
        rig.bridge.settings = rig.settings.model_copy(update={"controls_enabled": False})
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 60, step=60)

    assert rig.pump_writes() == []
    (record,) = rig.records()
    assert (record.outcome, record.not_run_reason) == ("not_run", condition)
    assert len(rig.missed()) == alerts


async def test_an_occurrence_a_person_recorded_is_left_alone(rig):
    await rig.running(automatic())
    await rig.at(DUE - 1800)  # watered by hand half an hour early, and recorded
    record = TaskRecord(
        id=new_id("taskrec"),
        experiment_id=EXPERIMENT,
        stage_id=STAGE,
        task_id="water",
        kind="irrigation",
        due_at=DUE,
        outcome="done",
        done_at=rig.clock.now(),
        operator="alice",
        recorded_at=rig.clock.now(),
    )
    rig.archive.add_task_record(record)

    await rig.tick(1800 + ON_TIME_SECONDS + 60, step=60)

    assert rig.pump_writes() == []
    assert rig.records() == [record] and rig.raised == []


# --- it cannot run: retried in the window, then said ------------------------------------------


async def test_link_down_through_the_window_writes_not_run_and_alerts(rig, monkeypatch):
    await rig.running(automatic())
    monkeypatch.setattr(rig.control, "connected", lambda: False)
    await rig.at(DUE)
    await rig.tick(ON_TIME_SECONDS - 60, step=60)
    assert rig.records() == [] and rig.raised == []  # still within its on-time window

    await rig.tick(120, step=60)

    (record,) = rig.records()
    assert (record.outcome, record.not_run_reason) == ("not_run", "link_down")
    assert record.operator == AUTO_OPERATOR and record.done_at is None
    assert record.irrigation_request_id is None
    params = {"stage_id": STAGE, "task_id": "water", "due_at": DUE, "not_run_reason": "link_down"}
    assert rig.missed() == [(MISSED, key_of(), "critical", MISSED, params)]
    (alert,) = rig.open_missed()
    assert alert.scope == ("stage", STAGE)
    await rig.tick(600, step=60)
    rig.use_settings()  # a new process writes neither again
    await rig.tick(120, step=60)
    assert len(rig.records()) == 1 and len(rig.missed()) == 1
    assert rig.pump_writes() == []


async def test_a_stage_paused_through_the_window_says_so(rig):
    await rig.running(automatic())
    await rig.workflow.pause_stage(STAGE, rig.op, "checking the roots")
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 60, step=60)

    assert rig.pump_writes() == []
    (record,) = rig.records()
    assert record.not_run_reason == "stage_not_running"  # recorded, for the data
    assert rig.missed() == [] and rig.open_missed() == []  # a person paused it: no alert


async def system_pause(rig, kind: StageEventKind) -> None:
    event = StageEvent(
        event_id=new_id("event"), kind=kind, stage_id=STAGE, at=rig.clock.now(), detail={}
    )
    await rig.workflow.report(event)
    assert rig.workflow.stage(STAGE).state.value == "paused"


@pytest.mark.parametrize(
    "kind",
    [
        StageEventKind.EXTERNAL_CHANGE,
        StageEventKind.READINGS_STALE,
        StageEventKind.DISCONNECT_AFFECTS,
        StageEventKind.CLOCK_ANOMALY,
        StageEventKind.ALERT_PAUSE,
    ],
)
async def test_a_stage_the_system_paused_through_the_window_raises_the_missed_alert(rig, kind):
    await rig.running(automatic())
    await system_pause(rig, kind)
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 60, step=60)

    assert rig.pump_writes() == []
    (record,) = rig.records()
    assert (record.outcome, record.not_run_reason) == ("not_run", "stage_paused")
    params = {
        "stage_id": STAGE,
        "task_id": "water",
        "due_at": DUE,
        "not_run_reason": "stage_paused",
    }
    assert rig.missed() == [(MISSED, key_of(), "critical", MISSED, params)]


async def test_a_stage_in_its_recovery_check_through_the_window_raises_the_missed_alert(rig):
    await rig.running(automatic())
    await rig.workflow.on_restart()  # nothing here tries to leave the check
    assert rig.workflow.stage(STAGE).state.value == "recovery_check"
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 60, step=60)

    (record,) = rig.records()
    assert record.not_run_reason == "stage_paused"
    assert len(rig.open_missed()) == 1


async def test_an_operator_pause_that_reached_its_longest_wait_is_still_deliberate(rig):
    await rig.running(automatic())
    await rig.workflow.pause_stage(STAGE, rig.op, "checking the roots")
    await system_pause_expiry(rig)
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 60, step=60)

    (record,) = rig.records()
    assert record.not_run_reason == "stage_not_running"
    assert rig.missed() == []


async def system_pause_expiry(rig) -> None:
    event = StageEvent(
        event_id=new_id("event"),
        kind=StageEventKind.MAX_WAIT_EXPIRED,
        stage_id=STAGE,
        at=rig.clock.now(),
        detail={},
    )
    await rig.workflow.report(event)
    assert rig.workflow.history(STAGE)[-1]["event"] == "max_wait_expired"


async def test_a_stage_taken_over_through_the_window_raises_no_alert(rig):
    await rig.running(automatic())
    await rig.workflow.takeover(STAGE, rig.op)
    await rig.at(DUE)

    await rig.tick(ON_TIME_SECONDS + 60, step=60)

    assert rig.pump_writes() == []
    (record,) = rig.records()
    assert record.not_run_reason == "stage_not_running"  # recorded, for the data
    assert rig.missed() == [] and rig.open_missed() == []  # a person took it over: no alert


async def test_an_unreadable_device_is_read_every_auto_check_seconds(rig, monkeypatch):
    await rig.running(automatic())
    reads: list[float] = []

    async def unreadable():
        reads.append(rig.clock.monotonic())
        raise Denied("not_connected", "no answer", reason="state_unreadable")

    monkeypatch.setattr(rig.control, "read_state", unreadable)
    await rig.at(DUE)
    await rig.tick(3 * AUTO_CHECK_SECONDS - 1)
    assert [round(mono - reads[0]) for mono in reads] == [0, 30, 60]

    await rig.tick(ON_TIME_SECONDS, step=60)

    assert rig.pump_writes() == []
    (record,) = rig.records()
    assert record.not_run_reason == "device_unreadable"


async def test_second_due_irrigation_runs_after_cooldown(build):
    rig = await build(pump_cooldown_seconds=600)
    await rig.running(automatic("water-a"), automatic("water-b"))
    await rig.at(DUE)
    assert rig.pump_writes() == [1, 0]  # a ran; b was refused: too soon after a
    assert [r.task_id for r in rig.records()] == ["water-a"]

    await rig.tick(570, step=30)
    assert rig.pump_writes() == [1, 0]  # a refusal for the cooldown is only a wait
    await rig.tick(30, step=30)

    assert rig.pump_writes() == [1, 0, 1, 0]
    done = sorted((r.task_id, r.outcome) for r in rig.records())
    assert done == [("water-a", "done"), ("water-b", "done")]
    await rig.tick(ON_TIME_SECONDS, step=60)
    assert rig.missed() == [] and len(rig.records()) == 2


# --- a restart never waters twice, and never loses a run ---------------------------------------


async def test_restart_mid_run_does_not_water_twice(rig):
    await rig.running(automatic(seconds=5))
    rig.hold_pump()  # never released: the runtime stops while the pump runs
    await rig.at(DUE - 1)
    rig.clock.advance(1)
    await rig.refresh()
    await rig.step_once()
    await until(lambda: rig.pump_writes() == [1] and rig.control.irrigating())

    await asyncio.wait_for(rig.auto.stop(), STEP_LIMIT)  # what the stop hook does

    assert rig.pump_writes() == [1, 0] and not rig.control.irrigating()  # off ran
    assert rig.records() == [] and not rig.auto.running()  # no record yet
    await rig.tick()  # a stopped AutoIrrigation starts nothing
    assert rig.pump_writes() == [1, 0]

    await rig.restart()
    await rig.tick()

    assert rig.pump_writes() == [1, 0]
    (record,) = rig.records()
    assert record.irrigation_request_id == planned_request_id(STAGE, "water", DUE, 1)
    assert (record.outcome, record.operator) == ("partial", AUTO_OPERATOR)
    await rig.tick(ON_TIME_SECONDS + 60, step=60)
    assert rig.pump_writes() == [1, 0] and len(rig.records()) == 1 and rig.missed() == []


async def test_a_run_whose_record_was_lost_is_recorded_after_its_window(rig, monkeypatch):
    await rig.running(automatic())
    real = rig.archive.add_task_record

    def lost(record):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rig.archive, "add_task_record", lost)
    await rig.at(DUE - 1)
    with pytest.raises(RuntimeError):
        await rig.tick(2)  # the pump ran; its record was not written, and the tick hears of it
    monkeypatch.setattr(rig.archive, "add_task_record", real)
    assert rig.pump_writes() == [1, 0] and rig.records() == []

    rig.clock.advance(ON_TIME_SECONDS + 3600)  # down until long after the window
    await rig.restart()
    await rig.tick()

    (record,) = rig.records()
    assert (record.outcome, record.operator) == ("done", AUTO_OPERATOR)
    assert record.irrigation_request_id == planned_request_id(STAGE, "water", DUE, 1)
    assert rig.pump_writes() == [1, 0] and rig.missed() == []


# --- an operator's pump-off holds against a run that has not started its pump yet --------------


def press(request_id="off-1") -> PumpOffRequest:
    return PumpOffRequest(request_id=request_id, operator="alice", trigger="operator")


async def start_waiting_run(rig, monkeypatch, where: str) -> asyncio.Event:
    """The automatic run is accepted and waits: for the edge's arm, which then succeeds
    (``arming``) or fails (``arm-refused``), or for the gate. Returns what lets it go on."""
    go = asyncio.Event()
    begun = asyncio.Event()
    if where == "gate":

        async def hold_the_gate():
            async with rig.control.gate.acquire(NORMAL):
                begun.set()
                await go.wait()

        rig.holder = asyncio.create_task(hold_the_gate())
        await begun.wait()
    else:

        async def arm(request_id, device_id):
            begun.set()
            await go.wait()
            if where == "arm-refused":
                raise refusals.edge_guard_unavailable()

        monkeypatch.setattr(rig.control.guard, "arm", arm)
    await rig.at_step(DUE)
    first = planned_request_id(STAGE, "water", DUE, 1)
    if where == "gate":
        await until(lambda: rig.control.receipt(first) is not None)
    else:
        await asyncio.wait_for(begun.wait(), 3)
    return go


WAITING = ["arming", "arm-refused", "gate"]


async def long_after(rig) -> None:
    """The checks go on well past the next one, and past the window."""
    await rig.tick(5 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS / 2)
    await rig.tick(ON_TIME_SECONDS + 600, step=60)


@pytest.mark.parametrize("where", WAITING)
async def test_a_pressed_pump_off_is_not_undone_by_the_next_check(rig, monkeypatch, where):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, where)

    off = asyncio.create_task(rig.control.operator_pump_off(press()))
    await until(lambda: rig.control.receipt("off-1") is not None)
    go.set()
    assert (await off).state.value == "confirmed"
    await rig.idle()
    monkeypatch.undo()
    await long_after(rig)

    assert 1 not in rig.pump_writes()
    (record,) = rig.records()
    assert (record.outcome, record.not_run_reason) == ("not_run", STOPPED_BY_PUMP_OFF)
    assert record.operator == AUTO_OPERATOR and record.irrigation_request_id is None
    assert record.recorded_at < DUE + 2 * AUTO_CHECK_SECONDS  # said at once, not after the window
    assert rig.missed() == []  # a person chose it: no alert


@pytest.mark.parametrize("where", WAITING)
async def test_one_pressed_without_a_link_holds_once_the_link_is_back(rig, monkeypatch, where):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, where)
    rig.sim.drop(refuse_connect=True)

    with pytest.raises(Denied) as error:
        await rig.control.operator_pump_off(press())
    rig.sim.restore()
    async with asyncio.timeout(10):
        while not (rig.bridge.connected and rig.control.pump_reading().mono):
            await asyncio.sleep(0.01)
    go.set()
    await rig.idle()
    monkeypatch.undo()
    await long_after(rig)

    assert error.value.reason == "no_live_link"
    assert 1 not in rig.pump_writes()
    assert [record.not_run_reason for record in rig.records()] == [STOPPED_BY_PUMP_OFF]


@pytest.mark.parametrize("where", WAITING)
async def test_a_pressed_pump_off_holds_across_a_restart(rig, monkeypatch, where):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, where)
    off = asyncio.create_task(rig.control.operator_pump_off(press()))
    await until(lambda: rig.control.receipt("off-1") is not None)
    go.set()
    await off
    await rig.idle()
    monkeypatch.undo()
    assert rig.records() == []  # the process ends before the next step

    await rig.restart()
    await rig.workflow.on_restart()
    await rig.workflow.try_exit_recovery(STAGE)
    await rig.workflow.resume_stage(STAGE, rig.op)  # running again: a new attempt could water
    await long_after(rig)

    assert 1 not in rig.pump_writes()
    assert [record.not_run_reason for record in rig.records()] == [STOPPED_BY_PUMP_OFF]


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
async def test_a_run_the_systems_own_pump_off_voided_is_tried_again(rig, monkeypatch, trigger):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, "gate")

    assert await rig.control.pump_off(trigger) is True
    go.set()
    await rig.idle()
    await rig.tick(2 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS)

    first = rig.control.receipt(planned_request_id(STAGE, "water", DUE, 1))
    assert first.state.value == "void"
    assert rig.pump_writes()[-2:] == [1, 0]
    assert [record.outcome for record in rig.records()] == ["done"]


async def test_a_run_a_protection_write_voided_is_tried_again(rig, monkeypatch):
    number = rig.control.approve_safety(make_safety(), "op-1")
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, "gate")
    request = ActionRequest(
        request_id="rule-1", right_number=number, channel=Channel.LIGHT, level=0, trigger="protect"
    )
    write = asyncio.create_task(rig.control.submit(request))
    await until(lambda: rig.control.receipt("rule-1") is not None)
    go.set()
    await write
    await rig.idle()
    await rig.tick(2 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS)

    assert rig.pump_writes() == [1, 0]
    assert [record.outcome for record in rig.records()] == ["done"]


async def test_a_person_may_make_up_what_a_pump_off_stopped(rig, monkeypatch):
    await rig.running(automatic(make_up_allowed=True))
    go = await start_waiting_run(rig, monkeypatch, "gate")
    off = asyncio.create_task(rig.control.operator_pump_off(press()))
    await until(lambda: rig.control.receipt("off-1") is not None)
    go.set()
    await off
    await rig.idle()
    await rig.tick()
    stage = rig.workflow.active_stage()
    (item,) = [i for i in occurrences(stage.run_sheet, STARTED, DUE + 1) if i.due_at == DUE]

    run = await run_planned_irrigation(rig.control, rig.archive, stage, item, "alice", rig.clock)

    assert run.record is not None and run.record.outcome == "done"
    assert run.action.request_id == planned_request_id(STAGE, "water", DUE, 2)
    assert rig.pump_writes() == [0, 1, 0]


# --- the pump watchdog, the alert's life, the console's codes ----------------------------------


async def test_watchdog_stays_quiet_during_an_automatic_run(rig):
    await rig.running(automatic())
    watchdog = PumpWatchdog(rig.control, rig.workflow, rig.clock)
    watchdog.alert = rig.alert
    watchdog.resolve = lambda kind, key: True
    release = rig.hold_pump()
    await rig.at(DUE - 1)
    rig.clock.advance(1)
    await rig.refresh()
    await rig.step_once()
    await until(lambda: rig.pump_writes() == [1] and rig.control.irrigating())
    rig.clock.advance(0.1)
    await rig.refresh()  # a status newer than the pump-on: the pump reads on
    assert rig.control.pump_reading().on is True

    await watchdog.step(rig.workflow.active_stage())

    assert rig.pump_writes() == [1] and rig.raised == []  # not an unexpected pump-on
    release.set()
    await rig.idle()
    rig.clock.advance(1)
    await rig.refresh()
    await watchdog.step(rig.workflow.active_stage())
    assert rig.pump_writes() == [1, 0] and rig.raised == []
    assert rig.workflow.interventions(EXPERIMENT) == ()


async def test_a_missed_alert_closes_once_a_person_makes_the_irrigation_up(rig, monkeypatch):
    await rig.running(automatic(make_up_allowed=True))
    monkeypatch.setattr(rig.control, "connected", lambda: False)
    await rig.at(DUE)
    await rig.tick(ON_TIME_SECONDS + 60, step=60)
    assert [a.key for a in rig.open_missed()] == [key_of()]
    monkeypatch.undo()

    stage = rig.workflow.active_stage()
    items = occurrences(stage.run_sheet, stage.started_at, DUE + 1)
    (item,) = [i for i in items if i.due_at == DUE]
    run = await run_planned_irrigation(rig.control, rig.archive, stage, item, "alice", rig.clock)
    assert run.record is not None and run.record.outcome == "done"
    await rig.tick(AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS)

    assert rig.open_missed() == []
    assert rig.pump_writes() == [1, 0]
    assert MISSED in STAGE_KINDS  # and it closes when its stage is no longer the active one


async def test_a_stop_whose_pump_off_is_not_confirmed_leaves_a_warning(rig, caplog):
    await rig.running(automatic(seconds=5))
    rig.hold_pump()
    await rig.at(DUE - 1)
    rig.clock.advance(1)
    await rig.refresh()
    await rig.step_once()
    await until(lambda: rig.pump_writes() == [1] and rig.control.irrigating())
    rig.sim.fail_off = True  # the device does not take the pump-off

    await asyncio.wait_for(rig.auto.stop(), 3 * STEP_LIMIT)

    assert rig.control.interlocked()
    warned = [r for r in caplog.records if r.levelname == "WARNING" and "still be on" in r.message]
    assert len(warned) == 1, [r.message for r in caplog.records]


async def test_a_stop_waits_for_the_runs_pump_off_before_it_sends_the_pump_off_again(rig):
    await rig.running(automatic(seconds=5))
    rig.hold_pump()
    await rig.at(DUE - 1)
    rig.clock.advance(1)
    await rig.refresh()
    await rig.step_once()
    await until(lambda: rig.pump_writes() == [1] and rig.control.irrigating())
    rig.sim.fail_off = True  # the run's own pump-off is not confirmed

    await asyncio.wait_for(rig.auto.stop(), 3 * STEP_LIMIT)

    assert not rig.control.irrigating()  # the run ended before the stop looked
    assert rig.pump_writes() == [1, 0, 0, 0, 0]  # the run's two tries, then the stop's two
    assert rig.control.last_pump_off_id() is not None  # sent once more on the dedicated path


async def test_a_stop_logs_a_run_that_failed_before_its_result_was_taken(rig, monkeypatch, caplog):
    await rig.running(automatic())

    def lost(record):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rig.archive, "add_task_record", lost)
    await rig.at(DUE)  # the run ends with the error; no step has taken it yet

    await rig.auto.stop()

    errors = [r for r in caplog.records if r.levelname == "ERROR" and "disk full" in r.message]
    assert len(errors) == 1, [r.message for r in caplog.records]


async def test_a_stop_logs_a_cooldown_refusal_of_the_last_run_as_a_wait(rig, monkeypatch, caplog):
    await rig.running(automatic())

    async def refused(*args, **kwargs):
        raise refusals.irrigation_running(rig.control.device_id)

    monkeypatch.setattr(rig.control, "irrigate", refused)
    await rig.at(DUE)  # the run is refused; no step has taken its result yet

    with caplog.at_level(logging.INFO, logger="growbridge.auto_irrigation"):
        await rig.auto.stop()

    assert [r.message for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert any("irrigation_running" in r.getMessage() for r in caplog.records)


async def test_a_stop_while_the_device_is_read_starts_no_run(rig, monkeypatch):
    await rig.running(automatic())
    await rig.at(DUE - 1)
    read = rig.control.read_state

    async def read_while_the_runtime_stops():
        state = await read()
        await rig.auto.stop()  # the stop hook runs while the step awaits the device
        return state

    monkeypatch.setattr(rig.control, "read_state", read_while_the_runtime_stops)
    rig.clock.advance(1)
    await rig.refresh()

    await rig.step_once()
    await rig.idle()

    assert rig.pump_writes() == [] and rig.records() == []


async def test_a_persons_run_in_flight_is_not_recorded_as_a_system_run(rig):
    await rig.running(automatic())
    release = rig.hold_pump()
    await rig.at(DUE - 1)
    stage = rig.workflow.active_stage()
    (item,) = occurrences(stage.run_sheet, STARTED, DUE + 1)
    rig.clock.advance(1)
    person = asyncio.create_task(
        run_planned_irrigation(rig.control, rig.archive, stage, item, rig.op.id, rig.clock)
    )
    await until(lambda: rig.control.irrigating())

    await rig.refresh()
    await rig.step_once()  # the system steps while the person's run holds the pump
    release.set()
    await asyncio.wait_for(person, STEP_LIMIT)
    await rig.tick()

    assert rig.pump_writes() == [1, 0]
    assert [(r.outcome, r.operator) for r in rig.records()] == [("done", rig.op.id)]


def test_conditions_are_the_not_run_reasons_the_console_knows():
    known = json.loads(KNOWN_CODES.read_text(encoding="utf-8"))
    assert set(CONDITIONS) == set(known["tasks.notRun"])
    assert MISSED in known["alert.kind"]
    # a condition both watchers look at has one name, whichever alert or record names it
    assert set(READINESS) <= set(CONDITIONS) & set(RESUME_CONDITIONS)
