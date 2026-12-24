"""The real runtime while another program holds the workflow database's write lock: no tick waits
for it, pump-offs and protection go out, and what the system had to record is stored once after."""

import asyncio
import logging
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import HIGH_LIGHT, STAGE, RecordingChannel, World, local

from growbridge.archive.db import is_busy
from growbridge.archive.models import ActionState, CareRule, Channel, TimedAction
from growbridge.config import Greenhouse, Settings
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.observer.alerts import AlertRule
from growbridge.ports import ActionRequest, Actor
from growbridge.sim.clock import FakeClock
from growbridge.workflow.states import StageState

TEST_SECONDS = 60.0
PUMP_SECONDS = 1.5
KIND = "database_locked"
EXPERIMENT = f"experiment-{STAGE}"
CARE = CareRule(
    id="care-fan",
    channel=Channel.FAN,
    schedule=(TimedAction(id="care-fan-on", channel=Channel.FAN, at="06:00", level=1),),
)


class Connection:
    """The database's connection, noting how long each statement that met a lock was to wait."""

    def __init__(self, real):
        self._real, self.waits = real, []

    def execute(self, sql, params=()):
        try:
            return self._real.execute(sql, params)
        except sqlite3.OperationalError as error:
            if is_busy(error):
                self.waits.append(self._real.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backup",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        auto_research=True,
    )


@pytest_asyncio.fixture
async def world(settings):
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    """A running stage. Its exhaust goes from 30 to 50 at 10:05."""
    instance = await world.boot(channels={"email": RecordingChannel()})
    more = TimedAction(id="exhaust-more", channel=Channel.EXHAUST, at="10:05", level=50)
    await world.approved_stage(instance, timed_actions=(*HIGH_LIGHT, more), care_rules=(CARE,))
    await world.beat(instance)
    await world.beat(instance)
    return instance


@pytest.fixture
def waits(runtime):
    db = runtime.workflow.db
    db.connection = Connection(db.connection)
    return db.connection.waits


