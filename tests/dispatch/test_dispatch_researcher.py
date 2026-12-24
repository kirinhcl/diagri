import asyncio
import json
import sqlite3

import pytest
from vocab_support import TEST_CATALOG

from growbridge.agents.tools import ROLE_TOOLS
from growbridge.archive import snapshot as snapshots
from growbridge.archive.models import (
    ManualMeasurement,
    SampleRecord,
    SamplingPlan,
)
from growbridge.ports import StageEvent, StageEventKind
from growbridge.research.analysis import ConfirmatoryRunner
from growbridge.research.holdout import HoldoutRegistry
from growbridge.research.sandbox import SandboxResult
from growbridge.sim.clock import START
from growbridge.workflow.states import RoundState

# Shared helpers: test_dispatch_researcher_analysis.py and test_dispatch_researcher_reports.py
# import them from here.

VALUES = (5.0, 4.0, 4.2, 5.5)  # rounds 1-4: high, control, control, high
PUBLISH_FIELDS = {
    "treatment_id": "high",
    "evidence_chain": ["card-1"],
    "limitations": ["one cultivar"],
    "next_round": "repeat",
    "unresolved": [],
}


def _task_id(env) -> str:
    """The researcher task the freeze belongs to (created once per trigger event)."""
    return env.task("researcher").id


def _payload(outcome) -> dict:
    assert not outcome.is_error, outcome.content
    return json.loads(outcome.content)


class RecordingSandbox:
    def __init__(self):
        self.calls = []

    def run(self, script, snapshot_dir, out_dir, timeout):
        self.calls.append((script, snapshot_dir, out_dir, timeout))
        (out_dir / "result.txt").write_text("42")
        return SandboxResult(exit_code=0, stdout="ok", stderr="", timed_out=False)


HOLE = (0, 1, 2, 3, 8, 9, 10)  # a 5 s silence: coverage 0.6 when the gap limit is 2 s


def _samples(env, experiment_id: str, seconds=range(11), light: int | None = None) -> None:
    for second in seconds:
        env.archive.append_sample(
            SampleRecord(
                id=f"s-{experiment_id}-{second}",
                experiment_id=experiment_id,
                stage_id="stage-1",
                device_id="SIMULATED",
                captured_at=START + second,
                received_at=START + second,
                clock_synced=True,
                data={"temp": 21.0} if light is None else {"light": {"level": light, "on": 1}},
            )
        )


def _measurement(experiment_id: str, value: float, ident: str, batch="batch-1", **fields):
    values = {
        "id": ident,
        "experiment_id": experiment_id,
        "batch": batch,
        "plant_id": "p1",
        "layout_version": "v1",
        "measured_at": START + 1,
        "position": "tent-1",
        "method": "ruler",
        "metric": "canopy_area_growth",
        "value": value,
        "unit": "cm2",
        "operator": "op-1",
        **fields,
    }
    return ManualMeasurement(**values)


def _experiment(
    env,
    number: int,
    value: float | None,
    batch="batch-1",
    holdout=None,
    seconds=range(11),
    lights: dict[int, int] | None = None,
) -> str:
    """Samples and one measurement for experiment e<number>, frozen; returns the snapshot id.
    ``lights`` gives the light level the device recorded in each round (default: none)."""
    name = f"e{number}"
    env.stage_for(name, number)  # the experiment's stage is in the project's round <number>
    _samples(env, name, seconds, None if lights is None else lights[number])
    if value is not None:
        env.archive.add_measurement(_measurement(name, value, f"m{number}", batch))
    keep = None if holdout is None else holdout.development_filter(env.project_id)
    shot = snapshots.freeze(
        env.archive, name, env.clock, START, START + 10, 1, 2, measurement_filter=keep
    )
    return shot.id


def _rounds(env, values=VALUES, **kw) -> list[dict]:
    return [
        {"snapshot_id": _experiment(env, n, v, **kw), "round": n}
        for n, v in enumerate(values, 1)
        if v is not None
    ]


async def _publish(env, task_id: str, rounds: list[dict], deps=None, **extra):
    fields = {"task_id": task_id, "protocol_id": env.protocol.id, **PUBLISH_FIELDS}
    fields.update(extra)
    return await env.invoke(
        "researcher", "publish_research_report", deps, snapshots=rounds, **fields
    )


