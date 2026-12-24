"""``list_project_rounds``: a model sees every round and snapshot of its own project, a page at a
time, whether each snapshot's pre-registered run is over, and nothing about held-out data."""

import json
import threading

import pytest
from dispatch_helpers import call
from test_dispatch_memory import memory
from test_dispatch_researcher import (
    HOLE,
    RecordingSandbox,
    _deps_with_confirmatory_runs,
    _experiment,
    _payload,
    _publish,
    _registry,
    _rounds,
    _to_analysis,
)
from test_replay import make_for, record

from growbridge.agents import memory_rounds
from growbridge.agents.memory_project import MAX_SNAPSHOTS, MAX_STAGES
from growbridge.agents.replay import ReplayClock, replay_trace
from growbridge.agents.tools import ROLE_TOOLS
from growbridge.archive import snapshot as snapshots
from growbridge.ports import Denied
from growbridge.research.analysis import ConfirmatoryRunner
from growbridge.research.sandbox import SandboxResult
from growbridge.sim.clock import START
from growbridge.sim.fixtures import make_protocol
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

TOOL = "list_project_rounds"


async def _list(env, deps=None, role="planner", **fields) -> dict:
    deps = deps or env.make_deps(memory=memory(env))
    return _payload(await env.invoke(role, TOOL, deps, **fields))


def _only(body: dict, round_id: str) -> dict:
    (found,) = [r for r in body["rounds"] if r["round_id"] == round_id]
    return found


def _runner(env, tmp_path, sandbox=None) -> ConfirmatoryRunner:
    return ConfirmatoryRunner(
        env.db, env.clock, sandbox or RecordingSandbox(), tmp_path / "confirmatory"
    )


def _frozen_script(env, runner, tmp_path):
    script = tmp_path / "registered.py"
    script.write_text("print('frozen')\n")
    runner.freeze_analysis(env.protocol, script)
    return script


def _run(env, runner, script, snapshot_id: str) -> None:
    snap = env.archive.snapshot(snapshot_id)
    runner.run(env.protocol, snap, env.archive.root / "snapshots" / snap.id, script)


# --- who has it, and its scope ---------------------------------------------------------------


async def test_every_role_has_the_tool_and_it_only_reads(env):
    for role, built in env.tools().items():
        (tool,) = [t for t in built if t.name == TOOL]
        assert TOOL in ROLE_TOOLS[role]
        assert not (tool.writes or tool.sandbox or tool.external or tool.reads_web)


async def test_only_rounds_of_the_tasks_own_project_are_listed(env):
    other, theirs = env.other_project()

    body = await _list(env)

    assert [r["round_id"] for r in body["rounds"]] == [env.round_id]
    assert body["rounds_in_project"] == 1
    assert theirs not in json.dumps(body) and other not in json.dumps(body)


async def test_another_projects_round_as_the_page_start_reads_as_unknown(env):
    _, theirs = env.other_project()
    deps = env.make_deps(memory=memory(env))

    seen = await env.invoke("planner", TOOL, deps, before_round_id=theirs)
    absent = await env.invoke("planner", TOOL, deps, before_round_id="round-nowhere")

    assert seen.is_error and absent.is_error
    assert seen.content.replace(theirs, "<id>") == absent.content.replace("round-nowhere", "<id>")


async def test_outside_a_dispatch_it_is_refused(env):
    outcome = await env.invoke_unbound("planner", TOOL, env.make_deps(memory=memory(env)))

    assert outcome.is_error and "no task is running" in outcome.content


async def test_without_memory_it_says_so(env):
    outcome = await env.invoke("planner", TOOL, env.make_deps())

    assert outcome.is_error and "history is not available" in outcome.content


async def test_an_experiment_another_project_also_claims_shows_no_snapshots(env):
    shot = _experiment(env, 1, 5.0)
    other, _ = env.other_project()
    store = env.workflow.store
    row = store.stage("stage-b").model_copy(update={"stage_id": "stage-c", "experiment_id": "e1"})
    store.add_stage(row)

    body = await _list(env)

    assert body["rounds"][0]["snapshots"] == [] and shot not in json.dumps(body)
    assert body["rounds"][0]["snapshots_unavailable"] is True
    assert other not in json.dumps(body)


# --- paging ----------------------------------------------------------------------------------


