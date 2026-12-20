"""Every pump run on an SSH edge is guarded by a pump-off the edge holds (design 6.3).

The edge is a transport double over the simulated AC5: ``guard_required`` is True, ``arm`` can
succeed or fail, and every arm, pump write, disarm and ack lands in one list in the order it
happened. A reconnect is emulated by handing the bridge a new session over the same device:
``Bridge.run`` reconnects on real time, and the control service only sees ``bridge.transport``.
When a session ends with a pump-off armed, the test does what the edge does: it puts that exact
command on the radio, and the next session reports it.
"""

import asyncio
import copy
import json
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
import pytest_asyncio
from test_control_interlock import PUMP_SECONDS

from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    ManualTask,
    RightKind,
    TaskRecord,
)
from growbridge.archive.store import Archive
from growbridge.control.priority_gate import NORMAL
from growbridge.control.service import ControlService
from growbridge.irrigation_run import planned_request_id, ran
from growbridge.ports import ActionRequest, Actor, Denied, RightScope
from growbridge.runtime_auto import auto_step
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.workflow.service import WorkflowService

DEVICE = "SIMULATED"
HOST = "host-a"
STAGE = "stage-1"
EXPERIMENT = "experiment-stage-1"
HOLD = 1.0  # seconds a mid-run test keeps the pump on (real time: the hold runs on the loop)


class EdgeSession(SimulatedTransport):
    """One SSH session to the edge, over the simulated AC5: a pump run needs an armed pump-off."""

    guard_required = True

    def __init__(self, calls: list, device: SimulatedTransport | None = None, fired=()):
        super().__init__()
        if device is not None:  # a later session: the same AC5 behind the same edge
            self.config, self.commands = device.config, device.commands
        self.calls = calls
        self.edge_events = tuple(fired)
        self.arm_result = True
        self.disarm_result = True
        self.arm_gate: asyncio.Event | None = None  # set: arm waits for it
        self.before_ack = lambda: None
        self.armed: tuple[dict, str] | None = None
        self.held: list[dict] = []  # every command the edge was given to hold
        self.lose_on_pump_on = False  # set: the session ends while the pump-on is being written

    async def arm(self, command, request_id):
        self.calls.append(("arm", request_id))
        if self.arm_gate is not None:
            await self.arm_gate.wait()
        if self.arm_result:
            self.armed = (copy.deepcopy(command), request_id)
            self.held.append(copy.deepcopy(command))
        return self.arm_result

    async def disarm(self):
        self.calls.append(("disarm",))
        if self.disarm_result:
            self.armed = None
        return self.disarm_result

    async def ack_events(self):
        self.before_ack()
        self.calls.append(("ack", len(self.edge_events)))
        self.edge_events = ()

    async def send(self, command):
        if command["method"] == "setConfigField" and "O4" in command["params"]:
            self.calls.append(("pump", command["params"]["O4"]["mOnOff"]))
            if self.lose_on_pump_on and command["params"]["O4"]["mOnOff"] == 1:
                self.fire()  # the edge switches the pump off as its session ends
                raise ConnectionError("the session ended during the pump-on write")
        await super().send(command)

    def fire(self) -> str:
        """The session ends: the edge sends the armed pump-off on the radio, exactly as given."""
        self.connected = False
        command, request_id = self.armed
        section, key = command["params"]["keyPath"]
        self.config[section][key] = copy.deepcopy(command["params"][key])
        self.armed = None
        return request_id


class LocalSession(EdgeSession):
    """A transport that owns its radio (local BLE): nothing to arm."""

    guard_required = False