def _report(env, outcome) -> dict:
    artifact = env.archive.artifact(_payload(outcome)["artifact_id"])
    with open(artifact.path) as handle:
        return json.load(handle)


def _deps_with_confirmatory_runs(env, rounds, tmp_path, **more):
    script = tmp_path / "analysis.py"
    script.write_text("print('frozen')\n")
    runner = ConfirmatoryRunner(env.db, env.clock, RecordingSandbox(), tmp_path / "runs")
    runner.freeze_analysis(env.protocol, script)
    for item in rounds:
        snap = env.archive.snapshot(item["snapshot_id"])
        runner.run(env.protocol, snap, env.archive.root / "snapshots" / snap.id, script)
    return env.make_deps(runner=runner, **more)


async def _running_stage(env, seconds=range(11), **fields) -> None:
    sheet = env.sheet(duration_seconds=10, **fields)
    env.workflow.submit_run_sheet(env.round_id, sheet, env.operator)
    env.workflow.approve("stage-1", env.operator)
    await env.workflow.start_stage("stage-1", env.operator)
    _samples(env, "experiment-stage-1", seconds)


def _registry(env) -> HoldoutRegistry:
    registry = HoldoutRegistry(env.db, env.clock, catalog=TEST_CATALOG)
    registry.register(
        env.project_id, "hold-1", ["batch-h"], ["canopy_area_growth"], ["d-1", "d-2", "d-3"]
    )
    registry.register_model("hold-1", "model-sha", "features-sha", "prep-sha")
    return registry


# --- freeze_dataset --------------------------------------------------------------------------


async def test_freeze_dataset_snapshots_the_stage_window_and_returns_only_a_summary(env):
    await _running_stage(env)

    body = _payload(
        await env.invoke("researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1")
    )

    assert body["complete"] is True and body["verified"] is True
    snap = env.archive.snapshot(body["snapshot_id"])
    assert snap.experiment_id == "experiment-stage-1"
    assert "samples" not in body


async def test_freeze_takes_the_gap_limit_from_the_run_sheet_sampling(env):
    sampling = SamplingPlan(interval_seconds=1, max_gap_seconds=2)
    await _running_stage(env, seconds=HOLE, sampling=sampling)

    body = _payload(
        await env.invoke("researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1")
    )

    assert body["complete"] is False  # the default 120 s limit would have called this whole


@pytest.mark.parametrize(
    "extra", [{"min_coverage": 0.0}, {"max_gap": 9999}, {"expected_interval": 9999}, {"start": 0}]
)
async def test_freeze_rejects_limits_supplied_by_the_model(env, extra):
    await _running_stage(env)

    outcome = await env.invoke(
        "researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1", **extra
    )

    assert outcome.is_error and env.archive.snapshots("experiment-stage-1") == ()


async def test_freeze_of_a_stage_that_never_started_is_an_error(env):
    env.workflow.submit_run_sheet(env.round_id, env.sheet(), env.operator)

    outcome = await env.invoke(
        "researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1"
    )

    assert outcome.is_error


async def test_freeze_dataset_with_an_unsynced_clock_is_an_error_result(env):
    await _running_stage(env)
    env.clock.synced = False

    outcome = await env.invoke(
        "researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1"
    )

    assert outcome.is_error and "clock_unsynced" in outcome.content


# --- inspect_stage_data ----------------------------------------------------------------------


async def _inspect(env, deps=None, **fields):
    fields = {"task_id": _task_id(env), "stage_id": "stage-1", **fields}
    return await env.invoke("researcher", "inspect_stage_data", deps, **fields)


