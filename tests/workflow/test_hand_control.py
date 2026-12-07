"""Hand sessions: the lock holder takes an idle greenhouse's devices by hand (design 2026-12-07)."""

import pytest
from hand_support import make_hand_rig

from growbridge.archive.models import Channel, RightKind
from growbridge.ports import Denied
from growbridge.sim.control import WritingFakeControl
from growbridge.sim.fixtures import DEVICE

ALL = (Channel.LIGHT, Channel.EXHAUST, Channel.FAN, Channel.PUMP)


@pytest.fixture
def control(clock):
    return WritingFakeControl(clock)


@pytest.fixture
def rig(world):
    return make_hand_rig(world)


async def refused_take(rig, greenhouse="gh-01", actor=None) -> Denied:
    with pytest.raises(Denied) as error:
        await rig.hand.take(greenhouse, actor or rig.people.alice)
    return error.value


async def test_taking_hand_control_grants_a_hand_right_and_holds_idle_care(rig):
    rig.idle.restore()
    idle_right = rig.idle.right

    session = await rig.hand.take("gh-01", rig.people.alice)

    right = rig.control.right(session.right_number)
    assert right is not None and right.kind is RightKind.HAND
    assert (right.operator, right.device_id, right.channels) == ("alice", DEVICE, ALL)
    where = (session.greenhouse_id, session.device_id, session.operator)
    assert where == ("gh-01", DEVICE, "alice")
    assert (idle_right, "hand control") in rig.control.handovers
    assert rig.idle.runtime() is None
    rig.idle.restore()
    assert rig.idle.right == idle_right  # nothing granted while the session holds idle care
    assert rig.hand.open_session(DEVICE) == session
    event = rig.people.locks.events()[0]
    assert (event["action"], event["actor"], event["greenhouse_id"]) == ("hand", "alice", "gh-01")


async def test_taking_twice_returns_the_open_session(rig):
    first = await rig.hand.take("gh-01", rig.people.alice)

    second = await rig.hand.take("gh-01", rig.people.alice)

    assert second == first
    assert rig.control.granted(RightKind.HAND) == [first.right_number]


async def test_hand_back_ends_the_session_and_idle_care_returns(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    ended = await rig.hand.back("gh-01", rig.people.alice)

    assert ended.session_id == session.session_id
    assert (ended.end_reason, ended.ended_by) == ("hand_back", "alice")
    assert ended.ended_at is not None
    assert rig.control.right(session.right_number) is None
    assert rig.hand.open_session(DEVICE) is None
    rig.idle.restore()
    assert rig.idle.runtime() is not None
    event = rig.people.locks.events()[0]
    assert (event["action"], event["actor"], event["note"]) == ("hand_back", "alice", "hand_back")


async def test_hand_back_without_a_session_is_refused(rig):
    with pytest.raises(Denied) as error:
        await rig.hand.back("gh-01", rig.people.alice)

    assert error.value.reason == "hand_not_taken"
    assert error.value.params == {"greenhouse_id": "gh-01"}


async def test_hand_back_by_another_user_is_refused(rig):
    await rig.hand.take("gh-01", rig.people.alice)

    with pytest.raises(Denied) as error:
        await rig.hand.back("gh-01", rig.people.bob)

    assert error.value.reason == "greenhouse_not_held"
    assert rig.hand.open_session(DEVICE) is not None


async def _bob(rig):
    return "gh-01", rig.people.bob


async def _other_device(rig):
    return "gh-02", rig.people.alice


async def _stage_running(rig):
    await rig.people.running()
    return "gh-01", rig.people.alice


async def _round_aborted(rig):
    await rig.people.running()
    await rig.world.svc.abort_round(rig.world.round_id, rig.people.alice)
    return "gh-01", rig.people.alice


async def _test_unsettled(rig):
    rig.control.fail_restore = True
    await rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice)
    return "gh-01", rig.people.alice


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (_bob, "greenhouse_not_held"),
        (_other_device, "devices_not_local"),
        (_stage_running, "devices_stage_running"),
        (_round_aborted, "devices_not_idle"),
        (_test_unsettled, "device_test_unsettled"),
    ],
)
async def test_take_refusals(rig, setup, reason):
    greenhouse, actor = await setup(rig)
    rig.idle.restore()

    error = await refused_take(rig, greenhouse, actor)

    assert error.reason == reason
    assert rig.control.granted(RightKind.HAND) == []
    assert rig.hand.open_session(DEVICE) is None
    if reason == "devices_stage_running":
        assert error.params == {"greenhouse_id": "gh-01", "stage_id": "stage-1"}


async def test_take_refused_while_another_operator_has_a_session(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)
    # a session left by someone else (the lock changed hands without its release ending it)
    rig.world.db.execute(
        "UPDATE hand_controls SET operator = 'carol' WHERE session_id = ?", (session.session_id,)
    )

    error = await refused_take(rig)

    assert error.reason == "hand_taken"
    assert rig.control.granted(RightKind.HAND) == [session.right_number]


async def test_a_refused_grant_leaves_idle_care_running(rig, monkeypatch):
    rig.idle.restore()

    def refuse(*_args, **_kwargs):
        raise Denied("controls_disabled", "simulated refusal", reason="controls_disabled")

    monkeypatch.setattr(rig.control, "grant", refuse)
    error = await refused_take(rig)
    monkeypatch.undo()

    assert error.reason == "controls_disabled"
    assert rig.hand.open_session(DEVICE) is None
    rig.idle.restore()
    assert rig.idle.runtime() is not None


async def test_release_hands_back(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    await rig.hand.end_for_release(DEVICE, "alice")

    ended = rig.hand.record(session.session_id)
    assert ended is not None
    assert (ended.end_reason, ended.ended_by) == ("release", "alice")
    assert rig.control.right(session.right_number) is None
    assert rig.hand.open_session(DEVICE) is None


async def test_release_without_a_session_does_nothing(rig):
    await rig.hand.end_for_release(DEVICE, "alice")

    assert rig.people.locks.events()[0]["action"] == "lock"


async def test_a_lost_right_ends_the_session_and_idle_care_returns(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)
    rig.control.bump_recovery("restart")

    await rig.hand.resume()

    ended = rig.hand.record(session.session_id)
    assert ended is not None and (ended.end_reason, ended.ended_by) == ("right_lost", None)
    rig.idle.restore()
    assert rig.idle.runtime() is not None
    event = rig.people.locks.events()[0]
    assert (event["action"], event["note"]) == ("hand_back", "right_lost")


async def test_resume_leaves_a_valid_session_alone(rig):
    session = await rig.hand.take("gh-01", rig.people.alice)

    await rig.hand.resume()

    assert rig.hand.open_session(DEVICE) == session
