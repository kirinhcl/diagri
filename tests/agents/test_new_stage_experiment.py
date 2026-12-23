"""What a round's next run sheet is offered is what the workflow accepts: an experiment runs in
one round, also in a round an earlier version stored with another's, and a round with no stage
left is offered no new one."""

from __future__ import annotations

import pytest
from dispatch_env import Env

from growbridge.agents.context import project_context
from growbridge.agents.roles import PLANNER
from growbridge.archive.db import Database
from growbridge.ports import Denied, StageEvent, StageEventKind
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow.states import RoundState, StageState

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


# --- whether a new stage is offered at all -----------------------------------------------------


def _new_stage(env) -> dict | None:
    task = env.task("planner", "ev-plan", input_refs=(f"round:{env.round_id}",))
    listed = project_context(env.workflow, env.control, "UTC", task, "en")["rounds"][0]
    assert listed["round_id"] == env.round_id
    return listed.get("new_stage")


def _offer_as_submitted(env) -> str:
    """ "offered" once a new stage under the offered ids is saved; with no offer, the reason the
    workflow gives for refusing one."""
    offer = _new_stage(env)
    if offer is None:
        with pytest.raises(Denied) as caught:
            _submit(env, env.round_id, "stage-beyond")
        return caught.value.reason
    ids = {"id": offer["run_sheet_id"], "experiment_id": offer["experiment_id"]}
    _submit(env, env.round_id, offer["stage_id"], **ids)
    return "offered"


async def _run(env) -> None:
    _submit(env, env.round_id, "stage-1")
    env.workflow.approve("stage-1", env.operator)
    await env.workflow.start_stage("stage-1", env.operator)


async def _stop_then(env, choice: str) -> None:
    await env.workflow.stop_stage("stage-1", env.operator)
    await env.workflow.choose_after_stop(env.round_id, choice, env.operator)


async def _untouched(env) -> None:
    pass


async def _one_filed(env) -> None:
    _submit(env, env.round_id, "stage-1")


async def _all_filed(env) -> None:
    for number in (1, 2, 3):
        _submit(env, env.round_id, f"stage-{number}")


async def _stopped(env) -> None:
    await _run(env)
    await _stop_then(env, "redo")


async def _stopped_in_a_full_round(env) -> None:
    await _run_with_the_rest_filed(env)
    await _stop_then(env, "redo")


async def _run_with_the_rest_filed(env) -> None:
    _submit(env, env.round_id, "stage-2")
    _submit(env, env.round_id, "stage-3")
    await _run(env)


async def _skipped(env) -> None:
    await _run(env)
    await _stop_then(env, "next")


async def _ended(env) -> None:
    await _run(env)
    for kind, detail in (
        (StageEventKind.END_CONDITION_MET, {}),
        (StageEventKind.END_ACTIONS, {"confirmed": True}),
    ):
        event = StageEvent(
            kind=kind,
            stage_id="stage-1",
            event_id=f"ev-{kind.value}",
            at=env.clock.now(),
            detail=detail,
        )
        await env.workflow.report(event)
    assert env.workflow.stage("stage-1").state is StageState.ENDED


async def _all_done(env) -> None:
    env.workflow.store.update_round(env.round_id, state=RoundState.STAGE_REVIEW, stages_done=3)


async def _no_stages(env) -> None:
    env.protocol = make_protocol(id="protocol-no-stages", project_id=env.project_id, stages=())
    env.workflow.save_protocol(env.protocol, env.operator)
    env.round_id = env.workflow.create_round(env.project_id, env.protocol.id, env.operator)


@pytest.mark.parametrize(
    ("prepare", "places"),
    [
        (_untouched, 3),
        (_one_filed, 2),
        (_all_filed, 0),
        (_stopped, 3),
        (_stopped_in_a_full_round, 1),
        (_skipped, 2),
        (_ended, 2),
        (_all_done, 0),
        (_no_stages, 1),
    ],
)
async def test_a_new_stage_is_offered_exactly_while_submitting_one_is_accepted(
    env, prepare, places
):
    await prepare(env)

    offers = [_offer_as_submitted(env) for _ in range(places + 1)]

    assert offers == ["offered"] * places + ["round_stages_full"]


