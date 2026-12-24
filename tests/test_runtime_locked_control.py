"""The real runtime while another program holds the control ledger's write lock: no write waits for
it, the pump goes off and protection acts, and the ledger and the archive have it all afterwards."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge.archive.models import ActionState, CareRule, Channel, TimedAction
from growbridge.config import Settings
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.ports import ActionRequest, Actor, Denied, PumpOffRequest
from growbridge.sim.clock import FakeClock
from growbridge.workflow.operator_pump_off import OperatorPumpOff

TEST_SECONDS = 60.0
PUMP_SECONDS = 1.5
KIND = "database_locked"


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
    instance = await world.boot(channels={"email": RecordingChannel()})
    fan = TimedAction(id="care-fan-on", channel=Channel.FAN, at="06:00", level=1)
    care = CareRule(id="care-fan", channel=Channel.FAN, schedule=(fan,))
    await world.approved_stage(instance, care_rules=(care,))
    await world.beat(instance)
    await world.beat(instance)
    return instance


@pytest.fixture
def lock(runtime):
    """``lock()`` takes the write lock as another program would; returns the release."""
    held = []

    def take():
        held.append(sqlite3.connect(runtime.control.db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def press(request_id="off-1") -> PumpOffRequest:
    return PumpOffRequest(request_id=request_id, operator="op-1", trigger="operator")


def pump_on(world):
    world.sim.external_change("outlet", "O4", mOnOff=1)


def pump_is_on(world) -> bool:
    return world.sim.config["outlet"]["O4"]["mOnOff"] == 1


def in_ledger(runtime) -> dict[str, dict]:
    """The records by request id, as the ledger's file has them."""
    reader = sqlite3.connect(runtime.control.db.path)
    try:
        rows = reader.execute("SELECT record FROM control_actions").fetchall()
    finally:
        reader.close()
    return {record["request_id"]: record for record in (json.loads(row[0]) for row in rows)}


@pytest.mark.parametrize("register", [True, False])
async def test_after_the_start_neither_control_ledger_waits(world, register):
    runtime = await world.boot(register=register, channels={})
    ledger = runtime.control.ledger
    assert ledger.db.one("PRAGMA busy_timeout")[0] == 0
    assert ledger.spare.db.one("PRAGMA busy_timeout")[0] == 0


async def test_a_watering_ends_on_time_and_protection_acts(world, runtime, lock):
    stage = runtime.workflow.stage(STAGE)
    request = ActionRequest(
        request_id="planned-0001",
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger="planned irrigation water",
        experiment_id=stage.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )

    async with asyncio.timeout(TEST_SECONDS):
        watering = asyncio.create_task(
            runtime.control.irrigate(request, PUMP_SECONDS, planned=True)
        )
        while not world.sim.on_event.is_set() or runtime.control.gate.locked():
            await asyncio.sleep(0.01)
        release = lock()
        while not watering.done():
            await world.beat(runtime)
            await asyncio.sleep(0.05)
        record = await watering
        world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off
        for _ in range(10):
            await world.beat(runtime, 5.0)

    assert record.state is ActionState.CONFIRMED and not pump_is_on(world)
    assert world.sim.config["device"]["light"]["mOnOff"] == 0
    assert runtime.failing == set()
    release()
    await world.beat(runtime)
    records = in_ledger(runtime)
    assert records["planned-0001"]["state"] == "confirmed"
    protection = [item for item in records.values() if item["right_kind"] == "protection"]
    assert [item["state"] for item in protection] == ["confirmed"]
    for request_id, item in records.items():
        archived = runtime.archive.last_action(request_id, item["created_at"])
        assert archived.model_dump(mode="json") == item


async def test_the_interlock_clears_in_the_first_tick_after_the_lock(world, runtime, lock):
    pump_on(world)
    runtime.control.ledger.set_flag(FLAG_INTERLOCK, True)
    release = lock()

    await world.beat(runtime)

    assert not pump_is_on(world) and runtime.control.interlocked()
    assert runtime.failing == set()
    release()
    await world.beat(runtime)
    assert not runtime.control.interlocked()


async def test_an_operator_stops_the_pump_and_a_model_still_cannot(world, runtime, lock):
    pump_on(world)
    lock()
    button = OperatorPumpOff(
        runtime.control, runtime.workflow.store, world.clock, "SIMULATED", None, None
    )
    sent = len(world.sim.commands)

    with pytest.raises(Denied) as refused:
        await button.press("m-1", Actor(kind="model", id="planner"))

    assert refused.value.code == "model_role" and len(world.sim.commands) == sent
    record = await button.press("off-1", world.operator)
    assert record.state is ActionState.CONFIRMED and not pump_is_on(world)


async def test_a_lock_of_a_minute_is_one_critical_alert(world, runtime, lock):
    release = lock()
    await runtime.control.operator_pump_off(press())  # the lock is met here

    await world.beat(runtime, 59.0)
    assert [a for a in runtime.book.open() if a.kind == KIND] == []
    await world.beat(runtime, 1.0)  # 60 seconds exactly
    assert len([a for a in runtime.book.open() if a.kind == KIND]) == 1
    for _ in range(2):
        await world.beat(runtime, 1.0)

    [alert] = [a for a in runtime.book.open() if a.kind == KIND]
    assert (alert.key, alert.severity, alert.count) == ("control", "critical", 1)
    release()
    await world.beat(runtime)
    assert [a for a in runtime.book.open() if a.kind == KIND] == []


async def without_care(world, runtime) -> None:
    """The stage has ended and the care right that is due has yet to be granted."""
    await world.run_until_ended(runtime)
    store = runtime.workflow.store
    store.drop_care(STAGE, store.stage(STAGE).care_right)


async def test_a_care_right_that_is_due_waits_for_the_lock_without_an_alert(world, runtime, lock):
    await without_care(world, runtime)
    release = lock()

    for _ in range(3):
        await world.beat(runtime)

    assert runtime.failing == set() and runtime.workflow.stage(STAGE).care_right is None
    assert [a for a in runtime.book.open() if a.kind == "tick_step"] == []
    release()
    await world.beat(runtime)
    assert runtime.workflow.stage(STAGE).care_right is not None


@pytest.mark.parametrize("error", [Denied("right_held", "held"), RuntimeError("broken")])
async def test_any_other_error_still_fails_the_step(world, runtime, monkeypatch, error):
    await without_care(world, runtime)

    def fails(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(runtime.control, "grant", fails)

    await world.beat(runtime)

    assert runtime.failing == {"recovery"}
    assert [a.key for a in runtime.book.open() if a.kind == "tick_step"] == ["recovery"]


async def test_a_stop_writes_what_waits(world, runtime, lock):
    release = lock()
    await runtime.control.operator_pump_off(press())
    release()

    await runtime.stop()

    assert in_ledger(runtime)["off-1"]["state"] == "confirmed"


async def test_a_stop_during_the_lock_leaves_it_to_the_next_start(world, runtime, lock):
    release = lock()
    await runtime.control.operator_pump_off(press())
    await runtime.stop()
    assert "off-1" not in in_ledger(runtime)
    release()

    again = await world.boot(channels={})

    assert in_ledger(again)["off-1"]["state"] == "confirmed"
