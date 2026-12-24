"""An operator's pump-off holds against an automatic irrigation that is due and has not started its
pump, accepted by the control service or not. One due later still runs, and one that the system's
own pump-off or a protection write voided is tried again.
"""

import asyncio

import pytest
import pytest_asyncio
from auto_irrigation_support import DUE, STAGE, STARTED, automatic, rig_factory, until

from growbridge.archive.models import Channel
from growbridge.auto_irrigation import AUTO_OPERATOR, STOPPED_BY_PUMP_OFF, WINDOW_PASSED
from growbridge.control import refusals
from growbridge.control.priority_gate import NORMAL
from growbridge.executor.freshness import AUTO_CHECK_SECONDS
from growbridge.irrigation_run import planned_request_id, run_planned_irrigation
from growbridge.planning.manual_tasks import ON_TIME_SECONDS, occurrences
from growbridge.ports import ActionRequest, Denied, PumpOffRequest
from growbridge.sim.fixtures import make_safety

FIRST = planned_request_id(STAGE, "water", DUE, 1)
WAITING = ["arming", "arm-refused", "gate"]


@pytest_asyncio.fixture
async def rig(tmp_path):
    async with rig_factory(tmp_path) as build:
        yield await build()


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
    if where == "gate":
        await until(lambda: rig.control.receipt(FIRST) is not None)
    else:
        await asyncio.wait_for(begun.wait(), 3)
    return go


async def refused_arm(rig, monkeypatch) -> None:
    """The occurrence is due, and its first run was refused because the edge took no guard."""

    async def arm(request_id, device_id):
        raise refusals.edge_guard_unavailable()

    with monkeypatch.context() as patch:
        patch.setattr(rig.control.guard, "arm", arm)
        await rig.at(DUE)
    assert rig.records() == [] and rig.control.receipt(FIRST) is None


async def link_back(rig) -> None:
    rig.sim.restore()
    async with asyncio.timeout(10):
        while not (rig.bridge.connected and rig.control.pump_reading().mono):
            await asyncio.sleep(0.01)


async def restart_running(rig) -> None:
    """A new process, and the stage runs again: a new attempt could water."""
    await rig.restart()
    await rig.workflow.on_restart()
    await rig.workflow.try_exit_recovery(STAGE)
    await rig.workflow.resume_stage(STAGE, rig.op)


async def long_after(rig) -> None:
    """The checks go on well past the next one, and past the window."""
    await rig.tick(5 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS / 2)
    await rig.tick(ON_TIME_SECONDS + 600, step=60)


def assert_stopped_at_once(rig) -> None:
    """The pump never went on, and the record was written at once, not after the window."""
    assert 1 not in rig.pump_writes()
    (record,) = rig.records()
    assert (record.outcome, record.not_run_reason) == ("not_run", STOPPED_BY_PUMP_OFF)
    assert record.operator == AUTO_OPERATOR and record.irrigation_request_id is None
    assert record.recorded_at < DUE + 2 * AUTO_CHECK_SECONDS
    assert rig.missed() == []  # a person chose it: no alert


# --- pressed while an accepted run waits ---------------------------------------------------------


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

    assert_stopped_at_once(rig)


@pytest.mark.parametrize("where", WAITING)
async def test_one_pressed_without_a_link_holds_once_the_link_is_back(rig, monkeypatch, where):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, where)
    rig.sim.drop(refuse_connect=True)

    with pytest.raises(Denied) as error:
        await rig.control.operator_pump_off(press())
    await link_back(rig)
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

    await restart_running(rig)
    await long_after(rig)

    assert 1 not in rig.pump_writes()
    assert [record.not_run_reason for record in rig.records()] == [STOPPED_BY_PUMP_OFF]


@pytest.mark.parametrize("where", WAITING)
async def test_a_pressed_pump_off_holds_after_a_crash(rig, monkeypatch, where):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, where)
    off = asyncio.create_task(rig.control.operator_pump_off(press()))
    await until(lambda: rig.control.receipt("off-1") is not None)
    go.set()
    await off
    await rig.idle()
    monkeypatch.undo()
    assert rig.pump_writes() == [0] and rig.records() == []  # the process ends here

    await rig.restart(crash=True)
    await rig.workflow.on_restart()
    await rig.workflow.try_exit_recovery(STAGE)

    assert rig.control.interlocked()
    with pytest.raises(Denied):
        await rig.workflow.resume_stage(STAGE, rig.op)
    await rig.tick(2 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS / 2)
    assert rig.pump_writes() == [0]  # still due, and nothing waters
    assert await rig.control.pump_off() is True  # what the executor's first tick does
    assert not rig.control.interlocked() and rig.pump_writes() == [0, 0]
    await rig.workflow.try_exit_recovery(STAGE)
    await rig.workflow.resume_stage(STAGE, rig.op)
    assert rig.clock.now() < DUE + ON_TIME_SECONDS  # a new attempt could water

    await long_after(rig)

    assert rig.pump_writes() == [0, 0]
    assert [record.not_run_reason for record in rig.records()] == [STOPPED_BY_PUMP_OFF]