async def test_inspect_predicts_the_freeze_and_writes_nothing(env):
    sampling = SamplingPlan(interval_seconds=1, max_gap_seconds=2)
    await _running_stage(env, seconds=HOLE, sampling=sampling)
    untrusted = SampleRecord(
        id="s-late",
        experiment_id="experiment-stage-1",
        stage_id="stage-1",
        device_id="SIMULATED",
        captured_at=START + 5,
        received_at=START + 5,
        clock_synced=False,
        data={"temp": 99.0},
    )
    env.archive.append_sample(untrusted)

    body = _payload(await _inspect(env))

    assert env.archive.snapshots("experiment-stage-1") == ()
    frozen = _payload(
        await env.invoke("researcher", "freeze_dataset", task_id=_task_id(env), stage_id="stage-1")
    )
    assert body["coverage"] == pytest.approx(frozen["coverage"])
    assert body["would_be_complete"] is frozen["complete"] is False
    assert body["gap_count"] == frozen["gap_count"] == 1
    assert body["longest_gap_seconds"] == pytest.approx(4.0)
    samples = body["samples"]
    assert (samples["trusted"], samples["untrusted"]) == (len(HOLE), 1)
    assert samples["untrusted_reasons"]["clock_unsynced"] == 1
    assert samples["channels"]["temp"] == {"n": len(HOLE), "min": 21.0, "max": 21.0, "mean": 21.0}
    assert body["stage_state"] == "running" and body["snapshots"] == []


def test_nested_device_readings_are_summarised_by_dotted_key():
    reading = {"light": {"level": 70, "on": 1}, "sensor": {"temp": 22.5}, "ok": True}
    sample = SampleRecord(
        id="s",
        experiment_id="e",
        stage_id="st",
        device_id="SIMULATED",
        captured_at=START,
        received_at=START,
        clock_synced=True,
        data=reading,
    )

    channels = snapshots._channels([sample, sample.model_copy(update={"id": "t"})])

    assert set(channels) == {"light.level", "light.on", "sensor.temp"}
    assert channels["light.level"] == {"n": 2, "min": 70.0, "max": 70.0, "mean": 70.0}


async def test_inspect_summarises_measurements_and_only_counts_held_out_ones(env):
    registry = _registry(env)
    await _running_stage(env)
    for n, value in enumerate((1.0, 3.0)):
        env.archive.add_measurement(
            _measurement("experiment-stage-1", value, f"m{n}", plant_id=f"p{n}")
        )
    env.archive.add_measurement(
        _measurement("experiment-stage-1", 987.5, "m-hold", batch="batch-h")
    )

    outcome = await _inspect(env, env.make_deps(holdout=registry))

    body = _payload(outcome)
    growth = body["measurements"]["canopy_area_growth"]
    assert (growth["n"], growth["min"], growth["max"], growth["mean"]) == (2, 1.0, 3.0, 2.0)
    assert growth["plants"] == 2 and growth["units"] == ["cm2"]
    assert body["measurements_withheld"] == 1 and "987.5" not in outcome.content


async def test_inspect_refuses_a_stage_of_another_project_or_one_never_started(env):
    env.other_project()
    env.workflow.submit_run_sheet(env.round_id, env.sheet(), env.operator)

    foreign = await _inspect(env, stage_id="stage-b")
    unstarted = await _inspect(env)

    assert foreign.is_error and "denied (scope)" in foreign.content
    assert unstarted.is_error and "never started" in unstarted.content


def test_inspect_is_a_read_only_tool_of_the_researcher(env):
    (tool,) = [t for t in env.tools()["researcher"] if t.name == "inspect_stage_data"]

    assert not tool.writes and not tool.sandbox
    assert "inspect_stage_data" in ROLE_TOOLS["researcher"]


# --- round progression: freezing -------------------------------------------------------------


async def _end_stage(env) -> None:
    """End the running stage after its 10 s, the round's only one: the round goes on to data
    verification."""
    env.clock.advance(10)
    met, done = StageEventKind.END_CONDITION_MET, StageEventKind.END_ACTIONS
    for kind, detail in ((met, {}), (done, {"confirmed": True})):
        event = StageEvent(
            event_id=f"ev-{kind.value}",
            kind=kind,
            stage_id="stage-1",
            at=env.clock.now(),
            detail=detail,
        )
        await env.workflow.report(event)
    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION


def _to_analysis(env) -> None:
    env.workflow.store.update_round(env.round_id, state=RoundState.ANALYSIS)


