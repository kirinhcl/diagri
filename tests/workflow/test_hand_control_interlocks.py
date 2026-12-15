"""Hand control and the rest of the greenhouse: stage starts, device tests, release, restart."""

import asyncio
from types import SimpleNamespace

import pytest
from access_support import REGISTRY
from device_test_support import calls
from hand_support import make_hand_rig

from growbridge.archive.models import Channel
from growbridge.ports import Denied
from growbridge.runtime_access import (
    AccessParts,
    build_access,
    device_test_step,
    wire_device_tests,
)
from growbridge.sim.control import WritingFakeControl
from growbridge.sim.fixtures import DEVICE
from growbridge.workflow.hand_control import HandControl
from growbridge.workflow.idle import IdleCare


@pytest.fixture
def control(clock):
    return WritingFakeControl(clock)


@pytest.fixture
def rig(world):
    rig = make_hand_rig(world)
    world.svc.hand_control = rig.people.locks.hand = rig.tests.hand = rig.hand
    return rig


def approved(rig) -> str:
    stage_id = rig.people.pending()
    rig.world.svc.approve(stage_id, rig.people.alice)
    return stage_id


async def test_a_stage_start_is_refused_while_hand_control_is_open(rig):
    stage_id = approved(rig)
    await rig.hand.take("gh-01", rig.people.alice)

    with pytest.raises(Denied) as error:
        await rig.world.svc.start_stage(stage_id, rig.people.alice)

    assert (error.value.reason, error.value.params) == ("hand_open", {"greenhouse_id": "gh-01"})
    assert rig.world.svc.store.stage(stage_id).started_at is None


async def test_a_stage_start_is_refused_while_hand_control_is_being_taken(rig):
    stage_id = approved(rig)
    rig.idle.restore()
    rig.control.handover_gate = asyncio.Event()
    taking = asyncio.create_task(rig.hand.take("gh-01", rig.people.alice))
    while not calls(rig, "handover_waiting"):
        await asyncio.sleep(0)

    with pytest.raises(Denied) as error:  # bounded: an unchecked start waits on the same gate
        await asyncio.wait_for(rig.world.svc.start_stage(stage_id, rig.people.alice), 2)

    assert error.value.reason == "hand_open"
    rig.control.handover_gate.set()
    assert (await taking).operator == "alice"


async def test_a_device_test_is_refused_while_hand_control_is_open(rig):
    await rig.hand.take("gh-01", rig.people.alice)
    row = next(row for row in rig.people.locks.overview() if row["id"] == "gh-01")

    with pytest.raises(Denied) as error:
        await rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice)

    assert error.value.reason == "hand_open"
    assert rig.tests.history("gh-01") == [] and calls(rig, "submit") == []
    assert rig.tests.testable(row, rig.people.alice) is False


async def test_release_ends_hand_control(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    await rig.people.locks.release("gh-01", "alice", plants_removed=True)

    ended = rig.hand.record(session.session_id)
    assert ended is not None and (ended.end_reason, ended.ended_by) == ("release", "alice")
    assert rig.control.right(session.right_number) is None
    assert rig.people.locks.holder_of_device(DEVICE) is None
    assert "hand_back" in [event["action"] for event in rig.people.locks.events()]


async def test_a_forced_release_ends_hand_control(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    await rig.people.locks.release("gh-01", "root", force=True, note="left on")

    ended = rig.hand.record(session.session_id)
    assert ended is not None and (ended.end_reason, ended.ended_by) == ("release", "root")


async def test_a_refused_release_keeps_hand_control(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    with pytest.raises(Denied):
        await rig.people.locks.release("gh-01", "alice")  # plants not confirmed removed

    assert rig.hand.open_session(DEVICE) == session


async def test_restart_ends_the_session_and_idle_care_resumes(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)
    parts = AccessParts(rig.people.locks, rig.people.access, rig.tests, rig.hand)
    rig.control.bump_recovery("restart")  # a restart revokes every right

    await device_test_step(parts)()

    ended = rig.hand.record(session.session_id)
    assert ended is not None and ended.end_reason == "right_lost"
    rig.idle.restore()
    assert rig.idle.runtime() is not None


def test_build_access_wires_hand_control(world, settings):
    multi = {"auto_research": True, "multi_user": True, "greenhouses": list(REGISTRY)}
    world.svc.idle_care = IdleCare(world.svc.store, world.control, DEVICE, ())
    settings = settings.model_copy(update=multi)

    parts = build_access(settings, world.db, world.clock, world.svc, world.control)

    assert parts is not None and isinstance(parts.hand, HandControl)
    assert parts.locks.hand is parts.hand and world.svc.hand_control is parts.hand
    assert parts.tests.hand is parts.hand and parts.hand.tests is parts.tests
    assert parts.hand.idle is world.svc.idle_care
    executor = SimpleNamespace(protected_channels=lambda: frozenset({Channel.FAN}))
    runtime = SimpleNamespace(alert=lambda *a, **k: None, resolve_alert=lambda *a: None)
    wire_device_tests(parts, executor, runtime)
    assert parts.hand.protected is executor.protected_channels
