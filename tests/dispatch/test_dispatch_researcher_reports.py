import json
from pathlib import Path

import pytest
from dispatch_helpers import call, script_calls
from test_dispatch_researcher import (
    HOLE,
    PUBLISH_FIELDS,
    VALUES,
    RecordingSandbox,
    _deps_with_confirmatory_runs,
    _inspect,
    _measurement,
    _payload,
    _publish,
    _registry,
    _report,
    _rounds,
    _running_stage,
    _samples,
    _task_id,
    _to_analysis,
)

from growbridge.archive import snapshot as snapshots
from growbridge.sim.clock import START
from growbridge.sim.llm import ScriptedClient
from growbridge.workflow.states import RoundState, TaskState

# --- the report: server-computed label and numbers -------------------------------------------


async def test_report_without_a_recorded_confirmatory_run_is_never_confirmatory(env):
    task = env.task("researcher")
    rounds = _rounds(env)

    body = _payload(await _publish(env, task.id, rounds))

    assert body["label"] == "exploratory" and body["needs_review"] is False
    assert [a.id for a in env.archive.artifacts(task.id)] == [body["artifact_id"]]


async def test_confirmatory_report_with_open_questions_needs_review(env, tmp_path):
    task = env.task("researcher")
    rounds = _rounds(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    outcome = await _publish(env, task.id, rounds, deps, unresolved=["outlier"])

    body = _payload(outcome)
    assert body["label"] == "confirmatory" and body["needs_review"] is True


ALLOCATED_LIGHT = {1: 70, 2: 40, 3: 40, 4: 70}  # make_protocol: high, control, control, high


async def test_rounds_that_ran_their_treatment_stay_confirmatory(env, tmp_path):
    task = env.task("researcher")
    rounds = _rounds(env, lights=ALLOCATED_LIGHT)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    body = _payload(await _publish(env, task.id, rounds, deps))

    assert body["label"] == "confirmatory"
    assert body["treatment_check"] == {"failed": [], "unverified": []}


async def test_a_round_the_device_never_ran_at_its_level_is_a_deviation(env, tmp_path):
    """qwen3.6's round: the light stayed at 20 % while the report called it the 70 % round."""
    task = env.task("researcher")
    rounds = _rounds(env, lights={**ALLOCATED_LIGHT, 1: 20})
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    outcome = await _publish(env, task.id, rounds, deps)

    body = _payload(outcome)
    assert body["label"] != "confirmatory"
    (failed,) = body["treatment_check"]["failed"]
    assert failed == {
        "round": 1,
        "treatment_id": "high",
        "treatment": "light 70 %",
        "problems": [
            {"channel": "light", "kind": "never_at", "level": 70, "recorded": [20], "share": 0.0}
        ],
    }
    assert any(
        "第 1 轮没有按分配的处理 light 70 %" in x for x in _report(env, outcome)["limitations"]
    )


async def test_rounds_without_recorded_levels_are_reported_as_unverified(env):
    task = env.task("researcher")

    outcome = await _publish(env, task.id, _rounds(env))

    unverified = _payload(outcome)["treatment_check"]["unverified"]
    assert [u["round"] for u in unverified] == [1, 2, 3, 4]
    assert any("无法核对处理" in x for x in _report(env, outcome)["limitations"])


async def test_the_report_carries_the_computed_conclusion(env):
    task = env.task("researcher")
    rounds = _rounds(env)

    outcome = await _publish(env, task.id, rounds)

    assert _report(env, outcome)["conclusion"] == "uncertain"  # two blocks cannot reach alpha


async def test_the_estimate_comes_from_the_frozen_snapshots_not_the_live_archive(env):
    task = env.task("researcher")
    rounds = _rounds(env)
    env.archive.add_measurement(_measurement("e1", 100.0, "m-late", measured_at=START + 2))

    outcome = await _publish(env, task.id, rounds)

    assert _report(env, outcome)["estimate"]["effect"] == pytest.approx(1.15)


async def test_an_edited_snapshot_file_is_refused_and_nothing_is_published(env):
    task = env.task("researcher")
    rounds = _rounds(env)
    path = env.archive.root / "snapshots" / rounds[0]["snapshot_id"] / "measurements.jsonl"
    path.write_text(path.read_text().replace("5.0", "50.0"))

    outcome = await _publish(env, task.id, rounds)

    assert outcome.is_error and env.archive.artifacts(task.id) == ()


async def test_an_invalidated_snapshot_is_refused_and_nothing_is_published(env):
    task = env.task("researcher")
    rounds = _rounds(env)
    env.archive.mark_dependents_invalid("m1")

    outcome = await _publish(env, task.id, rounds)

    assert outcome.is_error and env.archive.artifacts(task.id) == ()


@pytest.mark.parametrize("field", ["label", "task_state", "approved", "snapshot_id", "facts"])
async def test_publish_cannot_be_told_its_own_label_or_facts(env, field):
    task = env.task("researcher")
    rounds = _rounds(env)

    outcome = await _publish(env, task.id, rounds, **{field: "confirmatory"})

    assert outcome.is_error and env.archive.artifacts(task.id) == ()


async def test_a_server_found_deviation_cannot_be_cleared_by_the_model(env, tmp_path):
    task = env.task("researcher")
    rounds = _rounds(env)
    env.archive.record_intervention("e1", "stage-1", "takeover", {}, "op-1")
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    outcome = await _publish(env, task.id, rounds, deps, flags={"deviation_fraction": 0})

    assert _payload(outcome)["label"] == "exploratory"  # 1 of 4 experiments deviated


async def test_a_model_flag_can_only_make_the_result_stricter(env, tmp_path):
    first, second = env.task("researcher"), env.task("researcher", "ev-2")
    rounds = _rounds(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    strict = await _publish(env, first.id, rounds, deps, flags={"changed_after_outcomes": True})
    clean = await _publish(env, second.id, rounds, deps, flags={"changed_after_outcomes": False})

    assert _payload(strict)["label"] == "exploratory"
    assert _payload(clean)["label"] == "confirmatory"


async def test_early_termination_flag_makes_the_conclusion_uncertain(env):
    task = env.task("researcher")
    rounds = _rounds(env)

    outcome = await _publish(env, task.id, rounds, flags={"early_terminated": True})

    assert _report(env, outcome)["conclusion"] == "uncertain"


async def test_thin_snapshot_coverage_counts_as_missing_data(env):
    task = env.task("researcher")
    rounds = _rounds(env, seconds=HOLE)

    outcome = await _publish(env, task.id, rounds)

    assert any("缺失" in reason for reason in _report(env, outcome)["reasons"])


async def test_a_single_unit_per_treatment_is_only_descriptive(env, tmp_path):
    task = env.task("researcher")
    rounds = _rounds(env, (5.0, 4.0, None, None))  # one control unit, one high unit
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    body = _payload(await _publish(env, task.id, rounds, deps))

    assert body["label"] == "descriptive"


async def test_publish_refuses_a_task_the_researcher_does_not_own(env):
    task = env.task("planner")
    rounds = _rounds(env)

    outcome = await _publish(env, task.id, rounds)

    assert outcome.is_error and env.archive.artifacts(task.id) == ()


@pytest.mark.parametrize(
    ("unresolved", "expected"),
    [(["outlier"], TaskState.NEEDS_REVIEW), ([], TaskState.DONE)],
)
async def test_dispatch_moves_the_task_by_the_report_outcome(env, tmp_path, unresolved, expected):
    task = env.task("researcher")
    rounds = _rounds(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)
    fields = {**PUBLISH_FIELDS, "unresolved": unresolved}
    request = call(
        "publish_research_report",
        task_id=task.id,
        protocol_id=env.protocol.id,
        snapshots=rounds,
        **fields,
    )
    client = ScriptedClient(script_calls(request))

    run = await env.dispatcher(client, deps).run_task(task.id)

    assert run is not None and not run.tool_calls[0].is_error
    assert env.tasks.get(task.id).state is expected


# --- round progression: delivering -----------------------------------------------------------


async def test_a_final_report_with_a_round_delivers_it(env):
    task = env.task("researcher")
    rounds = _rounds(env)
    _to_analysis(env)

    body = _payload(await _publish(env, task.id, rounds, round_id=env.round_id))

    assert env.workflow.round_state(env.round_id) is RoundState.DELIVERED
    assert body["round_state"] == "delivered"


async def test_a_report_needing_review_does_not_deliver_the_round(env, tmp_path):
    task = env.task("researcher")
    rounds = _rounds(env)
    _to_analysis(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    body = _payload(
        await _publish(env, task.id, rounds, deps, round_id=env.round_id, unresolved=["x"])
    )

    assert body["needs_review"] is True
    assert env.workflow.round_state(env.round_id) is RoundState.ANALYSIS


async def test_publish_with_a_round_in_the_wrong_state_is_an_error_and_publishes_nothing(env):
    task = env.task("researcher")
    rounds = _rounds(env)  # the round is not in analysis yet

    outcome = await _publish(env, task.id, rounds, round_id=env.round_id)

    assert outcome.is_error and env.archive.artifacts(task.id) == ()


# --- holdout ---------------------------------------------------------------------------------


async def test_holdout_outcomes_never_reach_a_snapshot_or_a_tool_result(env):
    registry = _registry(env)
    await _running_stage(env)
    held = _measurement("experiment-stage-1", 987.5, "m-hold", batch="batch-h")
    env.archive.add_measurement(held)
    deps = env.make_deps(holdout=registry, sandbox=RecordingSandbox())

    outcome = await env.invoke(
        "researcher", "freeze_dataset", deps, task_id=_task_id(env), stage_id="stage-1"
    )

    body = _payload(outcome)
    assert "987.5" not in outcome.content
    snap_dir = env.archive.root / "snapshots" / body["snapshot_id"]
    assert "987.5" not in (snap_dir / "measurements.jsonl").read_text()
    task = env.task("researcher")
    run = await env.invoke(
        "researcher",
        "run_local_analysis",
        deps,
        task_id=task.id,
        snapshot_id=body["snapshot_id"],
        script="x",
    )
    assert "987.5" not in run.content


async def test_the_first_holdout_evaluation_may_be_confirmatory_the_second_never(env, tmp_path):
    registry = _registry(env)
    first, second = env.task("researcher"), env.task("researcher", "ev-2")
    rounds = _rounds(env, holdout=registry)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, holdout=registry)
    read = {"holdout_id": "hold-1", "model_sha": "model-sha"}

    one = await _publish(env, first.id, rounds, deps, **read)
    two = await _publish(env, second.id, rounds, deps, **read)

    assert _payload(one)["label"] == "confirmatory"
    assert _payload(two)["label"] == "exploratory"
    assert [r.label for r in registry.reads("hold-1")] == ["confirmatory", "exploratory"]


async def test_publish_through_the_tool_records_the_holdout(env, tmp_path):
    registry = _registry(env)
    task = env.task("researcher")
    rounds = _rounds(env, holdout=registry)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, holdout=registry)

    outcome = await _publish(env, task.id, rounds, deps, holdout_id="hold-1", model_sha="model-sha")

    artifact = env.archive.artifact(_payload(outcome)["artifact_id"])
    assert json.loads(Path(artifact.path).read_text())["holdout_id"] == "hold-1"


async def test_holdout_inputs_come_as_a_pair_and_need_a_registered_model(env):
    registry = _registry(env)
    task = env.task("researcher")
    rounds = _rounds(env, holdout=registry)
    deps = env.make_deps(holdout=registry)

    half = await _publish(env, task.id, rounds, deps, holdout_id="hold-1")
    unknown = await _publish(env, task.id, rounds, deps, holdout_id="hold-1", model_sha="other")

    assert half.is_error and unknown.is_error and env.archive.artifacts(task.id) == ()
    assert registry.reads("hold-1") == []


async def test_a_holdout_of_another_project_reads_as_unknown_and_stays_unspent(env, tmp_path):
    registry = _registry(env)
    other_project, _ = env.other_project()
    registry.register(other_project, "hold-b", ["batch-b"], ["canopy_area_growth"], ["d-4", "d-5"])
    registry.register_model("hold-b", "model-sha", "features-sha", "prep-sha")
    task = env.task("researcher")
    rounds = _rounds(env, holdout=registry)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, holdout=registry)
    fields = {"task_id": task.id, "protocol_id": env.protocol.id, **PUBLISH_FIELDS}

    async def refusal(holdout_id: str):
        return await env.refusal(
            "researcher",
            "publish_research_report",
            deps,
            snapshots=rounds,
            holdout_id=holdout_id,
            model_sha="model-sha",
            **fields,
        )

    foreign, unknown = await refusal("hold-b"), await refusal("hold-none")

    assert (foreign.code, foreign.reason) == (unknown.code, unknown.reason)
    assert foreign.params == {"record_kind": "holdout", "record_id": "hold-b"}
    assert registry.reads("hold-b") == [] and env.archive.artifacts(task.id) == ()


