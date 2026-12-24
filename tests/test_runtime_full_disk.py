"""The real runtime while its disk is full: the pump goes off and protection acts, whatever the
other databases on the same disk do; and what a start does after a power cut."""

import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, World, local
from full_disk_support import FULL, HOW, Faulty, break_db

from growbridge.archive.clock import SystemClock
from growbridge.archive.models import ActionState, CareRule, Channel, SamplingPlan, TimedAction
from growbridge.config import Settings
from growbridge.control.late_space import RESERVED_BYTES, SIMULATED_BYTES
from growbridge.ports import Actor, Denied
from growbridge.runtime import build_runtime
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.workbench.auth import Entry
from growbridge.workflow.operator_pump_off import OperatorPumpOff
from growbridge.workflow.states import StageState

KIND = "ledger_unwritable"
WINDOW = 300.0
LONG = {
    "duration_seconds": 2 * 86400,
    "sampling": SamplingPlan(interval_seconds=WINDOW, max_gap_seconds=900),
    "max_wait_seconds": 3600,
}


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    instance = await world.boot(channels={})
    fan = TimedAction(id="care-fan-on", channel=Channel.FAN, at="06:00", level=1)
    care = CareRule(id="care-fan", channel=Channel.FAN, schedule=(fan,))
    await world.approved_stage(instance, care_rules=(care,), **LONG)
    await world.beat(instance)
    await world.beat(instance)
    return instance


def pump_on(world):
    world.sim.external_change("outlet", "O4", mOnOff=1)


def pump_is_on(world) -> bool:
    return world.sim.config["outlet"]["O4"]["mOnOff"] == 1


def pump_offs(world) -> int:
    """How many pump-off commands the simulated device received."""
    return sum("O4" in str(c) for c in world.sim.commands if c["method"] == "setConfigField")


def state(runtime) -> StageState:
    return runtime.workflow.stage(STAGE).state


def kinds(runtime) -> list[str]:
    return [alert.kind for alert in runtime.book.open()]


# --- every database is on the full disk ----------------------------------------------------------


@pytest.mark.parametrize("spare_too", [False, True])
async def test_with_every_database_full_the_pump_goes_off_and_the_tick_goes_on(
    world, runtime, spare_too
):
    faults = [Faulty(db, FULL) for db in runtime.databases]
    if spare_too:
        faults.append(Faulty(runtime.control.ledger.spare.db, FULL))
    pump_on(world)
    before, beat = pump_offs(world), runtime.executor.heartbeat()

    await world.beat(runtime)

    assert not pump_is_on(world) and pump_offs(world) == before + 1
    assert runtime.executor.heartbeat() > beat  # the watchdog's alert failed; the tick went on
    checked = runtime.last_health
    await world.beat(runtime)
    assert runtime.last_health is not checked  # so did the later steps
    assert runtime.control.ledger.unwritable == "full"
    for fault in faults:
        fault.stop()
    await world.beat(runtime, 10.0)
    assert runtime.control.ledger.unwritable is None
    assert runtime.failing == set() and state(runtime) is StageState.RUNNING


async def test_with_every_database_full_the_interlock_and_protection_act(world, runtime):
    world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off
    await world.beat(runtime, 5.0)
    runtime.control._set_interlock("irrigation-0")
    for db in runtime.databases:
        Faulty(db, FULL)
    pump_on(world)
    before = pump_offs(world)

    for _ in range(9):
        await world.beat(runtime, 5.0)

    assert not pump_is_on(world) and pump_offs(world) > before
    assert world.sim.config["device"]["light"]["mOnOff"] == 0
    assert runtime.control.interlocked()  # its end could not be stored


# --- the alert -----------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["full", "readonly", "io"])
async def test_the_alert_opens_at_the_next_tick_and_closes_once_a_write_worked(world, runtime, how):
    mend = break_db(runtime.control.db, how)
    pump_on(world)
    await world.beat(runtime)
    await world.beat(runtime)

    [alert] = [a for a in runtime.book.open() if a.kind == KIND]
    assert (alert.severity, alert.params, alert.count) == ("critical", {"cause": how}, 1)
    assert not pump_is_on(world) and "database_locked" not in kinds(runtime)
    mend()
    await world.beat(runtime, 10.0)
    assert KIND not in kinds(runtime) and runtime.failing == set()


async def test_an_alert_that_could_not_be_stored_is_tried_again(world, runtime):
    faults = [Faulty(runtime.control.db, FULL), Faulty(runtime.book.db, FULL)]
    pump_on(world)
    await world.beat(runtime)
    await world.beat(runtime)
    assert KIND not in kinds(runtime) and not pump_is_on(world)

    faults[1].stop()
    await world.beat(runtime)

    assert KIND in kinds(runtime)


# --- the write rights ----------------------------------------------------------------------------