@pytest.fixture
def lock():
    """``lock(runtime)`` takes the write lock as another program would; returns the release."""
    held = []

    def take(runtime):
        held.append(sqlite3.connect(runtime.workflow.db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


def told(runtime, kind=KIND) -> list:
    return [alert for alert in runtime.book.open() if alert.kind == kind]


def events(runtime) -> list[str]:
    return [row["event"] for row in runtime.workflow.history(STAGE)]


def state(runtime) -> StageState:
    return runtime.workflow.stage(STAGE).state


def pump_on(world):
    world.sim.external_change("outlet", "O4", mOnOff=1)


def pump_is_on(world) -> bool:
    return world.sim.config["outlet"]["O4"]["mOnOff"] == 1


def watering(runtime) -> ActionRequest:
    stage = runtime.workflow.stage(STAGE)
    return ActionRequest(
        request_id="planned-0001",
        right_number=stage.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger="planned irrigation water",
        experiment_id=stage.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )


async def beats(world, runtime, times: int, seconds: float = 1.0) -> None:
    for _ in range(times):
        await world.beat(runtime, seconds)


# --- the ticks ------------------------------------------------------------------------------------


@pytest.mark.parametrize("register", [True, False])
async def test_after_the_start_the_workflow_database_does_not_wait(world, register):
    runtime = await world.boot(register=register, channels={})
    assert runtime.workflow.db.one("PRAGMA busy_timeout")[0] == 0


async def test_ticks_go_on_without_a_failed_step(world, runtime, lock, waits):
    lock(runtime)

    for _ in range(3):
        beat = runtime.executor.heartbeat()
        await world.beat(runtime)
        assert runtime.executor.heartbeat() > beat and runtime.failing == set()

    assert waits and set(waits) == {0}
    assert told(runtime, "tick_step") == []


async def test_a_watering_ends_on_time(world, runtime, lock, waits):
    lock(runtime)

    async with asyncio.timeout(TEST_SECONDS):
        run = asyncio.create_task(
            runtime.control.irrigate(watering(runtime), PUMP_SECONDS, planned=True)
        )
        while not run.done():
            await world.beat(runtime)
            await asyncio.sleep(0.05)
        record = await run

    assert record.state is ActionState.CONFIRMED and not pump_is_on(world)
    assert set(waits) == {0}


async def test_protection_acts_in_the_tick_whose_event_cannot_be_stored(
    world, runtime, lock, waits
):
    world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off
    await beats(world, runtime, 5, 5.0)
    assert world.sim.config["device"]["light"]["mOnOff"] == 1
    pump_on(world)
    world.sim.ignore_keys = {"O4"}  # the pump-off is answered and not applied
    runtime.control.ledger.set_flag(FLAG_INTERLOCK, True)
    release = lock(runtime)
    sent = len(world.sim.commands)

    await world.beat(runtime, 10.0)

    writes = [c["params"] for c in world.sim.commands[sent:] if c["method"] == "setConfigField"]
    keys = [params["keyPath"][1] for params in writes]
    assert keys[0] == "O4" and keys[-1] == "light" and set(keys) == {"O4", "light"}
    assert world.sim.config["device"]["light"]["mOnOff"] == 0
    assert "executor" in runtime.failing and set(waits) == {0}
    assert state(runtime) is StageState.RUNNING
    release()
    await beats(world, runtime, 3)
    assert state(runtime) is StageState.RECOVERY_CHECK
    assert events(runtime).count("pump_off_unconfirmed") == 1
    rows = runtime.workflow.db.query(  # a later one, in recovery check, changes nothing
        "SELECT outcome FROM wf_events WHERE kind = 'pump_off_unconfirmed'"
    )
    assert [row["outcome"] for row in rows].count("applied") == 1


# --- what the system records ----------------------------------------------------------------------


async def test_the_watchdogs_intervention_is_stored_once_with_its_time(world, runtime, lock):
    release = lock(runtime)
    pump_on(world)
    await world.beat(runtime)
    happened = world.clock.now()
    assert not pump_is_on(world) and told(runtime, "pump_watchdog") == []
    await beats(world, runtime, 3, 5.0)
    assert runtime.workflow.interventions(EXPERIMENT) == ()
    release()

    await beats(world, runtime, 3, 5.0)

    [row] = runtime.workflow.interventions(EXPERIMENT)
    [copy] = runtime.archive.interventions(EXPERIMENT)
    assert (row["kind"], row["at"]) == ("unexpected_watering", happened)
    assert (copy["kind"], copy["at"], copy["stage_id"]) == ("unexpected_watering", happened, STAGE)


async def test_the_edges_pump_off_is_stored_once_with_its_time(world, runtime, lock):
    await runtime.control.irrigate(watering(runtime), 0.05, planned=True)
    release = lock(runtime)
    at = world.clock.now()
    world.sim.edge_events = ({"request_id": "planned-0001", "at": at, "sent": True, "error": None},)
    await world.beat(runtime)
    happened = world.clock.now()
    world.sim.edge_events = ()
    await beats(world, runtime, 3, 5.0)
    release()

    await beats(world, runtime, 3, 5.0)

    stores = (runtime.workflow, runtime.archive)
    found = [
        [row["at"] for row in store.interventions(EXPERIMENT) if row["kind"] == "edge_pump_off"]
        for store in stores
    ]
    assert found == [[happened], [happened]]


async def test_a_stop_during_the_lock_names_what_is_lost(world, runtime, lock, caplog):
    lock(runtime)
    pump_on(world)
    await world.beat(runtime)

    with caplog.at_level(logging.ERROR):
        await runtime.stop()

    assert "unexpected_watering" in caplog.text


async def test_a_stop_after_the_lock_stores_what_waits(world, runtime, lock):
    release = lock(runtime)
    pump_on(world)
    await world.beat(runtime)
    release()

    await runtime.stop()

    again = await world.boot(channels={})
    for store in (again.workflow, again.archive):
        kinds = [row["kind"] for row in store.interventions(EXPERIMENT)]
        assert kinds == ["unexpected_watering"]


# --- reports nobody would repeat ------------------------------------------------------------------


async def test_the_pause_of_an_alert_rule_comes_after_the_lock(world, runtime, lock):
    """A rule fires once."""
    runtime.observer.rules = (
        AlertRule(
            name="too hot",
            sensor="temp",
            condition={"op": ">", "value": 30.0},
            duration_seconds=1,
            pause_stage=True,
        ),
    )
    release = lock(runtime)
    world.sim.set_sensor("temp", 32.0)
    await beats(world, runtime, 3)
    assert len(told(runtime, "threshold")) == 1 and state(runtime) is StageState.RUNNING
    assert runtime.failing == set()
    release()

    await world.beat(runtime)

    assert state(runtime) is StageState.PAUSED and events(runtime)[-1] == "alert_pause"


async def test_a_channel_that_takes_no_write_pauses_the_stage_after_the_lock(world, runtime, lock):
    """The executor gives a channel up after three writes and says so once."""
    world.sim.ignore_keys = {"blower"}
    release = lock(runtime)
    await world.beat(runtime, 300.0)  # 10:05
    await beats(world, runtime, 5)
    blower = [
        c
        for c in world.sim.commands
        if c["method"] == "setConfigField" and c["params"]["keyPath"][1] == "blower"
    ]
    assert len(blower) == 4  # 30 at the start, then three times 50
    assert state(runtime) is StageState.RUNNING
    release()

    await world.beat(runtime)

    assert state(runtime) is StageState.PAUSED and events(runtime)[-1] == "external_change"


# --- rights ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["pause", "takeover", "stop", "abort"])
async def test_a_lock_between_a_hand_over_and_its_record_heals_by_itself(
    world, runtime, lock, monkeypatch, action
):
    """The one gap a look at the lock beforehand leaves. The stage no longer holds the right it
    names, so it writes nothing; after the lock it pauses, and a person can go on."""
    flow, handover, releases = runtime.workflow, runtime.control.handover, []

    async def locked_meanwhile(number, reason):
        await handover(number, reason)
        releases.append(lock(runtime))

    calls = {
        "pause": lambda: flow.pause_stage(STAGE, world.operator, "look"),
        "takeover": lambda: flow.takeover(STAGE, world.operator),
        "stop": lambda: flow.stop_stage(STAGE, world.operator),
        "abort": lambda: flow.abort_round(flow.store.stage(STAGE).round_id, world.operator),
    }
    with monkeypatch.context() as patch:
        patch.setattr(runtime.control, "handover", locked_meanwhile)
        with pytest.raises(sqlite3.OperationalError):
            await calls[action]()
    await beats(world, runtime, 3)
    assert state(runtime) is StageState.RUNNING
    releases[0]()

    await beats(world, runtime, 3)

    assert state(runtime) is StageState.PAUSED and events(runtime)[-1] == "right_lost"
    row = flow.store.stage(STAGE)
    assert [right.number for right in runtime.control.rights_at_rest()] == [row.care_right]
    assert runtime.failing == set() and len(told(runtime, "stage_waiting")) == 1
    await flow.resume_stage(STAGE, world.operator)
    await beats(world, runtime, 2)
    assert state(runtime) is StageState.RUNNING


async def test_care_that_is_due_gets_no_right_until_the_lock_is_over(world, runtime, lock):
    await world.run_until_ended(runtime)
    store = runtime.workflow.store
    store.drop_care(STAGE, store.stage(STAGE).care_right)
    await world.beat(runtime)  # takes the old one back and grants another
    care = store.stage(STAGE).care_right
    store.drop_care(STAGE, care)
    release = lock(runtime)

    await beats(world, runtime, 3)

    rights = [right.number for right in runtime.control.rights_at_rest()]
    assert rights == [] and store.stage(STAGE).care_right is None
    release()
    await world.beat(runtime)
    again = store.stage(STAGE).care_right
    assert again == care + 1  # none was granted in vain meanwhile


async def test_an_unfinished_device_test_waits_for_the_lock(settings, tmp_path, lock):
    house = Greenhouse(id="gh-01", name="Greenhouse 1", device_id="SIMULATED")
    more = {"multi_user": True, "greenhouses": [house], "data_dir": tmp_path / "many"}
    world = World(settings.model_copy(update=more), FakeClock(now=local("10:00")))
    try:
        runtime = await world.boot(channels={})
        await world.beat(runtime)
        parts, releases = runtime.access_parts, []
        parts.locks.lock("alice", ["gh-01"])

        async def locked_meanwhile(_seconds):
            releases.append(lock(runtime))

        parts.tests.sleep = locked_meanwhile
        alice = Actor(kind="operator", id="alice", reauth_at=world.clock.now())
        with pytest.raises(sqlite3.OperationalError):
            await parts.tests.run("gh-01", Channel.LIGHT, alice)
        assert world.sim.config["device"]["light"]["mLevel"] == 20  # put back all the same
        sent = len([c for c in world.sim.commands if c["method"] == "setConfigField"])

        await beats(world, runtime, 3)

        assert runtime.failing == set() and runtime.control.rights_at_rest() == ()
        assert parts.tests.unsettled("SIMULATED") is not None
        releases[0]()
        await beats(world, runtime, 2)
        assert parts.tests.open_test("SIMULATED") is None
        writes = [c for c in world.sim.commands if c["method"] == "setConfigField"]
        assert len(writes) == sent + 1  # the settings written back once more, with a record
    finally:
        await world.shutdown()


# --- the alert ------------------------------------------------------------------------------------


async def test_a_lock_of_a_minute_is_one_critical_alert(world, runtime, lock):
    release = lock(runtime)  # nothing has to be written: the check itself finds the lock
    await world.beat(runtime)
    await world.beat(runtime, 59.0)
    assert told(runtime) == []

    await beats(world, runtime, 3)

    [alert] = told(runtime)
    assert (alert.key, alert.severity, alert.count) == ("workflow", "critical", 1)
    assert (alert.code, alert.params) == ("database_locked_workflow", {"database": "workflow"})
    release()
    await world.beat(runtime)
    assert told(runtime) == [] and runtime.workflow.db.locked_since is None