async def test_a_holdout_evaluation_without_a_registry_is_an_error(env):
    task = env.task("researcher")
    rounds = _rounds(env)

    outcome = await _publish(env, task.id, rounds, holdout_id="hold-1", model_sha="m")

    assert outcome.is_error and env.archive.artifacts(task.id) == ()


async def test_protocol_rounds_nobody_has_run_are_not_missing_data(env):
    """Round 1 of a four-round protocol: rounds 2 to 4 are still to come, nothing is missing."""
    task = env.task("researcher")
    rounds = _rounds(env, (5.0, None, None, None))

    outcome = await _publish(env, task.id, rounds)

    reasons = _report(env, outcome)["reasons"]
    assert not any("缺失" in reason for reason in reasons), reasons


def test_a_started_round_left_out_of_the_report_still_counts_as_missing(env):
    from growbridge.agents.handlers_report import Frozen, _missing_fraction

    rows = (_measurement("e1", 5.0, "m1"), _measurement("e2", 4.0, "m2"))
    frozen = Frozen((), {"e1": 1, "e2": 2}, rows)
    metric = env.protocol.analysis.primary_endpoint

    assert _missing_fraction(env.protocol, frozen, metric, frozenset(), env.workflow.catalog) == 0
    assert _missing_fraction(
        env.protocol, frozen, metric, frozenset({3}), env.workflow.catalog
    ) == pytest.approx(1 / 3)