async def test_many_rounds_come_newest_first_in_pages_that_say_what_is_left_out(env):
    env.round_at(18)
    rows = env.db.query(
        "SELECT id FROM wf_rounds WHERE project_id = ? ORDER BY rowid DESC", (env.project_id,)
    )
    newest_first = [row["id"] for row in rows]

    first = await _list(env)
    second = await _list(env, before_round_id=first["next_before_round_id"])

    assert first["rounds_in_project"] == second["rounds_in_project"] == 18
    assert (len(first["rounds"]), first["older_rounds_left_out"]) == (10, 8)
    assert (len(second["rounds"]), second["older_rounds_left_out"]) == (8, 0)
    assert second["next_before_round_id"] is None
    assert [r["round_id"] for r in first["rounds"] + second["rounds"]] == newest_first
    assert [r["protocol_round"] for r in first["rounds"]] == list(range(18, 8, -1))


async def test_a_round_made_between_two_pages_repeats_and_skips_nothing(env):
    env.round_at(5)
    first = await _list(env, limit=2)
    env.round_at(6)

    second = await _list(env, limit=2, before_round_id=first["next_before_round_id"])

    numbers = [r["protocol_round"] for r in first["rounds"] + second["rounds"]]
    assert numbers == [5, 4, 3, 2]


@pytest.mark.parametrize("limit", [0, 21])
async def test_a_page_size_out_of_range_is_refused(env, limit):
    deps = env.make_deps(memory=memory(env))

    outcome = await env.invoke("planner", TOOL, deps, limit=limit)

    assert outcome.is_error and "invalid input" in outcome.content


async def test_a_full_page_of_busy_rounds_stays_small(env):
    env.round_at(100)
    store = env.workflow.store
    template = store.stage(env.stage_for("e1", 1))
    rounds = [r["round_id"] for r in (await _list(env))["rounds"]]
    for round_id in rounds:
        for n in range(MAX_STAGES + 3):
            ids = {"stage_id": f"stage-{round_id}-{n}", "experiment_id": f"exp-{round_id}"}
            store.add_stage(template.model_copy(update={**ids, "round_id": round_id}))

    body = await _list(env)

    for listed in body["rounds"]:
        assert len(listed["stages"]) == MAX_STAGES and listed["older_stages_left_out"] == 3
        assert listed["stages"][-1]["stage_id"].endswith(f"-{MAX_STAGES + 2}")  # the newest kept
    assert len(json.dumps(body)) < 25_000


# --- rounds and stages -----------------------------------------------------------------------


async def test_a_round_names_its_protocol_in_the_language_of_the_bound_task(env):
    deps = env.make_deps(memory=memory(env))
    chinese = env.task("planner", "ev-chinese", language="zh")

    body = _payload(await env.invoke_as(chinese.id, "planner", TOOL, deps))

    (listed,) = body["rounds"]
    assert listed["protocol_name"] == "协议 1"
    assert (listed["protocol_id"], listed["protocol_version"]) == (env.protocol.id, 1)
    assert listed["state"] == "designing" and listed["report"] is None


async def test_a_stage_stopped_and_redone_is_listed_twice_under_one_place(env):
    protocol = make_protocol(
        id="protocol-2", project_id=env.project_id, stages=("vegetative", "flowering")
    )
    env.workflow.save_protocol(protocol, env.operator)
    env.protocol = protocol
    env.round_id = env.workflow.create_round(env.project_id, protocol.id, env.operator)
    for stage in ("stage-1", "stage-2", "stage-3"):
        env.workflow.submit_run_sheet(env.round_id, env.sheet(stage), env.operator)
        if stage == "stage-1":
            await env.workflow.stop_stage(stage, env.operator)
            await env.workflow.choose_after_stop(env.round_id, "redo", env.operator)

    stages = _only(await _list(env), env.round_id)["stages"]

    assert [(s["stage_index"], s["stage_name"], s["attempt"]) for s in stages] == [
        (1, "vegetative", 1),
        (1, "vegetative", 2),
        (2, "flowering", 1),
    ]
    assert [s["state"] for s in stages] == ["stopped", "pending_review", "pending_review"]


async def test_a_place_that_was_never_recorded_stays_empty(env):
    env.workflow.submit_run_sheet(env.round_id, env.sheet(), env.operator)
    env.db.execute("UPDATE wf_stages SET protocol_stage = NULL")

    (stage,) = (await _list(env))["rounds"][0]["stages"]

    assert (stage["stage_index"], stage["stage_name"], stage["attempt"]) == (None, None, None)


# --- snapshots and their pre-registered runs -------------------------------------------------


async def test_an_invalidated_snapshot_is_marked_and_a_later_version_is_not(env):
    old = _experiment(env, 1, 5.0)
    env.archive.mark_dependents_invalid("m1")
    new = snapshots.freeze(env.archive, "e1", env.clock, START, START + 10, 1, 2).id

    listed = (await _list(env))["rounds"][0]["snapshots"]

    assert [(s["snapshot_id"], s["version"], s["invalidated"]) for s in listed] == [
        (new, 2, False),
        (old, 1, True),
    ]
    assert {s["experiment_id"] for s in listed} == {"e1"}