@pytest.mark.parametrize("how", HOW)
async def test_no_write_right_is_taken_or_given_while_the_ledger_is_broken(world, runtime, how):
    before = runtime.workflow.stage(STAGE)
    rows = "SELECT number, revoked_at FROM control_rights ORDER BY number"
    rights = [tuple(row) for row in runtime.control.db.query(rows)]
    mend = break_db(runtime.control.db, how)

    for _ in range(4):
        await world.beat(runtime)

    after = runtime.workflow.stage(STAGE)
    assert (after.right_number, after.care_right) == (before.right_number, before.care_right)
    if how == "damaged":  # each executor step fails, and is told, where the safety rules are read
        assert after.state is StageState.RUNNING and "executor" in runtime.failing
        assert "right_lost" not in [row["event"] for row in runtime.workflow.history(STAGE)]
        return
    mend()
    assert [tuple(row) for row in runtime.control.db.query(rows)] == rights
    await world.beat(runtime, 10.0)
    assert state(runtime) is StageState.RUNNING


# --- a power cut ---------------------------------------------------------------------------------


async def power_cut(world, runtime) -> None:
    """The process is gone, without a stop; the link with it."""
    await runtime.background.close()
    await runtime.backups.close()
    await runtime.bridge.stop()
    runtime.stopped = True
    for db in runtime.databases:
        db.close()


@pytest.mark.parametrize("link_late", [False, True])
async def test_a_stage_resumes_by_itself_after_a_power_cut(world, runtime, monkeypatch, link_late):
    assert state(runtime) is StageState.RUNNING
    await power_cut(world, runtime)
    before = pump_offs(world)

    second = await world.boot(channels={})
    assert second.control.interlocked()
    if link_late:  # the controller comes back later than the server
        with monkeypatch.context() as patch:
            patch.setattr(type(second.bridge), "connected", property(lambda _bridge: False))
            for _ in range(3):
                world.clock.advance(1.0)
                await second.tick()
        assert second.control.interlocked() and pump_offs(world) == before
    await world.beat(second)

    assert pump_offs(world) == before + 1  # switched off once more, and confirmed
    assert not second.control.interlocked()
    assert state(second) is StageState.PAUSED
    for _ in range(34):
        await world.beat(second, 10.0)
    assert state(second) is StageState.RUNNING
    events = [row["event"] for row in second.workflow.history(STAGE)]
    assert events[-3:] == ["restart", "recovery_exit", "auto_resume"]
    assert pump_offs(world) == before + 1


async def test_a_proper_stop_switches_no_pump_at_the_next_start(world, runtime):
    before = pump_offs(world)
    await runtime.stop()

    second = await world.boot(channels={})
    await world.beat(second)

    assert not second.control.interlocked() and pump_offs(world) == before


# --- the reserved room ---------------------------------------------------------------------------


@pytest.mark.parametrize("clock", [None, SystemClock(), FakeClock()])
async def test_only_a_simulated_clock_reserves_little(tmp_path, clock):
    settings = Settings(device="SIMULATED", token="x" * 32, data_dir=tmp_path / "data")
    runtime = build_runtime(settings, lambda _: SimulatedTransport(), clock, channels={})
    try:
        spare = runtime.control.ledger.spare.db
        room = spare.one("PRAGMA freelist_count")[0] * spare.one("PRAGMA page_size")[0]
        if isinstance(clock, FakeClock):
            assert SIMULATED_BYTES <= room < 2 * SIMULATED_BYTES
        else:
            assert room >= RESERVED_BYTES
    finally:
        await runtime.stop()


# --- an operator in the browser ------------------------------------------------------------------


@pytest.mark.parametrize("how", HOW)
async def test_a_signed_in_operator_stops_the_pump_and_a_model_cannot(world, runtime, how):
    """The session is checked against the recovery number, which stands in the control ledger."""
    operators = runtime.operators
    operators.add("op-1", "a long enough secret 1")
    token = operators.login("op-1", "a long enough secret 1", Entry.LAN)
    operators.actor(token, runtime.control.recovery_number())
    button = OperatorPumpOff(
        runtime.control, runtime.workflow.store, world.clock, "SIMULATED", None, None
    )
    for db in runtime.databases:
        if db is not runtime.control.db:
            Faulty(db, FULL)
    break_db(runtime.control.db, how)
    pump_on(world)
    before = pump_offs(world)

    actor = operators.actor(token, runtime.control.recovery_number())
    with pytest.raises(Denied) as refused:
        await button.press("m-1", Actor(kind="model", id="planner"))
    assert refused.value.code == "model_role" and pump_offs(world) == before
    record = await button.press("off-1", actor)

    assert record.state is ActionState.CONFIRMED
    assert not pump_is_on(world) and pump_offs(world) == before + 1