async def test_started_round_numbers_lists_the_rounds_with_a_started_stage(env):
    store = env.workflow.store
    assert store.started_round_numbers(env.project_id, env.protocol.id) == frozenset()

    await _running_stage(env)  # stage-1 belongs to env.round_id, the project's first round
    env.workflow.create_round(env.project_id, env.protocol.id, env.operator)

    assert store.started_round_numbers(env.project_id, env.protocol.id) == {1}
    assert store.started_round_numbers(env.project_id, "another-protocol") == frozenset()


async def test_server_notes_are_stored_with_their_code_in_both_languages(env):
    task = env.task("researcher")

    outcome = await _publish(env, task.id, _rounds(env))

    report = _report(env, outcome)
    assert report["model_limitations"] == ["one cultivar"]
    unverified = [n for n in report["notes"] if n["code"] == "treatment_unverified"]
    assert [n["params"]["round"] for n in unverified] == [1, 2, 3, 4]
    assert unverified[0]["kind"] == "limitation"
    assert unverified[0]["text"]["en"].startswith("The samples of round 1 record no level")
    assert unverified[0]["text"]["zh"] in report["limitations"]  # the plain text is unchanged
    reasons = [n for n in report["notes"] if n["kind"] == "reason"]
    assert [n["text"]["zh"] for n in reasons] == report["reasons"]
    assert report["conclusion_texts"] == {"en": "uncertain", "zh": "不确定"}
    assert _payload(outcome)["server_notes"][0].keys() == {"en", "zh"}