async def test_a_snapshot_that_cannot_be_given_to_one_round_says_so(env):
    """Older data may have one experiment in two rounds; a report on it is refused."""
    _experiment(env, 1, 5.0)
    _experiment(env, 2, 4.0)
    store = env.workflow.store
    row = store.stage("stage-of-e1")
    again = {"stage_id": "stage-again", "round_id": env.round_at(3)}
    store.add_stage(row.model_copy(update=again))

    body = await _list(env)

    third, second, first = (r["snapshots"][0] for r in body["rounds"])
    assert first["experiment_in_several_rounds"] is third["experiment_in_several_rounds"] is True
    assert "experiment_in_several_rounds" not in second


async def test_only_the_newest_snapshots_of_a_round_are_listed(env):
    _experiment(env, 1, 5.0)
    for _ in range(MAX_SNAPSHOTS + 1):
        snapshots.freeze(env.archive, "e1", env.clock, START, START + 10, 1, 2)

    listed = (await _list(env))["rounds"][0]

    versions = [s["version"] for s in listed["snapshots"]]
    assert versions == list(range(MAX_SNAPSHOTS + 2, 2, -1))
    assert listed["older_snapshots_left_out"] == 2


async def test_the_run_of_a_snapshot_is_missing_pending_done_or_failed(env, tmp_path):
    shots = [_experiment(env, n, 5.0) for n in (1, 2, 3, 4)]

    class Failing(RecordingSandbox):
        def run(self, script, snapshot_dir, out_dir, timeout):
            return SandboxResult(exit_code=1, stdout="", stderr="no", timed_out=False)

    good = _runner(env, tmp_path)
    script = _frozen_script(env, good, tmp_path)
    _run(env, good, script, shots[1])
    _run(env, good, script, shots[2])
    env.db.execute("UPDATE research_runs SET finished_at = NULL WHERE snapshot_id = ?", (shots[1],))
    _run(env, _runner(env, tmp_path, Failing()), script, shots[3])
    deps = env.make_deps(memory=memory(env), runner=good)

    body = await _list(env, deps)

    shown = {
        s["snapshot_id"]: s["confirmatory_run"] for r in body["rounds"] for s in r["snapshots"]
    }
    assert [shown[s] for s in shots] == ["missing", "pending", "done", "failed"]


async def test_a_snapshot_whose_run_can_never_start_is_marked_incomplete(env, tmp_path):
    whole = _experiment(env, 1, 5.0)
    holed = _experiment(env, 2, 4.0, seconds=HOLE)
    runner = _runner(env, tmp_path)
    script = _frozen_script(env, runner, tmp_path)
    with pytest.raises(Denied) as refused:
        _run(env, runner, script, holed)
    assert refused.value.reason == "snapshot_not_complete"

    body = await _list(env, env.make_deps(memory=memory(env), runner=runner))

    shown = {s["snapshot_id"]: s for r in body["rounds"] for s in r["snapshots"]}
    assert (shown[whole]["complete"], shown[holed]["complete"]) == (True, False)


@pytest.mark.parametrize("own_script", [False, True], ids=["no-script", "own-script"])
async def test_a_run_counts_under_the_protocol_version_of_its_round(env, tmp_path, own_script):
    shot = _experiment(env, 1, 5.0)
    runner = _runner(env, tmp_path)
    _run(env, runner, _frozen_script(env, runner, tmp_path), shot)
    later = env.protocol.model_copy(update={"version": 2})
    env.workflow.save_protocol(later, env.operator)
    if own_script:
        runner.freeze_analysis(later, b"print('version 2')\n")

    body = await _list(env, env.make_deps(memory=memory(env), runner=runner))

    listed = _only(body, env.round_id)
    assert listed["protocol_version"] == 1
    assert [s["confirmatory_run"] for s in listed["snapshots"]] == ["done"]


async def test_without_a_registered_script_no_run_is_called_missing(env, tmp_path):
    _experiment(env, 1, 5.0)
    deps = env.make_deps(memory=memory(env), runner=_runner(env, tmp_path))

    (shot,) = (await _list(env, deps))["rounds"][0]["snapshots"]
    (unknown,) = (await _list(env))["rounds"][0]["snapshots"]

    assert shot["confirmatory_run"] == "not_registered"
    assert unknown["confirmatory_run"] == "unknown"  # this service has no analysis runner