async def test_freeze_with_a_round_moves_it_to_analysis(env):
    await _running_stage(env)
    await _end_stage(env)

    body = _payload(
        await env.invoke(
            "researcher",
            "freeze_dataset",
            task_id=_task_id(env),
            stage_id="stage-1",
            round_id=env.round_id,
        )
    )

    assert env.workflow.round_state(env.round_id) is RoundState.ANALYSIS
    assert body["round_state"] == "analysis"


@pytest.fixture
async def freezing_into_a_lock(env, monkeypatch):
    """A freeze whose snapshot is stored, and whose round cannot be moved on: another program
    took the write lock during the hash. ``(the tool call, the release)``."""
    await _running_stage(env)
    await _end_stage(env)
    env.db.never_wait()
    verify, hashed, other = snapshots.verify_in_thread, asyncio.Event(), []

    async def then_locked(archive, snapshot_id):
        verified = await verify(archive, snapshot_id)
        other.append(sqlite3.connect(env.db.path, isolation_level=None))
        other[0].execute("BEGIN IMMEDIATE")
        hashed.set()
        return verified

    monkeypatch.setattr(snapshots, "verify_in_thread", then_locked)
    fields = {"task_id": _task_id(env), "stage_id": "stage-1", "round_id": env.round_id}
    call = asyncio.create_task(env.invoke("researcher", "freeze_dataset", **fields))
    async with asyncio.timeout(10):
        await hashed.wait()
        await asyncio.sleep(0.05)
    yield call, lambda: other[0].close()  # rolls back
    call.cancel()
    other[0].close()


async def test_a_freeze_waits_for_a_lock_and_moves_the_round_once(env, freezing_into_a_lock):
    call, release = freezing_into_a_lock
    assert not call.done() and len(env.archive.snapshots("experiment-stage-1")) == 1
    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION
    release()

    async with asyncio.timeout(10):
        body = _payload(await call)

    assert body["round_state"] == "analysis"
    rows = env.db.query("SELECT outcome FROM wf_events WHERE kind = 'snapshot_frozen'")
    assert [row["outcome"] for row in rows] == ["applied"]


@pytest.mark.parametrize("change", ["aborted", "corrected"])
async def test_what_changed_while_a_freeze_waited_is_looked_at_again(
    env, freezing_into_a_lock, change
):
    call, release = freezing_into_a_lock
    [snapshot] = env.archive.snapshots("experiment-stage-1")
    release()  # and before the freeze tries again
    if change == "aborted":
        await env.workflow.abort_round(env.round_id, env.operator)
    else:
        env.archive.is_invalid = lambda snapshot_id: snapshot_id == snapshot.id
    after = env.workflow.round_state(env.round_id)

    async with asyncio.timeout(10):
        outcome = await call

    assert outcome.is_error and env.workflow.round_state(env.round_id) is after
    assert env.db.query("SELECT 1 FROM wf_events WHERE kind = 'snapshot_frozen'") == []


async def test_a_run_stopped_while_its_freeze_waits_gets_one_more_try(env, freezing_into_a_lock):
    call, release = freezing_into_a_lock
    release()
    call.cancel()

    with pytest.raises(asyncio.CancelledError):
        await call

    assert env.workflow.round_state(env.round_id) is RoundState.ANALYSIS


async def test_freeze_with_a_round_in_the_wrong_state_is_an_error_and_freezes_nothing(env):
    await _running_stage(env)  # the round is stage_running

    outcome = await env.invoke(
        "researcher",
        "freeze_dataset",
        task_id=_task_id(env),
        stage_id="stage-1",
        round_id=env.round_id,
    )

    assert outcome.is_error and env.archive.snapshots("experiment-stage-1") == ()


async def test_an_incomplete_snapshot_does_not_advance_the_round(env):
    sampling = SamplingPlan(interval_seconds=1, max_gap_seconds=2)
    await _running_stage(env, seconds=HOLE, sampling=sampling)
    await _end_stage(env)

    body = _payload(
        await env.invoke(
            "researcher",
            "freeze_dataset",
            task_id=_task_id(env),
            stage_id="stage-1",
            round_id=env.round_id,
        )
    )

    assert body["complete"] is False
    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION
