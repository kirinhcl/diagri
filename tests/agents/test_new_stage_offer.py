"""The protocol stage an offered new stage is named after: the first one that no run sheet of the
round stands for, so a stage stopped to be redone is named again, and a skipped one is not."""

from __future__ import annotations

import pytest
from dispatch_env import Env

from growbridge.agents.context import project_context
from growbridge.archive.db import Database
from growbridge.ports import StageEvent, StageEventKind
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol

STAGES = ("vegetative", "flowering", "ripening")


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "offer.db")
    env = Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    _use_protocol(env, STAGES)
    yield env
    db.close()


def _use_protocol(env, stages: tuple[str, ...]) -> None:
    """A new round of a protocol with these stages."""
    env.protocol = make_protocol(
        id=f"protocol-of-{len(stages)}", project_id=env.project_id, stages=stages
    )
    env.workflow.save_protocol(env.protocol, env.operator)
    env.round_id = env.workflow.create_round(env.project_id, env.protocol.id, env.operator)


def _new_stage(env) -> dict:
    task = env.task("planner", "ev-plan", input_refs=(f"round:{env.round_id}",))
    listed = project_context(env.workflow, env.control, "UTC", task, "en")["rounds"][0]
    assert listed["round_id"] == env.round_id
    return listed["new_stage"]


def _file(env) -> str:
    """File the offered stage under the offered ids, which must be new; its stage id."""
    offer = _new_stage(env)
    store = env.workflow.store
    assert store.find_stage(offer["stage_id"]) is None
    assert store.run_sheet_digest(offer["run_sheet_id"], offer["run_sheet_version"]) is None
    ids = {"id": offer["run_sheet_id"], "experiment_id": offer["experiment_id"]}
    env.workflow.submit_run_sheet(env.round_id, env.sheet(offer["stage_id"], **ids), env.operator)
    env.clock.advance(1)  # what follows happens later than the filing
    return offer["stage_id"]


async def _start(env, stage_id: str) -> None:
    env.workflow.approve(stage_id, env.operator)
    await env.workflow.start_stage(stage_id, env.operator)


async def _stop(env, stage_id: str, choice: str) -> None:
    await env.workflow.stop_stage(stage_id, env.operator)
    await env.workflow.choose_after_stop(env.round_id, choice, env.operator)
    env.clock.advance(1)


async def _end(env, stage_id: str) -> None:
    for kind, detail in (
        (StageEventKind.END_CONDITION_MET, {}),
        (StageEventKind.END_ACTIONS, {"confirmed": True}),
    ):
        event = StageEvent(
            kind=kind,
            stage_id=stage_id,
            event_id=f"ev-{stage_id}-{kind.value}",
            at=env.clock.now(),
            detail=detail,
        )
        await env.workflow.report(event)
    env.clock.advance(1)


async def test_stages_filed_ahead_are_named_in_the_protocols_order(env):
    names = []
    for _ in STAGES:
        names.append(_new_stage(env)["stage_name"])
        _file(env)

    assert names == list(STAGES)


async def test_a_stage_stopped_to_be_redone_is_named_again_each_time(env):
    for _ in range(4):  # more often than the protocol has stages
        stage = _file(env)
        await _start(env, stage)
        await _stop(env, stage, "redo")

        assert _new_stage(env)["stage_name"] == "vegetative"


async def test_the_stage_after_a_redone_one_is_the_protocols_next(env):
    await _stop(env, _file(env), "redo")
    _file(env)

    assert _new_stage(env)["stage_name"] == "flowering"


async def test_a_revoked_stage_is_named_again(env):
    stage = _file(env)
    env.workflow.approve(stage, env.operator)
    env.workflow.revoke_approval(stage, env.operator)
    await env.workflow.choose_after_stop(env.round_id, "redo", env.operator)

    assert _new_stage(env)["stage_name"] == "vegetative"


async def test_a_skipped_stage_is_not_named_again(env):
    stage = _file(env)
    await _start(env, stage)
    await _stop(env, stage, "next")

    assert _new_stage(env)["stage_name"] == "flowering"


async def test_an_ended_stage_is_followed_by_the_protocols_next(env):
    stage = _file(env)
    await _start(env, stage)
    await _end(env, stage)

    assert _new_stage(env)["stage_name"] == "flowering"


