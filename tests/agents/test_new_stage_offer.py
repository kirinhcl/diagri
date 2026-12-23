"""The protocol stage a model is told a run sheet stands for: an offered new stage is named as the
workflow then stores it, so a stage stopped to be redone is named again and a skipped one is not."""

from __future__ import annotations

import pytest
from dispatch_env import Env

from growbridge.agents.context import project_context
from growbridge.archive.db import Database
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


def _round(env) -> dict:
    task = env.task("planner", "ev-plan", input_refs=(f"round:{env.round_id}",))
    listed = project_context(env.workflow, env.control, "UTC", task, "en")["rounds"][0]
    assert listed["round_id"] == env.round_id
    return listed


def _name(env) -> str | None:
    return _round(env)["new_stage"]["stage_name"]


def _file(env) -> str:
    """File the offered stage under the offered ids; it is then listed under the offered name."""
    offer = _round(env)["new_stage"]
    ids = {"id": offer["run_sheet_id"], "experiment_id": offer["experiment_id"]}
    env.workflow.submit_run_sheet(env.round_id, env.sheet(offer["stage_id"], **ids), env.operator)
    listed = _round(env)["stages"][-1]
    assert (listed["stage_id"], listed["stage_name"]) == (offer["stage_id"], offer["stage_name"])
    return offer["stage_id"]


async def _start(env, stage_id: str) -> None:
    env.workflow.approve(stage_id, env.operator)
    await env.workflow.start_stage(stage_id, env.operator)


async def _stop(env, stage_id: str, choice: str) -> None:
    await env.workflow.stop_stage(stage_id, env.operator)
    await env.workflow.choose_after_stop(env.round_id, choice, env.operator)


async def test_a_stage_stopped_to_be_redone_is_named_again_each_time(env):
    for _ in range(4):  # more often than the protocol has stages
        stage = _file(env)
        await _start(env, stage)
        await _stop(env, stage, "redo")

        assert _name(env) == "vegetative"


async def test_the_listed_stages_say_which_stage_they_are(env):
    await _stop(env, _file(env), "redo")
    _file(env)
    _file(env)

    listed = [(row["stage_index"], row["stage_name"]) for row in _round(env)["stages"]]

    assert listed == [(1, "vegetative"), (1, "vegetative"), (2, "flowering")]


async def test_the_redone_stage_is_named_while_later_ones_are_already_filed(env):
    first = _file(env)
    _file(env)
    _file(env)
    await _start(env, first)
    await _stop(env, first, "redo")

    assert _name(env) == "vegetative"


async def test_a_skipped_stage_with_a_later_one_filed_gives_the_one_after(env):
    first = _file(env)
    _file(env)
    await _start(env, first)
    await _stop(env, first, "next")

    assert _name(env) == "ripening"


async def test_a_single_stage_protocol_names_its_stage_when_redone(env):
    _use_protocol(env, ("vegetative",))
    await _stop(env, _file(env), "redo")

    assert _name(env) == "vegetative"
    _file(env)


async def test_a_protocol_without_stages_gives_no_name(env):
    _use_protocol(env, ())
    assert _name(env) is None

    await _stop(env, _file(env), "redo")

    assert _name(env) is None
    _file(env)


async def _stop_both(env, order: tuple[int, int], choice: str) -> None:
    """File two stages, start the first, stop both in ``order`` and choose once for both."""
    filed = (_file(env), _file(env))
    await _start(env, filed[0])
    await env.workflow.stop_stage(filed[order[0]], env.operator)
    await _stop(env, filed[order[1]], choice)


@pytest.mark.parametrize(
    ("order", "choice", "name"),
    [
        ((0, 1), "next", "vegetative"),  # the choice was about the second: only that is skipped
        ((1, 0), "next", "flowering"),
        ((0, 1), "redo", "vegetative"),
        ((1, 0), "redo", "vegetative"),
    ],
)
async def test_one_choice_after_two_stops_is_about_the_last_one(env, order, choice, name):
    await _stop_both(env, order, choice)

    assert _name(env) == name


async def test_a_stage_filed_after_two_stops_keeps_its_name_when_redone(env):
    await _stop_both(env, (0, 1), "next")
    stage = _file(env)
    assert _name(env) == "ripening"

    await _stop(env, stage, "redo")

    assert _name(env) == "vegetative"


async def test_a_missing_filing_time_does_not_matter(env):
    stage = _file(env)
    env.db.execute("DELETE FROM wf_run_sheets WHERE stage_id = ?", (stage,))

    assert _name(env) == "flowering"


async def test_no_name_is_given_when_the_records_do_not_add_up(env):
    """A skip an earlier version stored without its choice: which stage it was is unknown."""
    stage = _file(env)
    await _start(env, stage)
    await _stop(env, stage, "next")
    env.db.execute("DELETE FROM wf_round_choices WHERE round_id = ?", (env.round_id,))

    assert _name(env) is None
    _file(env)  # filed all the same, and listed without a name