async def _revoked(env) -> None:
    _submit(env, env.round_id, "stage-1")
    env.workflow.approve("stage-1", env.operator)
    env.workflow.revoke_approval("stage-1", env.operator)


async def _revoked_with_another_filed(env) -> None:
    _submit(env, env.round_id, "stage-2")
    await _revoked(env)


async def _stopped_before_its_start(env) -> None:
    _submit(env, env.round_id, "stage-1")
    await env.workflow.stop_stage("stage-1", env.operator)


async def _stopped_without_a_choice(env) -> None:
    await _run(env)
    await env.workflow.stop_stage("stage-1", env.operator)


async def _sent_to_verification(env) -> None:
    await _run(env)
    await _stop_then(env, "verify")


@pytest.mark.parametrize(
    ("prepare", "state"),
    [
        (_revoked, RoundState.STAGE_REVIEW),
        (_revoked_with_another_filed, RoundState.STAGE_REVIEW),
        (_stopped_before_its_start, RoundState.STAGE_REVIEW),
        (_stopped_without_a_choice, RoundState.STAGE_RUNNING),
        (_run, RoundState.STAGE_RUNNING),
        (_sent_to_verification, RoundState.DATA_VERIFICATION),
    ],
)
async def test_no_new_stage_is_offered_while_the_round_accepts_no_run_sheet(env, prepare, state):
    await prepare(env)

    assert env.workflow.store.round(env.round_id).state is state
    assert _offer_as_submitted(env) == "round_not_accepting_run_sheets"


async def test_a_new_stage_is_offered_again_once_the_operator_has_chosen(env):
    await _revoked(env)
    assert _new_stage(env) is None

    await env.workflow.choose_after_stop(env.round_id, "redo", env.operator)

    assert _offer_as_submitted(env) == "offered"


def _file_offered(env) -> str:
    """File a new stage under the offered ids, which nothing has yet; its stage id."""
    offer = _new_stage(env)
    store = env.workflow.store
    assert store.find_stage(offer["stage_id"]) is None
    assert store.run_sheet_digest(offer["run_sheet_id"], offer["run_sheet_version"]) is None
    assert _offer_as_submitted(env) == "offered"
    return offer["stage_id"]


@pytest.mark.parametrize("stages", [("vegetative",), ()])
async def test_the_ids_offered_for_a_redone_stage_are_new_each_time(env, stages):
    env.protocol = make_protocol(id="protocol-redone", project_id=env.project_id, stages=stages)
    env.workflow.save_protocol(env.protocol, env.operator)
    env.round_id = env.workflow.create_round(env.project_id, env.protocol.id, env.operator)

    for _ in range(3):
        await env.workflow.stop_stage(_file_offered(env), env.operator)
        await env.workflow.choose_after_stop(env.round_id, "redo", env.operator)

    _file_offered(env)


# --- the name of the offered stage -------------------------------------------------------------


def test_stages_filed_ahead_are_named_in_the_protocols_order(env):
    names = []
    for _ in env.protocol.stages:
        names.append(_new_stage(env)["stage_name"])
        _file_offered(env)

    assert names == ["vegetative", "flowering", "ripening"]


async def test_the_stage_after_an_ended_one_is_named(env):
    await _ended(env)

    assert _new_stage(env)["stage_name"] == "flowering"


@pytest.mark.parametrize(
    ("choice", "names"),
    [("redo", ("vegetative", "flowering")), ("next", ("flowering", "ripening"))],
)
async def test_the_stage_is_named_after_a_stop_too(env, choice, names):
    await _run(env)
    await _stop_then(env, choice)
    first = _new_stage(env)["stage_name"]

    _file_offered(env)

    assert (first, _new_stage(env)["stage_name"]) == names


def test_the_models_are_told_what_a_missing_name_means():
    text = " ".join(PLANNER.system.split())
    assert '"new_stage" whose "stage_name" is null' in text
    assert "do not guess it, say so to the operator" in text