@dataclass
class Edge:
    service: ControlService
    bridge: Bridge
    clock: FakeClock
    db: Database
    calls: list = field(default_factory=list)

    @property
    def session(self) -> EdgeSession:
        return self.bridge.transport

    def manual_right(self) -> int:
        scope = RightScope(device_id=DEVICE, channels=(Channel.PUMP,))
        return self.service.grant(RightKind.MANUAL, scope, operator="alice")

    def pump(self, right: int, request_id: str = "run-1", **extra) -> ActionRequest:
        return ActionRequest(
            request_id=request_id,
            right_number=right,
            channel=Channel.PUMP,
            level=1,
            trigger="test",
            **extra,
        )

    def pump_writes(self) -> list[tuple]:
        return [call for call in self.calls if call[0] == "pump"]

    def sent_pump_offs(self) -> list[dict]:
        return [
            c
            for c in self.session.commands
            if c["method"] == "setConfigField" and c["params"].get("O4", {}).get("mOnOff") == 0
        ]

    def control_events(self, kind: str) -> list[dict]:
        rows = self.db.query(
            "SELECT detail FROM control_events WHERE kind = ? ORDER BY id", (kind,)
        )
        return [json.loads(row["detail"]) for row in rows]

    async def reconnect(self, fired=()) -> EdgeSession:
        """The old session is gone; the server is connected again through a new one."""
        old = self.bridge.transport
        new = EdgeSession(self.calls, device=old, fired=fired)
        old.connected = False
        self.bridge.transport = new
        await new.connect(self.bridge.packet)
        return new


@pytest_asyncio.fixture
async def build(settings, tmp_path):
    made = []

    async def factory(session_type=EdgeSession):
        calls: list = []
        clock = FakeClock()
        first = session_type(calls)
        bridge = Bridge(settings, lambda _: first, clock=clock)
        bridge.request_timeout = 0.2
        bridge.readback_interval = 0.01
        await bridge.start()
        for _ in range(100):
            if bridge.identity:
                break
            await asyncio.sleep(0.01)
        db = Database(tmp_path / f"control-{len(made)}.sqlite3")
        service = ControlService(bridge, db, clock, HOST)
        service.register_host()
        await service.startup()
        made.append(Edge(service, bridge, clock, db, calls))
        return made[-1]

    yield factory
    for edge in made:
        await edge.bridge.stop()
        edge.db.close()


@pytest_asyncio.fixture
async def edge(build):
    return await build()


