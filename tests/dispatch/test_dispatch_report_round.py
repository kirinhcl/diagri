"""A report's rounds come from the workflow, never from the model: the round decides which
treatment every measurement counts for, so a wrong label would turn the effect around."""

import pytest
from test_dispatch_researcher import (
    PUBLISH_FIELDS,
    VALUES,
    _experiment,
    _measurement,
    _publish,
    _report,
    _rounds,
    _samples,
)

from growbridge.archive import snapshot as snapshots
from growbridge.sim.clock import START
from growbridge.sim.fixtures import make_protocol

SWAPPED = {1: 2, 2: 1, 3: 4, 4: 3}


async def _refusal(env, rounds: list[dict], **extra):
    task = env.task("researcher")
    fields = {"protocol_id": env.protocol.id, **PUBLISH_FIELDS, **extra}
    exc = await env.refusal(
        "researcher", "publish_research_report", task_id=task.id, snapshots=rounds, **fields
    )
    assert env.archive.artifacts(task.id) == ()  # a refused report publishes nothing
    return exc


def _frozen(env, name: str, value: float) -> str:
    """Samples and one measurement of an experiment whose stage exists already, frozen."""
    _samples(env, name)
    env.archive.add_measurement(_measurement(name, value, f"m-{name}"))
    return snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2).id


def _file_sheet(env, round_id: str, name: str, stage_id: str, **fields) -> None:
    sheet = env.sheet(stage_id, experiment_id=name, **fields)
    env.workflow.submit_run_sheet(round_id, sheet, env.operator)


def _store_in_two_rounds(env, name: str, first: int, second: int) -> None:
    """Experiment ``name`` with a stage in each of two rounds: the workflow refuses the second
    sheet now, so the second stage gets the id as an earlier version would have stored it."""
    _file_sheet(env, env.round_at(first), name, "stage-a")
    _file_sheet(env, env.round_at(second), f"{name}-other", "stage-b")
    env.workflow.db.execute(
        "UPDATE wf_stages SET experiment_id = ? WHERE stage_id = 'stage-b'", (name,)
    )


async def test_the_true_rounds_give_the_true_effect(env):
    task = env.task("researcher")

    outcome = await _publish(env, task.id, _rounds(env))

    estimate = _report(env, outcome)["estimate"]
    assert estimate["effect"] == pytest.approx(1.15)  # high minus control, as allocated


async def test_swapped_round_labels_are_refused(env):
    rounds = [{**r, "round": SWAPPED[r["round"]]} for r in _rounds(env)]

    exc = await _refusal(env, rounds)

    assert (exc.code, exc.reason) == ("param", "snapshot_round_mismatch")
    assert exc.params == {"experiment_id": "e1", "stated_round": 2, "round": 1}


async def test_one_wrong_label_among_true_ones_is_refused(env):
    rounds = _rounds(env)
    rounds[3] = {**rounds[3], "round": 5}

    exc = await _refusal(env, rounds)

    assert exc.reason == "snapshot_round_mismatch"
    assert exc.params == {"experiment_id": "e4", "stated_round": 5, "round": 4}


@pytest.mark.parametrize("stated", [1, 2, 3])
async def test_an_experiment_with_stages_in_two_rounds_is_refused_whatever_is_stated(env, stated):
    _store_in_two_rounds(env, "shared", 1, 2)
    snapshot_id = _frozen(env, "shared", 5.0)

    exc = await _refusal(env, [{"snapshot_id": snapshot_id, "round": stated}])

    assert (exc.code, exc.reason) == ("param", "experiment_in_several_rounds")
    assert exc.params == {"experiment_id": "shared"}


async def test_an_ambiguous_experiment_is_named_before_any_wrong_label(env):
    first = {"snapshot_id": _experiment(env, 1, VALUES[0]), "round": 4}  # a wrong label
    _store_in_two_rounds(env, "shared", 2, 3)
    shared = {"snapshot_id": _frozen(env, "shared", 4.0), "round": 2}

    exc = await _refusal(env, [first, shared])

    assert exc.reason == "experiment_in_several_rounds"


async def test_two_stages_in_one_round_are_one_round(env):
    task = env.task("researcher")
    _file_sheet(env, env.round_id, "e1", "stage-a")
    await env.workflow.stop_stage("stage-a", env.operator)  # one stage: the second is its redo
    await env.workflow.choose_after_stop(env.round_id, "redo", env.operator)
    _file_sheet(env, env.round_id, "e1", "stage-b")
    snapshot_id = _frozen(env, "e1", 5.0)

    outcome = await _publish(env, task.id, [{"snapshot_id": snapshot_id, "round": 1}])

    assert not outcome.is_error, outcome.content


@pytest.mark.parametrize("stated", [1, 5])
async def test_a_round_its_protocol_version_does_not_allocate_is_refused(env, stated):
    env.round_at(4)  # version 1 ran its four rounds
    env.workflow.save_protocol(make_protocol(project_id=env.project_id, version=2), env.operator)
    env.stage_for("e5", 5)  # version 2 has the same four-round table: no round 5
    snapshot_id = _frozen(env, "e5", 5.0)

    exc = await _refusal(env, [{"snapshot_id": snapshot_id, "round": stated}])

    assert (exc.code, exc.reason) == ("param", "round_not_allocated")
    assert exc.params == {"round": 5, "version": 2}


async def test_each_protocol_of_a_project_counts_its_own_rounds(env):
    env.round_at(3)  # rounds of the main protocol do not move the other protocol's numbers
    other = make_protocol(project_id=env.project_id, id="protocol-2")
    env.workflow.save_protocol(other, env.operator)
    round_id = env.workflow.create_round(env.project_id, other.id, env.operator)
    _file_sheet(env, round_id, "x1", "stage-x", protocol_id=other.id)
    cited = {"snapshot_id": _frozen(env, "x1", 5.0), "round": 1}
    task = env.task("researcher")

    wrong = await _refusal(env, [{**cited, "round": 4}], protocol_id=other.id)
    outcome = await _publish(env, task.id, [cited], protocol_id=other.id)

    assert wrong.params == {"experiment_id": "x1", "stated_round": 4, "round": 1}
    assert not outcome.is_error, outcome.content


async def test_a_round_after_an_aborted_one_keeps_its_own_number(env):
    await env.workflow.abort_round(env.round_id, env.operator)
    cited = {"snapshot_id": _experiment(env, 2, VALUES[1]), "round": 2}
    task = env.task("researcher")

    wrong = await _refusal(env, [{**cited, "round": 1}])
    outcome = await _publish(env, task.id, [cited])

    assert wrong.params == {"experiment_id": "e2", "stated_round": 1, "round": 2}
    assert not outcome.is_error, outcome.content


async def test_a_snapshot_of_another_protocol_is_refused_without_telling_its_round(env):
    env.workflow.save_protocol(
        make_protocol(project_id=env.project_id, id="protocol-2"), env.operator
    )
    cited = {"snapshot_id": _experiment(env, 2, VALUES[1]), "round": 1}

    exc = await _refusal(env, [cited], protocol_id="protocol-2")

    assert exc.reason == "snapshots_other_protocol"
    assert exc.params == {"protocol_id": "protocol-2"}


async def test_a_snapshot_of_another_project_is_refused_without_telling_its_round(env):
    env.other_project()
    cited = {"snapshot_id": _frozen(env, "exp-b", 5.0), "round": 3}

    exc = await _refusal(env, [cited])

    assert exc.code == "scope"
    assert "round" not in exc.params