async def test_a_later_stage_is_redone_under_its_own_name(env):
    first = _file(env)
    await _start(env, first)
    await _end(env, first)
    await _stop(env, _file(env), "redo")

    assert _new_stage(env)["stage_name"] == "flowering"


async def test_the_redone_stage_is_named_while_later_ones_are_already_filed(env):
    first = _file(env)
    _file(env)
    _file(env)
    await _start(env, first)
    await _stop(env, first, "redo")

    assert _new_stage(env)["stage_name"] == "vegetative"


async def test_a_skipped_stage_with_a_later_one_filed_gives_the_one_after(env):
    first = _file(env)
    _file(env)
    await _start(env, first)
    await _stop(env, first, "next")

    assert _new_stage(env)["stage_name"] == "ripening"


async def test_a_single_stage_protocol_names_its_stage_when_redone(env):
    _use_protocol(env, ("vegetative",))
    stage = _file(env)
    await _start(env, stage)
    await _stop(env, stage, "redo")

    assert _new_stage(env)["stage_name"] == "vegetative"
    _file(env)


async def test_a_protocol_without_stages_gives_no_name(env):
    _use_protocol(env, ())
    assert _new_stage(env)["stage_name"] is None

    await _stop(env, _file(env), "redo")

    assert _new_stage(env)["stage_name"] is None
    _file(env)


async def _stop_both(env, order: tuple[int, int], choice: str) -> None:
    """File two stages, start the first, stop both in ``order`` and choose once for both."""
    filed = (_file(env), _file(env))
    await _start(env, filed[0])
    await env.workflow.stop_stage(filed[order[0]], env.operator)
    env.clock.advance(1)
    await _stop(env, filed[order[1]], choice)


@pytest.mark.parametrize(
    ("order", "choice", "name"),
    [
        ((0, 1), "next", None),  # recorded for the second: was the first skipped, or both?
        ((1, 0), "next", "flowering"),
        ((0, 1), "redo", "vegetative"),
        ((1, 0), "redo", "vegetative"),
    ],
)
async def test_one_choice_after_two_stops_names_a_stage_only_when_it_is_clear(
    env, order, choice, name
):
    await _stop_both(env, order, choice)

    assert _new_stage(env)["stage_name"] == name


async def test_a_stage_filed_without_a_name_gets_none_when_redone(env):
    await _stop_both(env, (0, 1), "next")
    unnamed = _file(env)
    assert _new_stage(env)["stage_name"] == "ripening"  # whichever of the two it stood for

    await _stop(env, unnamed, "redo")

    assert _new_stage(env)["stage_name"] is None


async def test_a_new_version_of_a_run_sheet_keeps_the_stages_place(env):
    first, second = _file(env), _file(env)
    await _start(env, first)
    await _stop(env, first, "redo")
    stage = env.workflow.store.stage(second)
    fields = {"id": stage.run_sheet_id, "experiment_id": stage.experiment_id}
    env.workflow.submit_run_sheet(
        env.round_id, env.sheet(second, version=2, **fields), env.operator
    )
    assert env.workflow.store.stage(second).run_sheet_version == 2

    assert _new_stage(env)["stage_name"] == "vegetative"


async def test_a_stage_filed_at_the_instant_of_the_stop_takes_the_freed_place(env):
    await env.workflow.stop_stage(_file(env), env.operator)
    await env.workflow.choose_after_stop(env.round_id, "redo", env.operator)
    _file(env)  # the clock has not moved since the stop

    assert _new_stage(env)["stage_name"] == "flowering"


async def test_no_name_is_given_when_a_stage_has_no_stored_filing(env):
    stage = _file(env)
    env.db.execute("DELETE FROM wf_run_sheets WHERE stage_id = ?", (stage,))

    assert _new_stage(env)["stage_name"] is None


async def test_no_name_is_given_when_the_records_do_not_add_up(env):
    """A skip an earlier version stored without its choice: which stage it was is unknown."""
    stage = _file(env)
    await _start(env, stage)
    await _stop(env, stage, "next")
    env.db.execute("DELETE FROM wf_round_choices WHERE round_id = ?", (env.round_id,))

    assert _new_stage(env)["stage_name"] is None
