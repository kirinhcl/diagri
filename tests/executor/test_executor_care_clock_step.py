"""Care follows the stage that was started last, also when the wall clock was set back between two
starts, so that the earlier stage has the later start time."""

import pytest
from executor_helpers import STAGE, care_rules

from growbridge.archive.models import CareRule, Channel, RightKind, RuleAction, TimedAction

HOUR = 3600
NEXT = "stage-2"
NEXT_LIGHT = 30  # its care level in the daytime; the first stage's is 60
IDLE = (RuleAction(channel=Channel.LIGHT, level=0),)


def dim_care() -> tuple[CareRule, ...]:
    steps = (
        TimedAction(id="care-on", channel=Channel.LIGHT, at="06:00", level=NEXT_LIGHT),
        TimedAction(id="care-off", channel=Channel.LIGHT, at="22:00", level=0),
    )
    return (CareRule(id="care-dim", channel=Channel.LIGHT, schedule=steps),)


async def two_stages(rig, step: float) -> None:
    """The second stage is started after the wall clock was moved by ``step`` seconds."""
    await rig.start(stages=("vegetative", "flowering"), care_rules=care_rules())
    await rig.tick()
    rig.clock.advance(60)
    rig.clock.jump(step)
    await rig.refresh()
    await rig.start_next_stage(NEXT, care_rules=dim_care(), experiment_id=f"experiment-{NEXT}")
    first, second = rig.svc.store.stage(STAGE), rig.svc.store.stage(NEXT)
    assert (second.started_at < first.started_at) is (step < 0)


async def runtime_step(rig):
    """What the runtime does in each step: care rights first, then the executor."""
    await rig.svc.restore_care()
    await rig.pass_time(5)
    return await rig.tick()


@pytest.mark.parametrize("step", [0, -2 * HOUR], ids=["steady", "set back"])
async def test_care_follows_the_stage_started_last(rig, step):
    await two_stages(rig, step)
    await rig.svc.stop_stage(NEXT, rig.op)

    report = await runtime_step(rig)

    assert (await rig.levels())[Channel.LIGHT] == NEXT_LIGHT
    assert [rig.control.receipt(sent).stage_id for sent in report.writes] == [NEXT]
    assert rig.svc.store.stage(STAGE).care_right is None  # the earlier one gets no care back


@pytest.mark.parametrize("step", [0, -2 * HOUR], ids=["steady", "set back"])
async def test_care_follows_the_stage_started_last_over_a_restart(rig, step):
    await two_stages(rig, step)
    await rig.svc.stop_stage(NEXT, rig.op)
    await rig.control.startup()  # every write right of the last process is void
    await rig.svc.on_restart()

    await runtime_step(rig)

    assert (await rig.levels())[Channel.LIGHT] == NEXT_LIGHT
    assert rig.svc.store.stage(STAGE).care_right is None
    assert rig.svc.store.stage(NEXT).care_right is not None


async def test_a_running_stage_is_never_idle_after_the_clock_was_set_back(make_rig):
    """The earlier stage was released; its later start time must not make the device idle."""
    rig = await make_rig(idle_levels=IDLE)
    await rig.start(stages=("vegetative", "flowering"))
    await rig.svc.stop_stage(STAGE, rig.op)
    rig.svc.store.release_care_of_device(rig.control.device_id)
    await rig.svc.choose_after_stop(rig.round_id, "next", rig.op)
    rig.clock.jump(-2 * HOUR)
    await rig.refresh()
    second = rig.sheet(id="sheet-2", stage_id=NEXT, experiment_id="experiment-2")
    rig.svc.submit_run_sheet(rig.round_id, second, rig.op)
    rig.svc.approve(NEXT, rig.op)
    care = (await rig.svc.start_stage(NEXT, rig.op)).care_right

    await runtime_step(rig)

    assert rig.svc.active_stage().stage_id == NEXT
    assert rig.svc.idle_runtime() is None
    assert rig.svc.idle_care.right is None  # none was granted next to the stage's care
    live = rig.control.right(care)
    assert live.kind is RightKind.CARE and live.revoked_at is None
