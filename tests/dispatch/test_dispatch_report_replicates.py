"""A report counts replicates by round: the tents of one round share its conditions, so they never
make its evidence look independent. A stored protocol without replication goes on running and is
still reported, with the lower count."""

import random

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

from growbridge.agents import handlers_report
from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import Allocation, Treatment
from growbridge.planning.design import randomize_tents
from growbridge.research.notes import note
from growbridge.research.stats import unit_table
from growbridge.sim.clock import START
from growbridge.sim.fixtures import make_protocol
from growbridge.workflow import design_checks
from growbridge.workflow.states import StageState

FOUR_TENTS = ("t1", "t2", "t3", "t4")
SEED = 7
VALUE = {"control": 4.0, "middle": 4.5, "high": 5.0}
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


def _measure_tents(env, experiment_id: str, number: int, without=None) -> None:
    for a in env.protocol.allocations:
        if a.round == number and (a.round, a.treatment_id) != without:
            ident = f"m-{experiment_id}-{a.unit}"
            value = VALUE[a.treatment_id]
            env.archive.add_measurement(_measurement(experiment_id, value, ident, position=a.unit))


def _tent_rounds(env, rounds: int, without: tuple[int, str] | None = None) -> list[dict]:
    """A frozen snapshot of each round, with a measurement in every tent but those of the
    (round, treatment) ``without``."""
    cited = []
    for number in range(1, rounds + 1):
        name = f"e{number}"
        env.stage_for(name, number)
        _samples(env, name)
        _measure_tents(env, name, number, without)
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


def _saved(env, allocations: tuple[Allocation, ...], **fields) -> None:
    """Make a stored protocol with these allocations, and its first round, the helpers' own."""
    env.protocol = make_protocol(
        id="protocol-own", project_id=env.project_id, allocations=allocations, **fields
    )
    env.workflow.save_protocol(env.protocol, env.operator)
    env.workflow.create_round(env.project_id, env.protocol.id, env.operator)
    env.round_id = env.round_at(1)


def _three_treatments(env) -> None:
    """Two rounds of three tents: one empty tent of the six is under the missing-data limit."""
    control, high = make_protocol().treatments
    middle = Treatment(id="middle", name="light 55 %", factors={"light": 55})
    _saved(
        env,
        randomize_tents(("control", "middle", "high"), ("t1", "t2", "t3"), 2, SEED),
        treatments=(control, middle, high),
        randomization_seed=SEED,
        rounds=2,
    )


@pytest.mark.parametrize("empty", ["control", "high"])
async def test_a_round_without_a_value_of_one_side_is_no_replicate(env, tmp_path, empty):
    _three_treatments(env)

    report = await _published(env, _tent_rounds(env, 2, without=(2, empty)), tmp_path)

    assert report["estimate"]["blocks"] == 1
    assert report["label"] == "descriptive"
    assert report["reasons"] == [NO_REPLICATES]


async def test_a_gap_in_a_treatment_not_compared_takes_no_replicate_away(env, tmp_path):
    _three_treatments(env)

    report = await _published(env, _tent_rounds(env, 2, without=(2, "middle")), tmp_path)

    assert report["label"] == "confirmatory"


async def test_failed_rounds_and_their_make_up_rounds_are_one_replicate(env, tmp_path):
    """Block 1 ran in rounds 1-2 and was made up in rounds 3-4; block 2 has not run yet."""
    order = [(1, "high"), (1, "control"), (1, "control"), (1, "high"), (2, "control"), (2, "high")]
    allocations = tuple(
        Allocation(round=n, block=block, unit="tent-1", treatment_id=treatment)
        for n, (block, treatment) in enumerate(order, 1)
    )
    _saved(env, allocations, rounds=6)

    report = await _published(env, _rounds(env), tmp_path)

    assert report["estimate"]["blocks"] == 1
    assert report["label"] == "descriptive"
    assert report["reasons"] == [NO_REPLICATES]


async def test_two_blocks_of_one_round_are_still_one_replicate(env, tmp_path):
    """Two complete blocks from one round: blocks never make the label stronger than rounds do.
    Round 2 holds a third block, without a value of the treatment, and adds nothing."""
    allocations = tuple(
        Allocation(round=n, block=block, unit=f"b{block}-{treatment}", treatment_id=treatment)
        for n, block in ((1, 1), (1, 2), (2, 3))
        for treatment in ("control", "high")
    )
    _saved(env, allocations, rounds=2, blocks=3)

    report = await _published(env, _tent_rounds(env, 2, without=(2, "high")), tmp_path)

    assert report["estimate"]["blocks"] == 2
    assert report["label"] == "descriptive"
    assert report["reasons"][0] == NO_REPLICATES


@pytest.mark.parametrize("empty", ["control", "high"])
async def test_a_round_allocated_to_a_side_but_without_its_value_is_no_replicate(
    env, tmp_path, empty
):
    """Both complete blocks are in round 1. Round 2 repeats block 1, but only one side was
    measured there: the other side has one round of its own."""
    allocations = tuple(
        Allocation(round=n, block=block, unit=f"b{block}-{treatment}", treatment_id=treatment)
        for n, block in ((1, 1), (1, 2), (2, 1))
        for treatment in ("control", "high")
    )
    _saved(env, allocations, rounds=2, blocks=2)

    report = await _published(env, _tent_rounds(env, 2, without=(2, empty)), tmp_path)

    assert report["estimate"]["blocks"] == 2
    assert report["estimate"]["effect"] == pytest.approx(1.0)
    assert report["label"] == "descriptive"
    assert report["reasons"] == [NO_REPLICATES]


def test_the_count_is_never_above_the_rounds_allocated_with_data():
    """Random plans with random gaps: counting a side's own values only ever lowers the count
    that the allocations, the complete blocks and the rounds with any value would give."""
    generator = random.Random(SEED)
    sides = ("control", "high")
    lowered = 0
    for _ in range(300):
        cells = [(n, b, t) for n in (1, 2, 3) for b in (1, 2, 3) for t in sides]
        plan = tuple(
            Allocation(round=n, block=b, unit=f"b{b}-{t}", treatment_id=t)
            for n, b, t in generator.sample(cells, 10)
        )
        rows = [
            _measurement(f"e{a.round}", 4.0, f"m{i}", position=a.unit)
            for i, a in enumerate(plan)
            if generator.random() < 0.6
        ]
        table = unit_table(rows, plan, rows[0].metric, {"e1": 1, "e2": 2, "e3": 3})
        blocks = handlers_report._complete_blocks(table, *sides)
        with_data = {int(row.experiment_id[1:]) for row in rows}
        allocated = (
            {a.round for a in plan if a.treatment_id == t and a.block in blocks} & with_data
            for t in sides
        )
        before = min(len(blocks), *map(len, allocated))

        count = handlers_report._replicates(table, sides, blocks)

        assert count <= before
        assert (count == 0) == (not blocks)
        lowered += count < before
    assert lowered  # the plans do include the case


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
