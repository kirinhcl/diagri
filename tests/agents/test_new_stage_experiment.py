"""The experiment id a round's next run sheet is offered is one the workflow accepts: an
experiment runs in one round, also in a round an earlier version stored with another's."""

from __future__ import annotations

import pytest
from dispatch_env import Env

from growbridge.agents.context import project_context
from growbridge.archive.db import Database
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol

SHARED = "experiment-stage-1"


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "offer.db")
    env = Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    # a round takes one run sheet for each stage: at most two filed here and the offered one
    env.protocol = make_protocol(
        id="protocol-three-stages",
        project_id=env.project_id,
        stages=("vegetative", "flowering", "ripening"),
    )
    env.workflow.save_protocol(env.protocol, env.operator)
    env.round_id = env.workflow.create_round(env.project_id, env.protocol.id, env.operator)
    yield env
    db.close()


def _submit(env, round_id: str, stage_id: str, **fields) -> None:
    env.workflow.submit_run_sheet(round_id, env.sheet(stage_id, **fields), env.operator)


def _offer(env, round_id: str) -> str:
    """The offered experiment id, after the workflow has accepted a new stage under it."""
    task = env.task("planner", "ev-plan", input_refs=(f"round:{round_id}",))
    listed = project_context(env.workflow, env.control, "UTC", task, "en")["rounds"][0]
    assert listed["round_id"] == round_id
    offered = listed["new_stage"]["experiment_id"]
    _submit(env, round_id, "stage-offered", experiment_id=offered)
    return offered


def _stored_in_two_rounds(env) -> str:
    """The second round, whose first stage has the first round's experiment, as an earlier
    version stored it."""
    _submit(env, env.round_id, "stage-1")
    second = env.round_at(2)
    _submit(env, second, "stage-2")
    sheet = env.sheet("stage-2", experiment_id=SHARED)
    env.db.execute(
        "UPDATE wf_run_sheets SET digest = ?, body = ? WHERE id = ?",
        (sheet.digest(), sheet.model_dump_json(), sheet.id),
    )
    env.db.execute("UPDATE wf_stages SET experiment_id = ? WHERE stage_id = 'stage-2'", (SHARED,))
    assert env.workflow.store.round_ids_of_experiment(SHARED) == (env.round_id, second)
    return second


def test_a_round_with_a_shared_experiment_is_offered_a_fresh_one(env):
    second = _stored_in_two_rounds(env)

    assert _offer(env, second) == f"exp-{second}"


def test_a_later_stage_with_the_rounds_own_experiment_gives_the_offer(env):
    second = _stored_in_two_rounds(env)
    _submit(env, second, "stage-3", experiment_id="own")

    assert _offer(env, second) == "own"


def test_a_fresh_id_that_another_round_uses_is_not_offered(env):
    second = env.round_at(2)
    _submit(env, env.round_id, "stage-1", experiment_id=f"exp-{second}")
    _submit(env, env.round_id, "stage-1b", experiment_id=f"exp-{second}-2")

    assert _offer(env, second) == f"exp-{second}-3"


def test_a_normal_round_keeps_its_first_experiment(env):
    _submit(env, env.round_id, "stage-1", experiment_id="first")
    _submit(env, env.round_id, "stage-2", experiment_id="later")

    assert _offer(env, env.round_id) == "first"