async def until(condition, limit: float = 2.0) -> None:
    for _ in range(round(limit / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the condition never held")


def without_msg_id(command: dict) -> dict:
    return {key: value for key, value in command.items() if key != "msgId"}


# --- arming, starting, disarming --------------------------------------------------------------


async def test_pump_refused_when_guard_cannot_be_armed(edge):
    edge.session.arm_result = False
    right = edge.manual_right()

    with pytest.raises(Denied) as error:
        await edge.service.irrigate(edge.pump(right), PUMP_SECONDS)

    assert (error.value.code, error.value.reason) == ("edge_guard", "edge_guard_unavailable")
    assert error.value.params == {}
    assert edge.calls == [("arm", "run-1")]  # no pump write
    assert edge.service.receipt("run-1") is None  # no intent
    assert edge.service.irrigating() is False
    edge.session.arm_result = True  # the edge holds it again: the next run starts
    record = await edge.service.irrigate(edge.pump(right, "run-2"), PUMP_SECONDS)
    assert record.state is ActionState.CONFIRMED


async def test_guard_armed_before_on_and_disarmed_after_confirmed_off(edge):
    right = edge.manual_right()

    record = await edge.service.irrigate(edge.pump(right), PUMP_SECONDS)

    assert record.state is ActionState.CONFIRMED
    assert edge.calls == [("arm", "run-1"), ("pump", 1), ("pump", 0), ("disarm",)]
    # the edge held exactly the pump-off the service sends at the end of the run
    (held,) = edge.session.held
    assert without_msg_id(held) == without_msg_id(edge.sent_pump_offs()[-1])
    assert held["method"] == "setConfigField" and held["pid"] == "SYNTHETIC_DEVICE"


async def test_a_session_lost_during_the_pump_on_write_fails_closed(edge):
    """The session ends while the pump-on is still unconfirmed: the edge's armed pump-off goes
    out, the run is not confirmed, and the server, unable to confirm its own off, interlocks."""
    edge.session.lose_on_pump_on = True

    record = await edge.service.irrigate(edge.pump(edge.manual_right()), PUMP_SECONDS)

    assert record.state is ActionState.UNKNOWN and record.error_code == "pump_off_unconfirmed"
    assert edge.service.interlocked() is True
    assert edge.session.config["outlet"]["O4"]["mOnOff"] == 0  # the edge switched it off
    assert edge.session.armed is None  # the armed pump-off was used up by the session's end


async def test_unconfirmed_off_keeps_the_guard_armed(edge):
    edge.session.fail_off = True

    record = await edge.service.irrigate(edge.pump(edge.manual_right()), PUMP_SECONDS)

    assert record.state is ActionState.UNKNOWN and record.error_code == "pump_off_unconfirmed"
    assert edge.service.interlocked() is True
    assert ("disarm",) not in edge.calls
    assert edge.session.armed is not None  # the edge still switches it off if the link ends


async def test_a_later_confirmed_pump_off_drops_the_kept_guard(edge):
    edge.session.fail_off = True
    await edge.service.irrigate(edge.pump(edge.manual_right()), PUMP_SECONDS)
    edge.session.fail_off = False

    assert await edge.service.pump_off() is True

    assert edge.calls[-1] == ("disarm",) and edge.session.armed is None


async def test_local_transport_runs_without_arming(build):
    edge = await build(LocalSession)

    record = await edge.service.irrigate(edge.pump(edge.manual_right()), PUMP_SECONDS)

    assert record.state is ActionState.CONFIRMED
    assert edge.calls == [("pump", 1), ("pump", 0)]


async def test_a_second_irrigation_cannot_take_over_the_guard_of_the_first(edge):
    right = edge.manual_right()
    edge.session.arm_gate = asyncio.Event()
    first = asyncio.create_task(edge.service.irrigate(edge.pump(right), PUMP_SECONDS))
    await until(lambda: edge.calls == [("arm", "run-1")])

    with pytest.raises(Denied) as error:
        await edge.service.irrigate(edge.pump(right, "run-2"), PUMP_SECONDS)

    assert error.value.reason == "irrigation_running"
    edge.session.arm_gate.set()
    assert (await first).state is ActionState.CONFIRMED
    assert edge.calls == [("arm", "run-1"), ("pump", 1), ("pump", 0), ("disarm",)]


async def test_a_pump_off_while_the_edge_arms_voids_the_run_and_disarms(edge):
    right = edge.manual_right()
    edge.session.arm_gate = asyncio.Event()
    first = asyncio.create_task(edge.service.irrigate(edge.pump(right), PUMP_SECONDS))
    await until(lambda: edge.calls == [("arm", "run-1")])

    off = edge.pump(right, "off").model_copy(update={"level": 0})
    assert (await edge.service.submit(off)).state is ActionState.CONFIRMED
    edge.session.arm_gate.set()
    record = await first

    assert (record.state, record.error_code) == (ActionState.VOID, "void_cycle_ended")
    assert record.error_params == {"end_code": "pump_off_command"}
    assert edge.calls == [("arm", "run-1"), ("pump", 0), ("disarm",)]
    assert edge.session.armed is None and edge.service.irrigating() is False


async def test_a_session_lost_between_arm_and_start_refuses_the_run(edge):
    holding, release = asyncio.Event(), asyncio.Event()

    async def hold_the_gate():
        async with edge.service.gate.acquire(NORMAL):
            holding.set()
            await release.wait()

    holder = asyncio.create_task(hold_the_gate())
    await holding.wait()
    run = asyncio.create_task(edge.service.irrigate(edge.pump(edge.manual_right()), 1))
    await until(lambda: edge.service.receipt("run-1") is not None)  # armed, waiting to start
    await edge.reconnect()  # the session the guard lives on is gone
    release.set()

    with pytest.raises(Denied) as error:
        await run
    await holder

    assert error.value.code == "edge_guard"
    assert edge.service.receipt("run-1").state is ActionState.VOID
    assert edge.pump_writes() == []


# --- what the edge reports ----------------------------------------------------------------------


async def test_edge_event_becomes_control_event_and_is_taken_once(edge):
    fired = {"at": edge.clock.now() - 30, "request_id": "run-0", "sent": True, "error": None}
    session = await edge.reconnect(fired=[fired])
    recorded_at_ack: list[int] = []
    session.before_ack = lambda: recorded_at_ack.append(len(edge.control_events("edge_pump_off")))
    edge.clock.advance(2)

    taken = await edge.service.take_edge_events()

    expected = {**fired, "received_at": edge.clock.now(), "after_confirmed_off": False}
    assert taken == (expected,)
    assert edge.control_events("edge_pump_off") == [expected]
    assert recorded_at_ack == [1] and edge.calls[-1] == ("ack", 1)  # acknowledged once recorded
    assert await edge.service.take_edge_events() == ()
    # power was lost before the edge forgot it: the next session reports it again, with a new one
    later = {"at": edge.clock.now() - 5, "request_id": "run-9", "sent": False, "error": "Timeout"}
    await edge.reconnect(fired=[fired, later])

    taken = await edge.service.take_edge_events()

    assert [event["request_id"] for event in taken] == ["run-9"]
    assert [e["request_id"] for e in edge.control_events("edge_pump_off")] == ["run-0", "run-9"]
    assert edge.calls[-1] == ("ack", 2)


async def test_an_unreadable_report_is_recorded_once_as_given(edge):
    torn = {"at": None, "request_id": None, "sent": None, "error": 'Unreadable: {"at": 17'}
    odd = {"at": True, "request_id": 7, "sent": "yes", "error": ["x"]}  # never trusted as typed
    await edge.reconnect(fired=[torn, odd])

    taken = await edge.service.take_edge_events()
    await edge.reconnect(fired=[torn, odd])
    again = await edge.service.take_edge_events()

    received = edge.clock.now()
    assert taken == (
        {**torn, "received_at": received, "after_confirmed_off": False},
        {
            "at": None,
            "request_id": None,
            "sent": None,
            "error": "['x']",
            "received_at": received,
            "after_confirmed_off": False,
        },
    )
    assert again == () and len(edge.control_events("edge_pump_off")) == 2


# --- the records a report changes (the runtime's auto step) -------------------------------------


class Records:
    """A stage running on the guarded device, with its workflow, archive and the auto step."""

    def __init__(self, edge: Edge, tmp_path):
        self.edge = edge
        self.dbs = (Database(tmp_path / "workflow.db"), Database(tmp_path / "archive.db"))
        self.workflow = WorkflowService(
            self.dbs[0], edge.clock, edge.service, check_treatments=False
        )
        self.archive = Archive(self.dbs[1], tmp_path / "archive", edge.clock)
        self.runtime = self.restart()
        self.due = edge.clock.now()

    def restart(self) -> SimpleNamespace:
        """A new runtime over the same databases and device: whatever it held in memory is gone."""
        self.runtime = SimpleNamespace(
            workflow=self.workflow,
            control=self.edge.service,
            clock=self.edge.clock,
            archive=self.archive,
            settings=self.edge.bridge.settings,
            _alert=lambda *args, **kwargs: True,
            resolve_alert=lambda *args, **kwargs: True,
        )
        return self.runtime

    @property
    def op(self) -> Actor:
        return Actor(kind="operator", id="op-1", reauth_at=self.edge.clock.now())

    async def start(self) -> int:
        flow = self.workflow
        project = flow.create_project("lettuce light series", self.op)
        protocol = make_protocol(project_id=project)
        flow.save_protocol(protocol, self.op)
        round_id = flow.create_round(project, protocol.id, self.op)
        water = ManualTask(id="water", kind="irrigation", at="09:00", seconds=1)
        sheet = make_run_sheet(
            id=f"sheet-{STAGE}",
            project_id=project,
            experiment_id=EXPERIMENT,
            stage_id=STAGE,
            manual_tasks=(water,),
        )
        findings = flow.submit_run_sheet(round_id, sheet, self.op)
        assert not [finding for finding in findings if finding.blocking], findings
        flow.approve(STAGE, self.op)
        await flow.start_stage(STAGE, self.op)
        return flow.stage(STAGE).right_number

    def planned(self, right: int) -> ActionRequest:
        return ActionRequest(
            request_id=planned_request_id(STAGE, "water", self.due, 1),
            right_number=right,
            channel=Channel.PUMP,
            level=1,
            trigger="planned irrigation water",
            experiment_id=EXPERIMENT,
            stage_id=STAGE,
            operator="alice",
        )

    def record_run(self, action: ActionRecord) -> TaskRecord:
        """The task record the planned-irrigation route writes once the run has ended."""
        now = self.edge.clock.now()
        record = TaskRecord(
            id=new_id("taskrec"),
            experiment_id=EXPERIMENT,
            stage_id=STAGE,
            task_id="water",
            kind="irrigation",
            due_at=self.due,
            operator="alice",
            recorded_at=now,
            done_at=min(now, action.sent_at or now),
            irrigation_request_id=action.request_id,
            **ran(action),
        )
        self.archive.add_task_record(record)
        return record

    def task_records(self) -> list[TaskRecord]:
        return list(self.archive.task_records(EXPERIMENT))

    def interventions(self) -> list[dict]:
        return list(self.workflow.interventions(EXPERIMENT))

    def edge_interventions(self) -> list[dict]:
        return [row for row in self.interventions() if row["kind"] == "edge_pump_off"]

    def corrections(self) -> list[TaskRecord]:
        return [r for r in self.task_records() if r.ended_early_code == "edge_pump_off"]

    async def ticks(self, seconds: float, step: float = 10.0) -> None:
        for _ in range(round(seconds / step)):
            self.edge.clock.advance(step)
            await auto_step(self.runtime)

    def close(self) -> None:
        for db in self.dbs:
            db.close()


@pytest.fixture
def records(edge, tmp_path):
    made = Records(edge, tmp_path)
    yield made
    made.close()


async def cut_off_mid_run(edge, records, ahead: float = 0.0, taken_by=None):
    """A planned run whose SSH session drops 0.4 s in and is back 0.3 s later. The old session's
    armed pump-off switches the pump off; the server times on and switches it off once more.
    ``ahead``: how far the edge's clock is ahead of the server's. ``taken_by(edge)`` takes the
    report while the run is still being timed (default: the runtime's auto step).
    Returns the run's receipt, the report and when the pump was switched on."""
    right = await records.start()
    # Drop the session only once the pump is confirmed on and being timed. Waiting for the
    # pump-on to be *sent* races its readback: Python 3.11's wait_for yields even on a reply
    # that is already there, so a slow runner could drop the session mid-write (see below).
    holding = asyncio.Event()
    hold = edge.service._hold

    async def timed(cycle, seconds):
        holding.set()
        return await hold(cycle, seconds)

    edge.service._hold = timed  # this test's service only
    run = asyncio.create_task(edge.service.irrigate(records.planned(right), HOLD, planned=True))
    await asyncio.wait_for(holding.wait(), timeout=2.0)
    sent_at = edge.service.receipt(records.planned(right).request_id).sent_at
    edge.clock.advance(0.4)
    request_id = edge.session.fire()  # the session drops: the edge switches the pump off
    fired = {"at": edge.clock.now() + ahead, "request_id": request_id, "sent": True, "error": None}
    edge.clock.advance(0.3)
    await edge.reconnect(fired=[fired])
    if taken_by is None:
        await auto_step(records.runtime)  # the run is still being timed: its record comes later
    else:
        await taken_by(edge)
    action = await run
    assert action.state is ActionState.CONFIRMED and edge.service.interlocked() is False
    assert edge.pump_writes() == [("pump", 1), ("pump", 0)]  # the server's own off, once more
    return action, fired, sent_at


async def test_edge_cut_off_mid_run_corrects_the_task_record(edge, records):
    """Review focus 3: the SSH session drops mid-run and is back a few seconds later. The result
    is a corrected partial task record, and no interlock."""
    action, fired, sent_at = await cut_off_mid_run(edge, records)
    first = records.record_run(action)
    assert first.outcome == "done"
    await auto_step(records.runtime)

    latest = records.task_records()[-1]
    assert latest.id != first.id and latest.outcome == "partial"
    assert latest.ended_early_code == "edge_pump_off" and latest.ended_early
    assert latest.ended_early_params == {"off_at": fired["at"]}  # when the edge switched it off
    assert latest.irrigation_request_id == action.request_id and latest.done_at == first.done_at
    assert latest.ran_seconds == pytest.approx(fired["at"] - sent_at)
    (intervention,) = records.edge_interventions()
    assert intervention["operator"] is None and intervention["stage_id"] == STAGE
    assert (intervention["request_id"], intervention["off_at"]) == (action.request_id, fired["at"])
    assert (intervention["sent"], intervention["error"]) == (True, None)
    await auto_step(records.runtime)  # taken once: nothing more is appended
    assert len(records.task_records()) == 2


async def test_a_restart_before_the_report_is_applied_still_applies_it_once(edge, records):
    """The report was taken (recorded, acknowledged) and the process stopped before the stage and
    task records followed; the run's record is written more than a minute later."""

    async def taken_by_a_runtime_that_then_stops(edge):
        assert len(await edge.service.take_edge_events()) == 1

    action, fired, _ = await cut_off_mid_run(
        edge, records, taken_by=taken_by_a_runtime_that_then_stops
    )
    records.restart()
    await records.ticks(90)
    records.record_run(action)
    await records.ticks(20)

    (correction,) = records.corrections()
    assert correction.ended_early_params == {"off_at": fired["at"]}
    assert [row["request_id"] for row in records.edge_interventions()] == [action.request_id]


async def test_a_record_written_five_minutes_after_the_report_is_corrected_once(edge, records):
    action, _, _ = await cut_off_mid_run(edge, records)
    await records.ticks(300)  # the run's record is late (a retry after a lost answer, say)
    first = records.record_run(action)
    await records.ticks(30)

    assert [r.id for r in records.task_records()][0] == first.id
    assert len(records.corrections()) == 1 and len(records.task_records()) == 2
    assert len(records.edge_interventions()) == 1


async def test_a_second_replay_adds_nothing(edge, records):
    action, _, _ = await cut_off_mid_run(edge, records)
    records.record_run(action)
    await records.ticks(10)
    assert len(records.corrections()) == 1

    records.restart()  # the new runtime replays the recorded report
    await records.ticks(20)
    records.restart()
    await records.ticks(20)

    assert len(records.corrections()) == 1 and len(records.task_records()) == 2
    assert len(records.edge_interventions()) == 1


async def test_the_edge_off_time_is_kept_when_its_clock_cannot_time_the_run(edge, records):
    action, fired, _ = await cut_off_mid_run(
        edge, records, ahead=3600.0
    )  # edge clock an hour ahead
    first = records.record_run(action)
    await auto_step(records.runtime)

    (correction,) = records.corrections()
    assert correction.ran_seconds == first.ran_seconds  # the server's own timing stays
    assert correction.ended_early_params == {"off_at": fired["at"]}


async def test_a_pump_off_sent_after_the_confirmed_off_corrects_nothing(edge, records):
    right = await records.start()
    edge.session.disarm_result = False  # the session ends before the edge drops the command

    action = await edge.service.irrigate(records.planned(right), PUMP_SECONDS, planned=True)
    records.record_run(action)
    request_id = edge.session.fire()  # the edge sends it anyway: the pump was already off
    fired = {"at": edge.clock.now(), "request_id": request_id, "sent": True, "error": None}
    await edge.reconnect(fired=[fired])
    await auto_step(records.runtime)

    (event,) = edge.control_events("edge_pump_off")
    assert event["after_confirmed_off"] is True
    assert [r.outcome for r in records.task_records()] == ["done"]
    assert not [r for r in records.interventions() if r["kind"] == "edge_pump_off"]


async def test_a_correction_whose_write_failed_is_tried_again(edge, records, monkeypatch):
    action, _, _ = await cut_off_mid_run(edge, records)
    records.record_run(action)
    add, failed = records.archive.add_task_record, []

    def failing_once(record):
        if not failed:
            failed.append(record)
            raise OSError("disk full")
        return add(record)

    monkeypatch.setattr(records.archive, "add_task_record", failing_once)
    await auto_step(records.runtime)
    assert failed and records.corrections() == []

    await records.ticks(20)

    assert len(records.corrections()) == 1


async def test_a_replay_whose_ledger_read_failed_is_tried_again(edge, records, monkeypatch):
    async def taken_by_a_runtime_that_then_stops(edge):
        assert len(await edge.service.take_edge_events()) == 1

    action, _, _ = await cut_off_mid_run(edge, records, taken_by=taken_by_a_runtime_that_then_stops)
    records.record_run(action)
    records.restart()
    read, calls = edge.service.recorded_edge_events, []

    def unreadable_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the control ledger is locked")
        return read()

    monkeypatch.setattr(edge.service, "recorded_edge_events", unreadable_once)
    with pytest.raises(RuntimeError):
        await auto_step(records.runtime)

    await records.ticks(20)

    assert len(calls) == 2 and len(records.corrections()) == 1


async def test_an_edge_pump_off_clearly_after_the_confirmed_off_corrects_nothing(
    edge, records, caplog
):
    """The guard's drop looked done to the server, yet the edge sent its pump-off when the
    session ended, 30 s after the run was confirmed off: the run was a full one."""
    right = await records.start()
    action = await edge.service.irrigate(records.planned(right), PUMP_SECONDS, planned=True)
    records.record_run(action)
    edge.clock.advance(30)
    fired = {"at": edge.clock.now(), "request_id": action.request_id, "sent": True, "error": None}
    await edge.reconnect(fired=[fired])

    await auto_step(records.runtime)
    await records.ticks(20)

    assert action.state is ActionState.CONFIRMED and fired["at"] > action.confirmed_at + 2
    assert [r.outcome for r in records.task_records()] == ["done"]
    # a correction left out is said once, with both clocks' times, for whoever audits it
    (skipped,) = [
        r for r in caplog.records if r.levelname == "WARNING" and "no correction" in r.message
    ]
    assert str(fired["at"]) in skipped.message and str(action.confirmed_at) in skipped.message


async def test_reports_with_no_run_behind_them_stay_control_events(edge, records, caplog):
    right = await records.start()
    edge.session.arm_result = False
    with pytest.raises(Denied):
        await edge.service.irrigate(records.planned(right), PUMP_SECONDS, planned=True)
    now = edge.clock.now()
    fired = [
        {"at": now, "request_id": records.planned(right).request_id, "sent": True, "error": None},
        {"at": now, "request_id": "never-ran", "sent": True, "error": None},
        {"at": None, "request_id": None, "sent": None, "error": "Unreadable: {"},
    ]
    await edge.reconnect(fired=fired)

    with caplog.at_level(logging.WARNING):
        await auto_step(records.runtime)

    assert len(edge.control_events("edge_pump_off")) == 3
    assert records.task_records() == []
    assert not [r for r in records.interventions() if r["kind"] == "edge_pump_off"]
    assert sum("edge pump-off" in message for message in caplog.messages) == 3