# --- the process dies while the pump runs --------------------------------------------------------


async def test_a_watering_cut_off_by_a_crash_is_not_run_a_second_time(rig):
    await rig.running(automatic())
    release = rig.hold_pump()  # the old process never gets to its pump-off
    await rig.at_step(DUE)
    await until(lambda: rig.pump_writes() == [1] and rig.control.irrigating())
    old, old_auto = rig.control, rig.auto

    await rig.restart(crash=True)
    await rig.workflow.on_restart()
    await rig.workflow.try_exit_recovery(STAGE)

    assert rig.control.interlocked()
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 1  # still on
    with pytest.raises(Denied):
        await rig.workflow.resume_stage(STAGE, rig.op)
    assert await rig.control.pump_off() is True  # what the executor's first tick does
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0 and rig.pump_writes() == [1, 0]
    assert not rig.control.interlocked()
    await rig.workflow.try_exit_recovery(STAGE)
    await rig.workflow.resume_stage(STAGE, rig.op)
    assert rig.clock.now() < DUE + ON_TIME_SECONDS  # a new attempt could water

    await long_after(rig)

    assert rig.pump_writes() == [1, 0]
    (record,) = rig.records()
    assert record.irrigation_request_id == FIRST and record.outcome != "not_run"
    release.set()  # only now may the old process's task end
    await until(lambda: not old.irrigating() and not old_auto.running())


# --- pressed while the occurrence is due and no run of it is accepted ----------------------------


async def test_one_pressed_while_the_device_is_read_starts_no_run(rig, monkeypatch):
    await rig.running(automatic())
    read = rig.control.read_state

    async def read_and_press():
        state = await read()
        await rig.control.operator_pump_off(press())
        return state

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "read_state", read_and_press)
        await rig.at(DUE)
    await long_after(rig)

    assert rig.pump_writes() == [0]
    assert_stopped_at_once(rig)


async def test_one_pressed_just_before_the_run_begins_starts_no_run(rig):
    await rig.running(automatic())
    start = rig.auto._start

    def start_after_a_press(*args):
        rig.off = asyncio.create_task(rig.control.operator_pump_off(press()))  # runs first
        start(*args)

    rig.auto._start = start_after_a_press
    await rig.at(DUE)
    await rig.off
    await long_after(rig)

    assert rig.pump_writes() == [0]
    assert_stopped_at_once(rig)


async def test_one_pressed_between_two_checks_holds(rig, monkeypatch):
    await rig.running(automatic())
    await refused_arm(rig, monkeypatch)

    await rig.control.operator_pump_off(press())
    await long_after(rig)

    assert rig.pump_writes() == [0]
    assert_stopped_at_once(rig)


async def test_one_pressed_after_the_interlock_voided_the_run_holds(rig, monkeypatch):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, "gate")
    assert await rig.control.pump_off("interlock") is True
    go.set()
    await rig.idle()
    assert rig.control.receipt(FIRST).state.value == "void"

    await rig.control.operator_pump_off(press())
    await long_after(rig)

    assert_stopped_at_once(rig)


async def test_one_pressed_without_a_link_and_a_run_holds_once_the_link_is_back(rig):
    await rig.running(automatic())
    await rig.at(DUE - 1)
    rig.sim.drop(refuse_connect=True)
    await until(lambda: not rig.bridge.connected)
    rig.clock.advance(1)
    await rig.step_once()  # due, and only waiting for the link
    assert not rig.auto.running() and rig.records() == []

    with pytest.raises(Denied) as error:
        await rig.control.operator_pump_off(press())
    await link_back(rig)
    await long_after(rig)

    assert error.value.reason == "no_live_link"
    assert rig.pump_writes() == []
    assert_stopped_at_once(rig)


