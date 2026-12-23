"""A stage still live in a delivered round, as older versions could leave one: the executor goes on
governing it, and after a restart it waits, cared for, for a person."""

import asyncio

from growbridge.archive.models import Channel, RightKind
from growbridge.control.priority_gate import URGENT
from growbridge.ports import StageEventKind
from growbridge.workflow.states import RoundState


def deliver(rig) -> None:
    rig.svc.store.update_round(rig.round_id, state=RoundState.DELIVERED)


async def test_executor_runs_the_stage_of_a_delivered_round_to_its_end(rig):
    await rig.start(duration_seconds=16 * 3600)  # from 10:00
    deliver(rig)

    await rig.tick()
    assert (await rig.levels())[Channel.LIGHT] == 60

    await rig.at("22:01")
    await rig.tick()
    assert (await rig.levels())[Channel.LIGHT] == 0  # the run sheet's evening action
    assert rig.state() == "running"

    await rig.at("02:01", "2027-01-16")
    report = await rig.tick()
    assert StageEventKind.END_ACTIONS in report.reported
    assert rig.state() == "ended"
    assert rig.svc.round_state(rig.round_id) is RoundState.DELIVERED

    written = len(rig.writes())
    await rig.at("06:30", "2027-01-16")
    await rig.tick()
    assert len(rig.writes()) == written  # care stops with a delivered round, as before


async def test_abort_leaves_no_right_of_a_start_that_waited_for_the_same_write(rig):
    """With the real control service: a device write is on its way while stage 2 starts and the
    round is aborted, so both wait for its receipt, the start first."""
    await rig.start(stages=("vegetative", "flowering"), duration_seconds=3600)
    await rig.tick()
    await rig.pass_time(3601)
    await rig.tick()
    assert rig.state() == "ended"
    second = rig.sheet(id="sheet-2", stage_id="stage-2", experiment_id="experiment-2")
    rig.svc.submit_run_sheet(rig.round_id, second, rig.op)
    rig.svc.approve("stage-2", rig.op)

    async with rig.control.gate.acquire(URGENT):
        starting = asyncio.create_task(rig.svc.start_stage("stage-2", rig.op))
        await asyncio.sleep(0)
        aborting = asyncio.create_task(rig.svc.abort_round(rig.round_id, rig.op))
        await asyncio.sleep(0)
    started = await starting
    assert await aborting is RoundState.ABORTED

    assert started.right_number is not None and rig.state("stage-2") == "stopped"
    for number in (started.right_number, started.care_right):
        assert rig.control.right(number).revoked_at is not None
    rig.round_id = rig.svc.create_round(rig.project_id, "protocol-1", rig.op)
    third = rig.sheet(id="sheet-3", stage_id="stage-3", experiment_id="experiment-3")
    rig.svc.submit_run_sheet(rig.round_id, third, rig.op)
    rig.svc.approve("stage-3", rig.op)
    assert (await rig.svc.start_stage("stage-3", rig.op)).state.value == "running"


async def test_executor_after_a_restart_only_cares_for_the_stage_of_a_delivered_round(rig):
    await rig.start()
    await rig.tick()
    deliver(rig)
    await rig.at("23:00")

    await rig.control.startup()
    await rig.svc.on_restart()
    await rig.refresh()
    await rig.svc.try_exit_recovery("stage-1")

    stage = rig.svc.stage("stage-1")
    assert stage.state.value == "paused" and stage.right_number is None
    care = rig.control.right(stage.care_right)
    assert care.kind is RightKind.CARE and care.revoked_at is None
    assert rig.svc.auto_resume_reason_for("stage-1") is None

    await rig.at("06:30", "2027-01-16")
    await rig.tick()

    assert rig.state() == "paused"
    assert (await rig.levels())[Channel.LIGHT] == 60  # the care rule keeps the plants lit
