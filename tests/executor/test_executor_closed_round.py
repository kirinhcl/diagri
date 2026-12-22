"""A stage still live in a delivered round, as older versions could leave one: the executor goes on
governing it, and after a restart it waits, cared for, for a person."""

from growbridge.archive.models import Channel, RightKind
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
