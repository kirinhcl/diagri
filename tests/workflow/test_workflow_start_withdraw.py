"""A start that is not saved hands back every write right it had already been granted.

No stage names those rights, so one left valid would block the device until a restart. The
hand-back must therefore survive an impatient caller, and one that fails must not keep the rest.
"""

import asyncio

import pytest
from test_workflow_round_gates import next_stage_ready

from growbridge.archive.models import RightKind
from growbridge.ports import Denied

ROLLED_BACK = "state change rolled back"  # the reason of a hand-back after a refused save


def refuse_the_save(world):
    """The round starts waiting for a choice, so the transaction of the start is refused."""
    world.svc.revoke_approval("stage-3", world.op)


def handed_back(world):
    return [number for number, reason in world.control.handovers if reason == ROLLED_BACK]


def new_rights(world):
    """The stage and the care right granted to the refused start."""
    return [world.control.granted(kind)[-1] for kind in (RightKind.STAGE, RightKind.CARE)]


async def test_a_cancel_one_loop_turn_into_the_withdrawal_does_not_stop_it(world):
    await next_stage_ready(world)
    original = world.control.handover

    async def refused_and_cancelled(number, reason):
        world.control.handover = original
        refuse_the_save(world)
        await original(number, reason)
        # Nothing waits between here and the withdrawal, so the cancel arrives one loop turn
        # after it starts, before any of its hand-overs has run.
        asyncio.get_running_loop().call_soon(starting.cancel)

    world.control.handover = refused_and_cancelled
    starting = asyncio.create_task(world.svc.start_stage("stage-2", world.op))
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert sorted(handed_back(world)) == sorted(new_rights(world))
    assert world.control.live(RightKind.STAGE) == [] and world.control.live(RightKind.CARE) == []
    assert world.state("stage-2") == "pending_review"


async def test_a_cancel_while_the_handovers_wait_does_not_stop_them(world):
    await next_stage_ready(world)
    original, waiting, go_on = world.control.handover, asyncio.Event(), asyncio.Event()

    async def slow(number, reason):
        if reason == ROLLED_BACK:
            waiting.set()
            await go_on.wait()  # the right is still valid while an action is on its way
        else:
            refuse_the_save(world)
        await original(number, reason)

    world.control.handover = slow
    starting = asyncio.create_task(world.svc.start_stage("stage-2", world.op))
    await waiting.wait()
    starting.cancel()
    await asyncio.sleep(0)
    assert not starting.done()  # the cancel goes on only once all rights are back
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert sorted(handed_back(world)) == sorted(new_rights(world))
    assert world.control.live(RightKind.STAGE) == [] and world.control.live(RightKind.CARE) == []


@pytest.mark.parametrize(
    ("failing", "other"),
    [(RightKind.STAGE, RightKind.CARE), (RightKind.CARE, RightKind.STAGE)],
)
async def test_a_handover_that_fails_is_logged_and_does_not_keep_the_other(
    world, caplog, failing, other
):
    await next_stage_ready(world)
    original = world.control.handover

    async def one_fails(number, reason):
        if reason != ROLLED_BACK:
            refuse_the_save(world)
        elif world.control.rights[number].kind is failing:
            raise RuntimeError("device gone")
        else:
            await asyncio.sleep(0)  # still on its way when the other one fails
        await original(number, reason)

    world.control.handover = one_fails
    with pytest.raises(Denied) as caught:
        await world.svc.start_stage("stage-2", world.op)

    assert caught.value.reason == "round_awaiting_choice"  # not the failed hand-over
    kept = world.control.granted(failing)[-1]
    assert world.control.live(failing) == [kept] and world.control.live(other) == []
    logged = [r for r in caplog.records if "could not be handed back" in r.getMessage()]
    assert [record.args for record in logged] == [(kept,)]
    assert str(logged[0].exc_info[1]) == "device gone"