# --- reports and held-out data ---------------------------------------------------------------


async def test_a_delivered_round_shows_its_reports_label_and_conclusion(env, tmp_path):
    rounds = _rounds(env)
    _to_analysis(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, memory=memory(env))
    await _publish(env, env.task("researcher").id, rounds, deps, round_id=env.round_id)

    listed = _only(await _list(env, deps), env.round_id)

    assert listed["state"] == "delivered"
    assert set(listed["report"]) == {"label", "conclusion"}
    env.archive.mark_dependents_invalid("m1")
    again = _only(await _list(env, deps), env.round_id)
    assert set(again["report"]) == {"invalid", "label"}


async def test_a_report_that_read_a_holdout_shows_only_that(env, tmp_path):
    registry = _registry(env)
    rounds = _rounds(env, holdout=registry)
    _to_analysis(env)
    mem = memory(env, holdout=registry)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, holdout=registry, memory=mem)
    read = {"holdout_id": "hold-1", "model_sha": "model-sha"}
    await _publish(env, env.task("researcher").id, rounds, deps, round_id=env.round_id, **read)

    listed = _only(await _list(env, deps), env.round_id)

    assert set(listed["report"]) == {"held_out", "label"}


async def test_held_out_rows_change_nothing_in_the_answer(env):
    """A snapshot frozen while a held-out batch had outcomes reads like one without any, but for
    its ids: no count, no value and no flag tells them apart."""
    registry = _registry(env)
    held = _experiment(env, 1, 987.5, batch="batch-h", holdout=registry)
    plain = _experiment(env, 2, None, holdout=registry)
    deps = env.make_deps(memory=memory(env, holdout=registry), holdout=registry)

    body = await _list(env, deps)

    shown = {s["snapshot_id"]: s for r in body["rounds"] for s in r["snapshots"]}
    ids = ("snapshot_id", "experiment_id")
    first, second = ({k: v for k, v in shown[i].items() if k not in ids} for i in (held, plain))
    assert first == second
    text = json.dumps(body)
    assert not any(word in text for word in ("987.5", "batch-h", "hold-1", "held", "withheld"))


# --- the event loop, and replay --------------------------------------------------------------


async def test_report_files_are_hashed_and_read_off_the_event_loop(env, tmp_path, monkeypatch):
    rounds = _rounds(env)
    _to_analysis(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, memory=memory(env))
    await _publish(env, env.task("researcher").id, rounds, deps, round_id=env.round_id)
    threads = []
    real = memory_rounds.file_digest
    monkeypatch.setattr(
        memory_rounds,
        "file_digest",
        lambda path: threads.append(threading.current_thread()) or real(path),
    )

    await _list(env, deps)

    assert threads and threading.main_thread() not in threads


async def test_a_correction_while_the_reports_are_read_counts(env, tmp_path, monkeypatch):
    rounds = _rounds(env)
    _to_analysis(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, memory=memory(env))
    await _publish(env, env.task("researcher").id, rounds, deps, round_id=env.round_id)
    real = memory_rounds.file_digest

    def corrected_meanwhile(path):
        env.archive.mark_dependents_invalid("m1")
        return real(path)

    monkeypatch.setattr(memory_rounds, "file_digest", corrected_meanwhile)

    listed = _only(await _list(env, deps), env.round_id)

    assert set(listed["report"]) == {"invalid", "label"}


async def test_a_recorded_call_replays_the_same(env, tmp_path):
    env.round_at(3)
    env.task("planner")
    deps = env.make_deps(memory=memory(env))
    client = ScriptedClient([tool_reply(call(TOOL, limit=2)), text_reply("read")])
    trace = await record(env, client, tmp_path, deps=deps)
    clock = ReplayClock(trace.run["at"], trace.run["clock_synced"])

    report = await replay_trace(trace, make_for(env, deps), clock)

    (step,) = report.steps
    assert step.name == TOOL and step.same and not step.external


async def test_a_trace_from_before_the_tool_still_replays(env, tmp_path):
    env.task("planner")
    deps = env.make_deps(memory=memory(env))
    now = env.tools(deps)
    before = {role: [t for t in tools if t.name != TOOL] for role, tools in now.items()}
    client = ScriptedClient(
        [tool_reply(call("read_round_history", round_id=env.round_id)), text_reply("read")]
    )
    trace = await record(env, client, tmp_path, tools=before)
    clock = ReplayClock(trace.run["at"], trace.run["clock_synced"])

    report = await replay_trace(trace, make_for(env, deps), clock)

    assert [step.same for step in report.steps] == [True]