async def test_one_pressed_between_two_checks_holds_across_a_restart(rig, monkeypatch):
    await rig.running(automatic())
    await refused_arm(rig, monkeypatch)
    await rig.control.operator_pump_off(press())
    assert rig.records() == []  # the process ends before the next step

    await restart_running(rig)
    await long_after(rig)

    assert rig.pump_writes() == [0]
    assert_stopped_at_once(rig)


# --- the window passes while the device is read --------------------------------------------------


@pytest.mark.parametrize("refused_before", [False, True])
@pytest.mark.parametrize("pressed", [True, False])
async def test_nothing_starts_once_the_window_passed_during_the_device_read(
    rig, monkeypatch, pressed, refused_before
):
    await rig.running(automatic())
    if refused_before:
        await refused_arm(rig, monkeypatch)
    read = rig.control.read_state

    async def slow_read():
        state = await read()
        rig.clock.advance(2)  # the window ends meanwhile
        if pressed:
            await rig.control.operator_pump_off(press())
        return state

    with monkeypatch.context() as patch:
        patch.setattr(rig.control, "read_state", slow_read)
        await rig.at(DUE + ON_TIME_SECONDS - 1)
    await long_after(rig)

    assert rig.pump_writes() == ([0] if pressed else [])
    (record,) = rig.records()
    unpressed = "edge_guard_unavailable" if refused_before else WINDOW_PASSED
    assert record.outcome == "not_run"
    assert record.not_run_reason == (STOPPED_BY_PUMP_OFF if pressed else unpressed)
    assert len(rig.missed()) == (0 if pressed else 1)  # a press is a person's choice


async def test_a_run_may_still_start_at_the_very_end_of_the_window(rig):
    await rig.running(automatic())
    await rig.at(DUE + ON_TIME_SECONDS)
    await long_after(rig)

    assert rig.pump_writes() == [1, 0]
    assert [record.outcome for record in rig.records()] == ["done"]


# --- what it does not stop -----------------------------------------------------------------------


async def test_one_pressed_before_the_due_time_changes_nothing(rig):
    await rig.running(automatic())
    await rig.at(DUE - 1)
    await rig.control.operator_pump_off(press())

    await rig.tick(2 * AUTO_CHECK_SECONDS, step=1)

    assert rig.pump_writes() == [0, 1, 0]
    assert [record.outcome for record in rig.records()] == ["done"]


async def test_an_irrigation_due_after_the_press_still_runs(rig, monkeypatch):
    await rig.running(automatic(), automatic("later", at="09:00"))
    await refused_arm(rig, monkeypatch)
    await rig.control.operator_pump_off(press())

    await long_after(rig)

    outcomes = sorted((record.task_id, record.outcome) for record in rig.records())
    assert outcomes == [("later", "done"), ("water", "not_run")]
    assert rig.pump_writes() == [0, 1, 0]


async def test_one_pressed_after_the_window_does_not_explain_an_irrigation_nobody_followed(rig):
    await rig.running(automatic())
    rig.clock.advance(DUE + ON_TIME_SECONDS + 60 - rig.clock.now())  # nothing ran until now
    await rig.refresh()
    await rig.control.operator_pump_off(press())

    await rig.tick(3)

    assert rig.records() == [] and rig.pump_writes() == [0]


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
async def test_a_run_the_systems_own_pump_off_voided_is_tried_again(rig, monkeypatch, trigger):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, "gate")

    assert await rig.control.pump_off(trigger) is True
    go.set()
    await rig.idle()
    await rig.tick(2 * AUTO_CHECK_SECONDS, step=AUTO_CHECK_SECONDS)

    assert rig.control.receipt(FIRST).state.value == "void"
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


async def test_a_pump_off_nobody_pressed_stops_the_run_and_raises_the_alert(rig, monkeypatch):
    await rig.running(automatic())
    go = await start_waiting_run(rig, monkeypatch, "gate")
    stage = rig.workflow.active_stage()
    request = ActionRequest(
        request_id="stage-off",
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=0,
        trigger="rule:pump",
        experiment_id=stage.experiment_id,
        stage_id=STAGE,
    )
    off = asyncio.create_task(rig.control.submit(request))
    await until(lambda: rig.control.receipt("stage-off") is not None)
    go.set()
    await off
    await rig.idle()
    await long_after(rig)

    assert 1 not in rig.pump_writes()
    assert [record.not_run_reason for record in rig.records()] == [STOPPED_BY_PUMP_OFF]
    (missed,) = rig.missed()  # no person chose it
    assert missed[-1]["not_run_reason"] == STOPPED_BY_PUMP_OFF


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
