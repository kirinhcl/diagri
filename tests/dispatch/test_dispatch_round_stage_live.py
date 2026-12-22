"""A snapshot or a report does not move a round on while one of its stages is live, and the
planner is told why a further run sheet is refused."""

import json

import pytest
from test_dispatch_researcher import PUBLISH_FIELDS, _rounds, _running_stage

from growbridge.workflow.states import RoundState


async def _stage_in(env, state: RoundState) -> dict[str, str]:
    """Stage 1 running while its round is stored as ``state``; the refusal's params."""
    await _running_stage(env)
    env.workflow.store.update_round(env.round_id, state=state)
    return {"round_id": env.round_id, "stage_id": "stage-1", "state": "running"}


async def test_freezing_for_a_round_with_a_live_stage_freezes_nothing(env):
    params = await _stage_in(env, RoundState.DATA_VERIFICATION)

    refused = await env.refusal(
        "researcher", "freeze_dataset", stage_id="stage-1", round_id=env.round_id
    )

    assert (refused.code, refused.reason, refused.params) == ("state", "round_stage_live", params)
    assert env.archive.snapshots("experiment-stage-1") == ()
    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION
    assert env.workflow.stage("stage-1").state.value == "running"


async def test_publishing_for_a_round_with_a_live_stage_publishes_nothing(env):
    rounds, task = _rounds(env, values=(None, 4.0, 4.2, 5.5)), env.task("researcher")
    params = await _stage_in(env, RoundState.ANALYSIS)

    refused = await env.refusal(
        "researcher",
        "publish_research_report",
        task_id=task.id,
        protocol_id=env.protocol.id,
        snapshots=rounds,
        round_id=env.round_id,
        **PUBLISH_FIELDS,
    )

    assert (refused.code, refused.reason, refused.params) == ("state", "round_stage_live", params)
    assert env.archive.artifacts(task.id) == ()
    assert env.workflow.round_state(env.round_id) is RoundState.ANALYSIS
    assert env.workflow.stage("stage-1").state.value == "running"


@pytest.mark.parametrize("version", [1, 2])
async def test_the_planner_reads_which_stages_it_can_change(env, version):
    await env.invoke(
        "planner", "save_plan_draft", round_id=env.round_id, run_sheet=env.sheet_json()
    )

    outcome = await env.invoke(
        "planner",
        "save_plan_draft",
        round_id=env.round_id,
        run_sheet=env.sheet_json(stage_id="stage-2", version=version),
    )

    assert outcome.is_error
    assert outcome.content == (
        f"Error: denied (state): round {env.round_id} already has a run sheet for every stage it"
        " has left (1 in the protocol); to change one, file a higher version for the same stage id:"
        " stage-1"
    )
    store = env.workflow.store
    assert store.find_stage("stage-2") is None
    assert store.run_sheet_digest("sheet-stage-2", version) is None

    changed = await env.invoke(
        "planner", "save_plan_draft", round_id=env.round_id, run_sheet=env.sheet_json(version=3)
    )
    assert json.loads(changed.content)["saved"] is True