async def test_a_misspelled_metric_is_reported_as_unresolved(env):
    task = env.task("researcher")
    env.archive.add_measurement(_measurement("e1", 9.0, "typo", metric="heigth"))

    outcome = await _publish(env, task.id, _rounds(env))

    (found,) = [n for n in _report(env, outcome)["notes"] if n["code"] == "unresolved_metrics"]
    assert found["params"]["count"] == 1


def _with_tasks(env, number: int, done: int, planned: int = 4, frozen_at=None) -> dict:
    """A frozen round whose snapshot holds ``planned`` watering occurrences, ``done`` recorded.
    It is frozen at ``frozen_at``, by default once every occurrence is past its deadline."""
    from growbridge.archive.models import TaskRecord
    from growbridge.planning.manual_tasks import ON_TIME_SECONDS, Occurrence

    name = f"e{number}"
    env.stage_for(name, number)
    _samples(env, name, light=ALLOCATED_LIGHT[number])
    env.archive.add_measurement(_measurement(name, VALUES[number - 1], f"m{number}"))
    items = [
        Occurrence(task_id="water", kind="irrigation", due_at=START + 1 + i) for i in range(planned)
    ]
    for item in items[:done]:
        env.archive.add_task_record(
            TaskRecord(
                id=f"rec-{name}-{item.due_at}",
                experiment_id=name,
                stage_id="stage-1",
                task_id="water",
                kind="irrigation",
                due_at=item.due_at,
                outcome="done",
                done_at=item.due_at,
                operator="op-1",
                recorded_at=item.due_at,
            )
        )
    env.clock.wall = START + 10 + ON_TIME_SECONDS + 1 if frozen_at is None else frozen_at
    shot = snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2, schedule=items)
    return {"snapshot_id": shot.id, "round": number}


