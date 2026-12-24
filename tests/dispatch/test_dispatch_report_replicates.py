"""A report counts replicates by round: the tents of one round share its conditions, so they never
make its evidence look independent. A stored protocol without replication goes on running and is
still reported, with the lower count."""

import pytest
from test_dispatch_researcher import (
    _deps_with_confirmatory_runs,
    _end_stage,
    _measurement,
    _payload,
    _publish,
    _report,
    _rounds,
    _samples,
    _task_id,
    _to_analysis,
)

from growbridge.archive import snapshot as snapshots
from growbridge.planning.design import randomize_tents
from growbridge.research.notes import note
from growbridge.sim.clock import START
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow import design_checks
from growbridge.workflow.states import StageState

FOUR_TENTS = ("t1", "t2", "t3", "t4")
SEED = 7
VALUE = {"control": 4.0, "high": 5.0}
NO_REPLICATES = note("no_replicates").text()


def _side_by_side(env, rounds: int, units: tuple[str, ...] = FOUR_TENTS) -> None:
    """Make a saved side-by-side protocol, and its first round, the ones the helpers use."""
    env.protocol = make_protocol(
        id="protocol-tents",
        project_id=env.project_id,
        allocations=randomize_tents(("control", "high"), units, rounds, SEED),
        randomization_seed=SEED,
        rounds=rounds,
        blocks=rounds,
    )
    env.workflow.save_protocol(env.protocol, env.operator)
    env.workflow.create_round(env.project_id, env.protocol.id, env.operator)
    env.round_id = env.round_at(1)


def _measure_tents(env, experiment_id: str, number: int) -> None:
    for a in env.protocol.allocations:
        if a.round == number:
            ident = f"m-{experiment_id}-{a.unit}"
            value = VALUE[a.treatment_id]
            env.archive.add_measurement(_measurement(experiment_id, value, ident, position=a.unit))


def _tent_rounds(env, rounds: int) -> list[dict]:
    """A frozen snapshot of each round, with a measurement in every tent."""
    cited = []
    for number in range(1, rounds + 1):
        name = f"e{number}"
        env.stage_for(name, number)
        _samples(env, name)
        _measure_tents(env, name, number)
        shot = snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2)
        cited.append({"snapshot_id": shot.id, "round": number})
    return cited


async def _published(env, cited: list[dict], tmp_path) -> dict:
    deps = _deps_with_confirmatory_runs(env, cited, tmp_path)
    return _report(env, await _publish(env, env.task("researcher").id, cited, deps))


@pytest.mark.parametrize("units", [("t1", "t2"), FOUR_TENTS])
async def test_one_round_is_descriptive_however_many_tents(env, tmp_path, units):
    _side_by_side(env, 1, units)

    report = await _published(env, _tent_rounds(env, 1), tmp_path)

    assert report["label"] == "descriptive"
    assert NO_REPLICATES in report["reasons"]
    assert report["estimate"]["effect"] == pytest.approx(1.0)  # still described


@pytest.mark.parametrize("units", [("t1", "t2"), FOUR_TENTS])
async def test_two_rounds_side_by_side_are_two_replicates(env, tmp_path, units):
    _side_by_side(env, 2, units)

    report = await _published(env, _tent_rounds(env, 2), tmp_path)

    assert report["label"] == "confirmatory"


async def test_only_rounds_with_data_count(env, tmp_path):
    _side_by_side(env, 2)

    report = await _published(env, _tent_rounds(env, 1), tmp_path)

    assert report["label"] == "descriptive"


async def test_a_one_tent_series_keeps_its_label(env, tmp_path):
    report = await _published(env, _rounds(env), tmp_path)

    assert report["label"] == "confirmatory"


async def test_a_stored_protocol_without_replication_runs_resumes_and_is_reported(env, monkeypatch):
    _side_by_side(env, 1)

    def refuse(*_args, **_fields):
        raise AssertionError("a saved protocol's design is not judged again")

    monkeypatch.setattr(design_checks, "check_experimental_design", refuse)
    again = env.workflow.save_protocol(env.protocol, env.operator)  # stored: nothing is refused
    assert again.digest() == env.protocol.digest()
    env.workflow.submit_run_sheet(env.round_id, env.sheet(duration_seconds=10), env.operator)
    env.workflow.approve("stage-1", env.operator)
    await env.workflow.start_stage("stage-1", env.operator)
    await env.workflow.pause_stage("stage-1", env.operator, "look at the plants")
    await env.workflow.resume_stage("stage-1", env.operator)
    assert env.workflow.stage("stage-1").state is StageState.RUNNING
    _samples(env, "experiment-stage-1")
    _measure_tents(env, "experiment-stage-1", 1)
    await _end_stage(env)
    frozen = _payload(
        await env.invoke("researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1")
    )
    _to_analysis(env)

    cited = [{"snapshot_id": frozen["snapshot_id"], "round": 1}]
    outcome = await _publish(env, _task_id(env), cited, round_id=env.round_id)

    report = _report(env, outcome)
    assert report["label"] == "descriptive"
    assert NO_REPLICATES in report["reasons"]
