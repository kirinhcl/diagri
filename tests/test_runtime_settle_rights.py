"""The real runtime after an operation that stopped between two of its writes: without a restart the
rights agree again, pressing once more works, and the simulated device receives what is due.

The lock is taken by another connection right after a given step of the operation. At 22:00 the
run sheet switches the light off; in a paused stage care sets the fan to 5 instead.
"""

import asyncio
import inspect
import random
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import STAGE, RecordingChannel, World, local

from growbridge.archive.models import (
    ActionState,
    CareRule,
    Channel,
    RightKind,
    RuleAction,
    TimedAction,
)
from growbridge.config import Greenhouse, Settings
from growbridge.control.priority_gate import NORMAL, URGENT
from growbridge.ports import ActionRequest, Actor, Denied, RightScope, StageEventKind
from growbridge.sim.clock import FakeClock
from growbridge.workflow.settle_rights import UNNAMED
from growbridge.workflow.states import StageState

S = StageState
LIMIT = 30.0
NIGHT_FAN, FAN = 5, "fan"
CARE = CareRule(
    id="care-fan",
    channel=Channel.FAN,
    schedule=(
        TimedAction(id="care-fan-day", channel=Channel.FAN, at="06:00", level=1),
        TimedAction(id="care-fan-night", channel=Channel.FAN, at="22:00", level=NIGHT_FAN),
    ),
)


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
    instance = World(settings, FakeClock(now=local("21:50")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def waiting(world):
    """The stage is approved and not started."""
    runtime = await world.boot(channels={"email": RecordingChannel()})
    world.designed_stage(runtime, duration_seconds=2 * 86400, care_rules=(CARE,))
    runtime.workflow.approve(STAGE, world.operator)
    runtime.workflow.db.never_wait()  # a lock test need not wait 5 s
    return runtime


@pytest_asyncio.fixture
async def runtime(world, waiting):
    await waiting.workflow.start_stage(STAGE, world.operator)
    for _ in range(2):
        await world.beat(waiting)
    assert light(world)[-1:] == [70]
    return waiting


@pytest.fixture
def lock():
    """``lock(database)`` holds its write lock as another program would; returns the release."""
    held = []

    def take(database):
        held.append(sqlite3.connect(database.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


@pytest.fixture
def lock_after(monkeypatch, lock):
    """``lock_after(owner, name, n, *databases)``: locked right after the ``n``-th call from now
    returns, before its caller goes on. Returns the function that releases them."""

    def arm(owner, name, n, *databases):
        call, releases, seen = getattr(owner, name), [], []

        def done():
            seen.append(name)
            if len(seen) == n:
                releases.extend(lock(database) for database in databases)

        async def awaited(*args, **kwargs):
            result = await call(*args, **kwargs)
            done()
            return result

        def plain(*args, **kwargs):
            result = call(*args, **kwargs)
            done()
            return result

        wrapped = awaited if inspect.iscoroutinefunction(call) else plain
        monkeypatch.setattr(owner, name, wrapped)

        def release():
            assert len(releases) == len(databases), "the operation never came that far"
            for each in releases:
                each()

        return release

    return arm


# --- what the device received, and what must hold ------------------


def written(world, key: str) -> list[int]:
    """The level of each write of this module the simulated device received (0: off)."""
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    blocks = [params[key] for params in sent if key in params]
    return [block["mLevel"] if block["mOnOff"] else 0 for block in blocks]


def light(world) -> list[int]:
    return written(world, "light")


def stage(runtime):
    return runtime.workflow.store.stage(STAGE)


def named(runtime) -> set[int]:
    row = stage(runtime)
    return {n for n in (row.right_number, row.care_right, row.manual_right) if n is not None}


def valid(runtime) -> set[int]:
    return {right.number for right in runtime.control.rights_at_rest()}


def agree(runtime) -> bool:
    return named(runtime) == valid(runtime)


def lost(runtime) -> list[str]:
    return [e["event"] for e in runtime.workflow.history(STAGE) if e["event"] == "right_lost"]


def alerts(runtime, kind="stage_waiting") -> list:
    return [alert for alert in runtime.book.open() if alert.kind == kind]


async def beats(world, runtime, times: int) -> None:
    for _ in range(times):
        await world.beat(runtime)


async def past_ten(world, runtime) -> None:
    while world.clock.now() < local("22:01"):
        await world.beat(runtime, 30.0)


async def night_falls(world, runtime) -> None:
    """At 22:00 a running stage switches the light off."""
    await beats(world, runtime, 2)
    before = len(light(world))
    assert light(world)[-1] == 70  # a resume puts the run sheet's level back first
    await past_ten(world, runtime)
    assert stage(runtime).state is S.RUNNING and agree(runtime)
    assert light(world)[before:] == [0]


async def refused_by_the_lock(call) -> None:
    with pytest.raises(Denied) as refused:
        await call
    assert refused.value.reason == "ledger_locked"


# --- a right nobody names ------------------


async def test_a_start_cut_off_between_its_two_rights_can_be_pressed_again(
    world, waiting, lock_after
):
    flow, control = waiting.workflow, waiting.control
    release = lock_after(control, "grant", 1, control.db)
    await refused_by_the_lock(flow.start_stage(STAGE, world.operator))
    release()
    assert named(waiting) == set() and len(valid(waiting)) == 1
    with pytest.raises(Denied) as held:
        await flow.start_stage(STAGE, world.operator)
    assert held.value.reason == "right_held"

    await beats(world, waiting, 1)
    assert valid(waiting) == set() and light(world) == []
    await flow.start_stage(STAGE, world.operator)
    await beats(world, waiting, 2)

    assert light(world) == [70]
    await night_falls(world, waiting)


@pytest.mark.parametrize("again", ["resume", "takeover"])
async def test_a_resume_that_could_not_be_saved_can_be_pressed_again(
    world, runtime, lock_after, again
):
    flow, control = runtime.workflow, runtime.control
    await flow.pause_stage(STAGE, world.operator, "look")
    release = lock_after(control, "grant", 1, control.db, flow.db)
    with pytest.raises(sqlite3.OperationalError):
        await flow.resume_stage(STAGE, world.operator)
    release()
    assert stage(runtime).state is S.PAUSED and not agree(runtime)

    await beats(world, runtime, 1)
    assert agree(runtime) and lost(runtime) == []
    if again == "resume":
        await flow.resume_stage(STAGE, world.operator)
    else:
        await flow.takeover(STAGE, world.operator)
        await flow.handback(STAGE, world.operator, False)
    await night_falls(world, runtime)


async def test_a_care_right_that_could_not_be_saved_is_replaced(world, runtime, monkeypatch):
    flow = runtime.workflow
    care = stage(runtime).care_right
    await runtime.control.handover(care, "test")
    flow.store.drop_care(STAGE, care)

    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError("not saved")

    with monkeypatch.context() as patch:
        patch.setattr(flow.store, "update_stage", fails)
        await beats(world, runtime, 1)
    assert len(valid(runtime) - named(runtime)) == 1
    await beats(world, runtime, 2)

    assert agree(runtime) and stage(runtime).care_right is not None
    await night_falls(world, runtime)


# --- a stage that names a dead right ------------------


async def paused_and_told(world, runtime) -> None:
    await beats(world, runtime, 2)
    assert stage(runtime).state is S.PAUSED and lost(runtime) == ["right_lost"]
    [alert] = alerts(runtime)
    assert "right_lost" in alert.message
    await beats(world, runtime, 3)
    assert stage(runtime).state is S.PAUSED  # it does not go on by itself


@pytest.mark.parametrize("request_name", ["takeover", "abort"])
@pytest.mark.parametrize("during", [False, True])
async def test_a_request_cut_off_after_its_first_hand_over_pauses_the_stage(
    world, runtime, lock_after, request_name, during
):
    """``during``: the ticks run while the lock still lasts; the workflow's file is free."""
    flow, control = runtime.workflow, runtime.control
    release = lock_after(control, "handover", 1, control.db)
    if request_name == "takeover":
        call = flow.takeover(STAGE, world.operator)
    else:
        call = flow.abort_round(stage(runtime).round_id, world.operator)
    await refused_by_the_lock(call)
    assert stage(runtime).state is S.RUNNING
    if not during:
        release()

    await paused_and_told(world, runtime)
    if during:
        release()
        await beats(world, runtime, 1)

    assert agree(runtime)
    await flow.resume_stage(STAGE, world.operator)
    await night_falls(world, runtime)
    assert alerts(runtime) == [] and runtime.failing == set()


async def test_a_take_over_cut_off_after_both_hand_overs_gets_its_care_back(
    world, runtime, lock_after
):
    flow, control = runtime.workflow, runtime.control
    release = lock_after(control, "handover", 2, control.db)
    await refused_by_the_lock(flow.takeover(STAGE, world.operator))
    release()

    await paused_and_told(world, runtime)
    assert agree(runtime) and stage(runtime).care_right is not None
    before = len(light(world))
    await past_ten(world, runtime)

    assert (
        written(world, FAN)[-1:] == [NIGHT_FAN] and light(world)[before:] == []
    )  # paused: care only
    await flow.takeover(STAGE, world.operator)
    assert stage(runtime).state is S.MANUAL and agree(runtime)


async def test_a_hand_back_cut_off_leaves_the_operator_in_control(world, runtime, lock_after):
    flow, control = runtime.workflow, runtime.control
    await flow.takeover(STAGE, world.operator)
    release = lock_after(control, "handover", 1, control.db)
    await refused_by_the_lock(flow.handback(STAGE, world.operator, False))
    assert stage(runtime).state is S.MANUAL and named(runtime) & valid(runtime) == set()

    await beats(world, runtime, 3)
    assert stage(runtime).state is S.RECOVERY_CHECK  # no manual right can be granted yet
    assert alerts(runtime, "tick_step") == []
    release()
    await beats(world, runtime, 1)

    row = stage(runtime)
    assert (row.state, row.manual_operator) == (S.MANUAL, "op-1") and agree(runtime)
    request = ActionRequest(
        request_id="by-hand-0001",
        right_number=row.manual_right,
        channel=Channel.LIGHT,
        level=33,
        trigger="manual",
        experiment_id=row.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )
    assert (await control.submit(request)).state is ActionState.CONFIRMED
    assert light(world)[-1] == 33
    await flow.handback(STAGE, world.operator, True)
    await beats(world, runtime, 2)
    assert stage(runtime).state is S.RUNNING
    await night_falls(world, runtime)


async def care_goes_on_while_paused(world, runtime) -> None:
    """The refused take-over took the care right of a paused stage: it comes back in time."""
    assert stage(runtime).state is S.PAUSED and not agree(runtime)
    await beats(world, runtime, 2)
    assert agree(runtime) and lost(runtime) == [] and stage(runtime).care_right is not None
    before = len(light(world))
    await past_ten(world, runtime)
    assert written(world, FAN)[-1:] == [NIGHT_FAN] and light(world)[before:] == []


async def test_a_take_over_of_a_paused_stage_cut_off_before_its_right(world, runtime, lock_after):
    flow, control = runtime.workflow, runtime.control
    await flow.pause_stage(STAGE, world.operator, "look")
    release = lock_after(control, "handover", 1, control.db)
    await refused_by_the_lock(flow.takeover(STAGE, world.operator))
    release()

    await care_goes_on_while_paused(world, runtime)


async def test_a_pause_that_overtakes_a_take_over_keeps_care(world, runtime):
    """No lock at all: the take-over waits for a write on its way, somebody else pauses."""
    flow, control = runtime.workflow, runtime.control
    async with control.gate.acquire(NORMAL):
        taking = asyncio.create_task(flow.takeover(STAGE, world.operator))
        await asyncio.sleep(0)
        pausing = asyncio.create_task(flow.pause_stage(STAGE, world.operator, "stop here"))
        await asyncio.sleep(0)
    async with asyncio.timeout(LIMIT):
        refused, paused = await asyncio.gather(taking, pausing, return_exceptions=True)
    assert isinstance(refused, Denied) and paused.state is S.PAUSED

    await care_goes_on_while_paused(world, runtime)


async def test_a_cancelled_take_over_is_settled_too(world, runtime):
    flow, control = runtime.workflow, runtime.control
    async with control.gate.acquire(NORMAL):
        taking = asyncio.create_task(flow.takeover(STAGE, world.operator))
        await asyncio.sleep(0)
        assert control.rights_at_rest() is None
        taking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await taking
        assert control.rights_at_rest() is not None

    await paused_and_told(world, runtime)
    await flow.resume_stage(STAGE, world.operator)
    await night_falls(world, runtime)


async def test_an_outage_pause_not_saved_at_first_still_resumes_by_itself(
    world, runtime, monkeypatch
):
    flow = runtime.workflow
    save, calls = flow.store.add_history, []

    def fails_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise sqlite3.OperationalError("not saved")
        return save(*args)

    monkeypatch.setattr(flow.store, "add_history", fails_once)
    with monkeypatch.context() as patch:
        patch.setattr(runtime.control, "connected", lambda: False)
        for _ in range(8):  # longer than the longest gap of 120 s
            world.clock.advance(20.0)
            await runtime.tick()
    await beats(world, runtime, 1)
    assert len(calls) == 1 and stage(runtime).state is S.RUNNING  # its right is gone already
    assert stage(runtime).right_number not in valid(runtime)
    await beats(world, runtime, 1)

    assert stage(runtime).state is S.PAUSED and lost(runtime) == []
    reason = flow.auto_resume_reason_for(STAGE)
    assert reason == StageEventKind.DISCONNECT_AFFECTS.value
    for _ in range(40):
        await world.beat(runtime, 10.0)
    assert stage(runtime).state is S.RUNNING
    await night_falls(world, runtime)


# --- what must be left alone ------------------


@pytest.fixture
def held_in_hand_over(runtime, monkeypatch):
    """``held(call)`` runs the call as a task that waits in each hand-over (the last write's
    receipt is not in) until ``go`` is set; ``reached`` tells that it waits there."""
    gate = runtime.control.gate
    acquire, tasks = gate.acquire, []
    reached, go = asyncio.Event(), asyncio.Event()

    class Waits:
        async def __aenter__(self):
            reached.set()
            await go.wait()

        async def __aexit__(self, *_error):
            return None

    def acquiring(priority):
        mine = priority == URGENT and asyncio.current_task() in tasks
        return Waits() if mine else acquire(priority)

    monkeypatch.setattr(gate, "acquire", acquiring)

    async def start(call):
        tasks.append(asyncio.create_task(call))
        async with asyncio.timeout(LIMIT):
            await reached.wait()
        return tasks[-1], go

    return start


REQUESTS = {
    "takeover": (lambda w, r: r.workflow.takeover(STAGE, w.operator), S.MANUAL),
    "pause": (lambda w, r: r.workflow.pause_stage(STAGE, w.operator, "look"), S.PAUSED),
    "stop": (lambda w, r: r.workflow.stop_stage(STAGE, w.operator), S.STOPPED),
    "abort": (lambda w, r: r.workflow.abort_round(stage(r).round_id, w.operator), S.STOPPED),
    "switch": (lambda w, r: r.workflow.switch_run_sheet(STAGE, second(r), w.operator), S.RUNNING),
    "handback": (lambda w, r: r.workflow.handback(STAGE, w.operator, True), S.RUNNING),
}


def second(runtime):
    sheet = runtime.workflow.store.run_sheet(f"sheet-{STAGE}", 1)
    return sheet.model_copy(update={"version": 2})


@pytest.mark.parametrize("name", REQUESTS)
async def test_a_request_that_waits_in_its_hand_over_is_left_alone(
    world, runtime, held_in_hand_over, name
):
    request, state = REQUESTS[name]
    if name == "handback":
        await runtime.workflow.takeover(STAGE, world.operator)
    task, go = await held_in_hand_over(request(world, runtime))

    await beats(world, runtime, 4)
    assert not task.done() and lost(runtime) == []
    go.set()
    async with asyncio.timeout(LIMIT):
        await task
    await beats(world, runtime, 3)

    assert stage(runtime).state is state and lost(runtime) == [] and agree(runtime)
    if state is S.RUNNING:
        await night_falls(world, runtime)


async def test_a_start_that_waits_for_the_last_care_right_is_left_alone(
    world, runtime, held_in_hand_over
):
    """A new round's stage takes over from a stopped one that still has care."""
    flow = runtime.workflow
    await flow.stop_stage(STAGE, world.operator)
    old = stage(runtime)
    assert old.care_right in valid(runtime)
    round_id = flow.create_round(old.project_id, "protocol-1", world.operator)
    base = second(runtime)
    control = tuple(
        action.model_copy(update={"level": 40}) if action.level == 70 else action
        for action in base.timed_actions
    )
    names = {"id": "sheet-2", "version": 1, "stage_id": "stage-2", "experiment_id": "experiment-2"}
    sheet = base.model_copy(update={**names, "timed_actions": control})
    findings = flow.submit_run_sheet(round_id, sheet, world.operator)
    assert not [f for f in findings if f.blocking], findings
    flow.approve("stage-2", world.operator)
    task, go = await held_in_hand_over(flow.start_stage("stage-2", world.operator))

    await beats(world, runtime, 4)
    assert stage(runtime).care_right == old.care_right
    go.set()
    async with asyncio.timeout(LIMIT):
        assert (await task).state is S.RUNNING
    await beats(world, runtime, 3)

    new = flow.store.stage("stage-2")
    assert valid(runtime) == {new.right_number, new.care_right} and light(world)[-1] == 40


async def test_a_restart_and_a_new_recovery_number_leave_nothing_to_settle(world, runtime):
    again = await world.boot(channels={})
    await beats(world, again, 3)
    assert lost(again) == [] and agree(again)

    await again.bump_recovery("restored")
    await beats(world, again, 3)
    assert lost(again) == [] and agree(again)


# --- the pump, protection, reading errors ------------------


def nobodys(runtime) -> int:
    scope = RightScope(device_id="SIMULATED", levels=(RuleAction(channel=Channel.FAN, level=1),))
    return runtime.control.grant(RightKind.CARE, scope)


async def test_a_watering_runs_its_full_time_before_the_right_is_taken_back(world, runtime):
    left = nobodys(runtime)
    row = stage(runtime)
    request = ActionRequest(
        request_id="planned-0001",
        right_number=row.right_number,
        channel=Channel.PUMP,
        level=1,
        trigger="planned irrigation water",
        experiment_id=row.experiment_id,
        stage_id=STAGE,
        operator="op-1",
    )
    async with asyncio.timeout(LIMIT):
        watering = asyncio.create_task(runtime.control.irrigate(request, 1.0, planned=True))
        while not world.sim.on_event.is_set() or runtime.control.gate.locked():
            await asyncio.sleep(0.01)
        await beats(world, runtime, 3)
        assert not watering.done() and runtime.control.right(left).revoked_at is None
        record = await watering
        await runtime.control.irrigation_ended()

    pump = [c["params"]["O4"]["mOnOff"] for c in world.sim.commands if "O4" in c.get("params", {})]
    assert record.state is ActionState.CONFIRMED and record.ended_early is None
    assert record.ran_seconds >= 1.0 and pump == [1, 0]
    await beats(world, runtime, 1)
    assert runtime.control.right(left).revoked_at is not None and agree(runtime)


async def test_protection_acts_and_keeps_its_right(world, runtime, lock_after):
    """The stage's right is dead, another right is nobody's, and the ledger is locked."""
    control = runtime.control
    protection = control.protection_right()
    nobodys(runtime)
    release = lock_after(control, "handover", 1, control.db)
    await refused_by_the_lock(runtime.workflow.takeover(STAGE, world.operator))
    before = len(light(world))
    world.sim.set_sensor("temp", 40.0)  # above 35 C for 30 s switches the light off

    for _ in range(10):
        await world.beat(runtime, 5.0)
    assert light(world)[before:] == [0]
    release()
    await beats(world, runtime, 2)

    assert control.protection_right() == protection and agree(runtime)


@pytest.mark.parametrize("source", ["workflow", "control"])
async def test_what_cannot_be_read_fails_the_step_and_takes_nothing_back(
    world, runtime, monkeypatch, source
):
    left = nobodys(runtime)
    owner, name = {
        "workflow": (runtime.workflow.store, "stages_naming_rights"),
        "control": (runtime.control, "rights_at_rest"),
    }[source]

    def fails():
        raise sqlite3.OperationalError("unreadable")

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, fails)
        await beats(world, runtime, 2)
        assert "rights" in runtime.failing
    assert runtime.control.right(left).revoked_at is None and stage(runtime).state is S.RUNNING

    await beats(world, runtime, 1)
    assert runtime.failing == set() and agree(runtime)
    await night_falls(world, runtime)


# --- a recovery check during a lock ------------------


@pytest.mark.parametrize("prior", [S.PAUSED, S.MANUAL])
async def test_a_recovery_check_waits_out_a_lock_without_an_alert_of_the_step(
    world, runtime, lock, prior
):
    """The exit needs a new right: it is refused while the ledger is locked."""
    flow = runtime.workflow
    if prior is S.MANUAL:
        await flow.takeover(STAGE, world.operator)
    else:
        await flow.pause_stage(STAGE, world.operator, "look")
    world.sim.halt_confirmed = False  # the restart cannot confirm that old writes stopped
    again = await world.boot(channels={})
    await beats(world, again, 1)
    assert stage(again).state is S.RECOVERY_CHECK and named(again) == set()
    world.sim.halt_confirmed = True
    assert await again.control.confirm_transport_stopped()
    release = lock(again.control.db)
    sent = len(light(world)) + len(written(world, FAN))

    await beats(world, again, 4)

    assert stage(again).state is S.RECOVERY_CHECK and again.failing == set()
    assert alerts(again, "tick_step") == [] and len(light(world)) + len(written(world, FAN)) == sent
    release()
    await beats(world, again, 2)
    assert stage(again).state is prior and agree(again) and len(valid(again)) == 1


# --- random operations beside the ticks ------------------

SEEDS = range(6)
ROUNDS = 12  # operations of each of the two people


async def beside_the_ticks(world, runtime, lock, rng, choices, locks: bool) -> list[str]:
    """Two people press at random while the runtime ticks, with or without short locks. Returns
    the reason of every hand-over."""
    control, reasons = runtime.control, []
    handover = control.handover

    async def noted(number, reason):
        reasons.append(reason)
        await handover(number, reason)

    control.handover = noted

    async def person() -> None:
        for _ in range(ROUNDS):
            try:
                await rng.choice(choices)()
            except (Denied, sqlite3.OperationalError):
                pass  # refused: somebody was first, or the lock
            for _ in range(rng.randrange(20)):
                await asyncio.sleep(0)

    async def another_program() -> None:
        while locks:
            for _ in range(rng.randrange(60)):
                await asyncio.sleep(0)
            release = lock(control.db if rng.random() < 0.7 else runtime.workflow.db)
            try:
                for _ in range(rng.randrange(40)):
                    await asyncio.sleep(0)
            finally:
                release()

    people = asyncio.gather(person(), person())
    program = asyncio.create_task(another_program())
    async with asyncio.timeout(LIMIT):
        while not people.done():
            await world.beat(runtime)
        await people
    program.cancel()
    await asyncio.gather(program, return_exceptions=True)
    await control.irrigation_ended()
    control.handover = handover
    await beats(world, runtime, 4)
    assert runtime.failing == set()
    return reasons


@pytest.mark.parametrize("locks", [False, True])
@pytest.mark.parametrize("seed", SEEDS)
async def test_random_stage_operations(world, runtime, lock, seed, locks):
    flow, version = runtime.workflow, iter(range(2, 1000))

    async def switch():
        sheet = second(runtime).model_copy(update={"version": next(version)})
        await flow.switch_run_sheet(STAGE, sheet, world.operator)

    choices = [
        lambda: flow.pause_stage(STAGE, world.operator, "look"),
        lambda: flow.resume_stage(STAGE, world.operator),
        lambda: flow.takeover(STAGE, world.operator),
        lambda: flow.handback(STAGE, world.operator, True),
        switch,
    ]
    reasons = await beside_the_ticks(world, runtime, lock, random.Random(seed), choices, locks)

    assert agree(runtime) and stage(runtime).state in (S.RUNNING, S.PAUSED, S.MANUAL)
    if not locks:
        assert UNNAMED not in reasons and lost(runtime) == []
    if stage(runtime).state is S.PAUSED:
        await flow.resume_stage(STAGE, world.operator)
    elif stage(runtime).state is S.MANUAL:
        await flow.handback(STAGE, world.operator, True)
    await night_falls(world, runtime)


@pytest_asyncio.fixture
async def idle_house(world):
    house = Greenhouse(id="gh-01", name="One", device_id="SIMULATED", idle={"exhaust": 10})
    more = {"multi_user": True, "greenhouses": [house], "data_dir": world.settings.data_dir / "m"}
    world.settings = world.settings.model_copy(update=more)
    runtime = await world.boot(channels={"email": RecordingChannel()})
    runtime.workflow.db.never_wait()
    runtime.access_parts.locks.lock("alice", ["gh-01"])
    await beats(world, runtime, 2)
    return runtime


@pytest.mark.parametrize("locks", [False, True])
@pytest.mark.parametrize("seed", SEEDS)
async def test_random_device_tests_and_hand_sessions(world, idle_house, lock, seed, locks):
    runtime, numbers = idle_house, iter(range(1000))
    parts, before = runtime.access_parts, light(world)
    level = world.sim.config["device"]["light"]["mLevel"]

    async def pause(_seconds):
        for _ in range(8):  # not a time: a seed gives the same run every time
            await asyncio.sleep(0)

    parts.tests.sleep = pause

    def alice() -> Actor:
        now = world.clock.now()
        return Actor(kind="operator", id="alice", role="user", reauth_at=now)

    def set_fan():
        return parts.hand.set_level(
            "gh-01", Channel.FAN, 3, f"by-hand-{next(numbers):04}", "", alice()
        )

    choices = [
        lambda: parts.tests.run("gh-01", Channel.LIGHT, alice()),
        lambda: parts.hand.take("gh-01", alice()),
        lambda: parts.hand.back("gh-01", alice()),
        set_fan,
    ]
    reasons = await beside_the_ticks(world, runtime, lock, random.Random(seed), choices, locks)
    if parts.hand.open_session("SIMULATED") is not None:
        await parts.hand.back("gh-01", alice())
    await beats(world, runtime, 3)

    if not locks:
        assert UNNAMED not in reasons
    assert valid(runtime) == {runtime.workflow.idle_care.right}
    assert parts.tests.open_test("SIMULATED") is None
    tested = light(world)[len(before) :]
    assert set(tested) <= {100, level} and tested[-1:] in ([], [level])  # each test was undone
    assert written(world, "blower")[-1] == 10