async def test_manual_tasks_not_done_in_time_are_a_deviation(env, tmp_path):
    task = env.task("researcher")
    rounds = [_with_tasks(env, n, done=4 if n != 2 else 1) for n in (1, 2, 3, 4)]
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    outcome = await _publish(env, task.id, rounds, deps)

    body = _payload(outcome)
    assert body["label"] == "exploratory"  # 1 of 4 experiments deviated, over the 0.1 limit
    check = {d["round"]: (d["missed"], d["total"]) for d in body["manual_task_check"]}
    assert check == {1: (0, 4), 2: (3, 4), 3: (0, 4), 4: (0, 4)}
    (missed,) = [n for n in _report(env, outcome)["notes"] if n["code"] == "manual_tasks_missed"]
    assert missed["text"]["en"] == (
        "Round 2: 3 of 4 planned manual tasks were not done on time (irrigation 3)"
    )


async def test_tasks_still_in_their_window_when_frozen_are_unchecked_not_missed(env, tmp_path):
    """Frozen at the window end, round 2's three unrecorded tasks may still be done on time: no
    deviation, but the check is incomplete, so the result cannot be confirmatory."""
    task = env.task("researcher")
    end = START + 10
    rounds = [_with_tasks(env, n, done=4 if n != 2 else 1, frozen_at=end) for n in (1, 2, 3, 4)]
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    outcome = await _publish(env, task.id, rounds, deps)

    body = _payload(outcome)
    check = {
        d["round"]: (d["missed"], d["total"], d["unsettled"]) for d in body["manual_task_check"]
    }
    assert check == {1: (0, 4, 0), 2: (0, 1, 3), 3: (0, 4, 0), 4: (0, 4, 0)}
    assert body["label"] == "exploratory"
    notes = {n["code"]: n for n in _report(env, outcome)["notes"]}
    assert notes["manual_tasks_unsettled"]["kind"] == "limitation"
    assert notes["manual_tasks_unsettled"]["params"] == {"round": 2, "open": 3, "planned": 4}
    assert notes["manual_tasks_unchecked"]["kind"] == "reason"
    manifest = env.archive.root / "snapshots" / rounds[1]["snapshot_id"] / snapshots.MANIFEST
    assert json.loads(manifest.read_text())["manual_tasks_judged_at"] == end


async def test_tasks_all_done_before_a_freeze_at_the_window_end_are_fully_checked(env, tmp_path):
    task = env.task("researcher")
    rounds = [_with_tasks(env, n, done=4, frozen_at=START + 10) for n in (1, 2, 3, 4)]
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    body = _payload(await _publish(env, task.id, rounds, deps))

    assert body["label"] == "confirmatory"
    assert all(d["unsettled"] == 0 for d in body["manual_task_check"])


async def test_manual_tasks_all_done_keep_the_result_confirmatory(env, tmp_path):
    task = env.task("researcher")
    rounds = [_with_tasks(env, n, done=4) for n in (1, 2, 3, 4)]
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path)

    body = _payload(await _publish(env, task.id, rounds, deps))

    assert body["label"] == "confirmatory"
    assert all(d["missed"] == 0 for d in body["manual_task_check"])


async def test_the_freeze_tool_holds_the_planned_tasks_and_their_records(env):
    from growbridge.archive.models import ManualTask

    tasks = (ManualTask(id="water", kind="irrigation", at="10:00", seconds=5),)  # due at START
    await _running_stage(env, manual_tasks=tasks)
    env.clock.advance(20)

    body = _payload(await _inspect(env, stage_id="stage-1"))
    shot = _payload(
        await env.invoke(
            "researcher", "freeze_dataset", None, task_id=_task_id(env), stage_id="stage-1"
        )
    )

    assert body["manual_tasks"] == {
        "planned": 1,
        "by_kind": {"irrigation": {"open": 1}},
        "judged": 0,  # still within its two hours: not yet missed
        "not_done_in_time": 0,
    }
    files = env.archive.snapshot(shot["snapshot_id"]).files
    assert {"manual_tasks.jsonl", "task_records.jsonl"} <= set(files)


async def test_not_run_appears_in_the_dataset_export(env):
    """A system "did not run" record reaches the frozen snapshot's task_records.jsonl whole,
    reads back, and counts as not done for the manual-task check."""
    from growbridge.archive.models import TaskRecord
    from growbridge.planning.manual_tasks import ON_TIME_SECONDS, Occurrence, missed

    name = "e1"
    env.stage_for(name)
    item = Occurrence(task_id="water", kind="irrigation", due_at=START + 1)
    env.archive.add_task_record(
        TaskRecord(
            id="rec-not-run",
            experiment_id=name,
            stage_id="stage-1",
            task_id="water",
            kind="irrigation",
            due_at=item.due_at,
            outcome="not_run",
            not_run_reason="link_down",
            operator="system:auto-irrigation",
            recorded_at=item.due_at + 5,
        )
    )
    env.clock.wall = START + 10 + ON_TIME_SECONDS + 1
    shot = snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2, schedule=[item])
    path = env.archive.root / "snapshots" / shot.id / "task_records.jsonl"
    rows = [TaskRecord.model_validate_json(x) for x in path.read_text().splitlines()]
    assert [(r.outcome, r.not_run_reason) for r in rows] == [("not_run", "link_down")]
    assert missed([item], rows, START + 10, env.clock.wall) == (1, 1, {"irrigation": 1})
