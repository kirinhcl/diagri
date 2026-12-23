"""``read_round_history``: a model reads one round of its own project, and nothing of another's."""

import asyncio
import json
import threading
from pathlib import Path

import pytest
from dispatch_helpers import call
from test_dispatch_researcher import (
    _deps_with_confirmatory_runs,
    _payload,
    _publish,
    _registry,
    _rounds,
    _to_analysis,
)
from test_dispatch_snapshot_hash_thread import (
    STUCK_SECONDS,
    TEST_SECONDS,
    HeldVerify,
    _correct,
)
from test_replay import make_for, record
from vocab_support import TEST_CATALOG

from growbridge.agents.memory import build_history
from growbridge.agents.memory_rounds import load_report, round_record
from growbridge.agents.memory_sources import MemorySources
from growbridge.agents.replay import ReplayClock, replay_trace
from growbridge.agents.tools import ROLE_TOOLS
from growbridge.archive import readings
from growbridge.archive.ids import file_digest
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    RightKind,
    SampleRecord,
)
from growbridge.archive.snapshot import Stopped
from growbridge.observer import episodes
from growbridge.research.holdout import HoldoutRegistry
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.workflow.states import RoundState, StageState, TaskState

TOOL = "read_round_history"
DAY = 86400.0


def memory(env, holdout=None) -> MemorySources:
    return MemorySources(
        workflow=env.workflow,
        archive=env.archive,
        book=None,
        notes=None,
        holdout=holdout,
        clock=env.clock,
        timezone="UTC",
        device_id=None,
        multi_user=False,
    )


async def test_reads_a_round_of_its_own_project(env):
    deps = env.make_deps(memory=memory(env))

    outcome = await env.invoke("planner", TOOL, deps, round_id=env.round_id)

    body = json.loads(outcome.content)
    assert not outcome.is_error and body["round_id"] == env.round_id
    assert body["report"] is None and body["decisions"] == []
    assert isinstance(body["episodes"], list)


async def test_the_round_names_its_protocol_in_the_language_of_the_bound_task(env):
    deps = env.make_deps(memory=memory(env))
    english = env.task("planner", "ev-english", language="en")
    chinese = env.task("planner", "ev-chinese", language="zh")

    en = await env.invoke_as(english.id, "planner", TOOL, deps, round_id=env.round_id)
    zh = await env.invoke_as(chinese.id, "planner", TOOL, deps, round_id=env.round_id)

    assert json.loads(en.content)["protocol_name"] == "Protocol 1"
    assert json.loads(zh.content)["protocol_name"] == "协议 1"


async def test_other_project_round_reads_as_unknown(env):
    _, theirs = env.other_project()
    deps = env.make_deps(memory=memory(env))

    seen = await env.invoke("planner", TOOL, deps, round_id=theirs)
    absent = await env.invoke("planner", TOOL, deps, round_id="round-nowhere")

    assert seen.is_error and absent.is_error
    assert seen.content.replace(theirs, "<id>") == absent.content.replace("round-nowhere", "<id>")


async def test_every_role_has_the_tool(env):
    deps = env.make_deps(memory=memory(env))

    for role, built in env.tools(deps).items():
        assert TOOL in ROLE_TOOLS[role] and TOOL in {tool.name for tool in built}


async def test_outside_a_dispatch_it_is_refused(env):
    deps = env.make_deps(memory=memory(env))

    outcome = await env.invoke_unbound("planner", TOOL, deps, round_id=env.round_id)

    assert outcome.is_error and "no task is running" in outcome.content


async def test_without_memory_it_says_so(env):
    outcome = await env.invoke("planner", TOOL, env.make_deps(), round_id=env.round_id)

    assert outcome.is_error and "history is not available" in outcome.content


async def test_held_out_round_through_tool_and_context(env, tmp_path):
    registry = _registry(env)
    mem = memory(env, holdout=registry)
    rounds = _rounds(env, holdout=registry)
    _to_analysis(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, holdout=registry, memory=mem)
    read = {"holdout_id": "hold-1", "model_sha": "model-sha"}
    held = env.task("researcher")
    await _publish(env, held.id, rounds, deps, round_id=env.round_id, **read)
    assert env.workflow.round_state(env.round_id) is RoundState.DELIVERED
    plain = _payload(await _publish(env, env.task("researcher", "ev-2").id, rounds, deps))

    tool = json.loads((await env.invoke("planner", TOOL, deps, round_id=env.round_id)).content)
    (summary,) = build_history(mem, env.project_id, ())["rounds"]

    for shown in (tool["report"], summary["report"]):
        assert set(shown) == {"held_out", "label"} and shown["held_out"] is True
    assert "effect" not in json.dumps(tool) and "p_value" not in json.dumps(summary)
    downgrade, body = load_report(mem, env.project_id, plain["artifact_id"])
    assert downgrade is None and body["estimate"]["effect"] is not None


def _stage(env, started: float, ended: float | None):
    """stage-1 of the main round, started at ``started`` and ended at ``ended`` (None: running)."""
    from growbridge.workflow.states import StageState

    env.workflow.submit_run_sheet(env.round_id, env.sheet(), env.operator)
    store = env.workflow.store
    row = store.stage("stage-1")
    state = StageState.RUNNING if ended is None else StageState.ENDED
    store.update_stage(row, started_at=started, state=state, state_at=ended or started)
    return row.experiment_id


async def test_the_tool_reads_samples_only_inside_the_round(env, monkeypatch):
    now = env.clock.now()
    start, end = now - 90 * 86400, now - 89 * 86400
    _stage(env, start, end)
    store = env.workflow.store
    later = {"stage_id": "stage-later", "round_id": "round-later", "experiment_id": "exp-later"}
    store.add_stage(
        store.stage("stage-1").model_copy(
            update={**later, "started_at": now - 10 * 86400, "state_at": now - 9 * 86400}
        )
    )
    calls = []
    real = readings.countable_times
    monkeypatch.setattr(
        readings,
        "countable_times",
        lambda db, exp, a, b: calls.append((a, b)) or real(db, exp, a, b),
    )

    await env.invoke("planner", TOOL, env.make_deps(memory=memory(env)), round_id=env.round_id)

    assert calls and all(start <= a and b <= end for a, b in calls)


async def test_the_tool_shows_a_running_rounds_episodes_up_to_now(env):
    from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind

    now = env.clock.now()
    experiment = _stage(env, now - 2 * 86400, None)
    env.archive.append_action(
        ActionRecord(
            request_id="req-hot",
            state=ActionState.CONFIRMED,
            channel=Channel.EXHAUST,
            planned_level=100,
            right_number=1,
            right_kind=RightKind.PROTECTION,
            trigger="protect:hot",
            created_at=now - 3600,
            experiment_id=experiment,
            stage_id="stage-1",
        )
    )
    deps = env.make_deps(memory=memory(env))

    body = json.loads((await env.invoke("planner", TOOL, deps, round_id=env.round_id)).content)

    assert [e["subject"] for e in body["episodes"] if e["kind"] == "protection"] == ["hot"]


# --- the samples are read in a thread --------------------------------------------------------


class HeldRead(HeldVerify):
    """``episodes.read_gaps`` that waits, on whatever thread calls it, until the loop lets it go."""

    def __init__(self, real):
        super().__init__(real)
        self.finished = threading.Event()
        self.stop: threading.Event | None = None
        self.failure: BaseException | None = None

    def __call__(self, archive, windows, stop=None):
        self.stop = stop
        self.entered.set()
        self.released_in_time &= self.release.wait(STUCK_SECONDS)
        try:
            return self.real(archive, windows, stop)
        except BaseException as error:
            self.failure = error
            raise
        finally:
            self.finished.set()


@pytest.fixture
def hold_read(monkeypatch):
    """``hold_read()`` makes every read of the gaps from then on wait for its release."""
    made = []

    def install() -> HeldRead:
        read = HeldRead(episodes.read_gaps)
        monkeypatch.setattr(episodes, "read_gaps", read)
        made.append(read)
        return read

    yield install
    for read in made:
        read.release.set()


def _protected(env, experiment: str, at: float) -> None:
    env.archive.append_action(
        ActionRecord(
            request_id=f"req-{at}",
            state=ActionState.CONFIRMED,
            channel=Channel.EXHAUST,
            planned_level=100,
            right_number=1,
            right_kind=RightKind.PROTECTION,
            trigger="protect:hot",
            created_at=at,
            experiment_id=experiment,
            stage_id="stage-1",
        )
    )


def _eventful_round(env, running: bool) -> str:
    """A stage of a day with a sample a minute but for three hours, a protection and a frozen
    sensor, after a short stage without samples. Returns the long stage's experiment."""
    now = env.clock.now()
    start = now - DAY
    experiment = _stage(env, start, None if running else now - 3600)
    store = env.workflow.store
    short = {"stage_id": "stage-0", "experiment_id": "exp-0", "state": StageState.ENDED}
    times = {"started_at": start - 3 * 3600, "state_at": start - 3600}
    store.add_stage(store.stage("stage-1").model_copy(update={**short, **times}))
    for minute in range(24 * 60):
        if not 6 * 60 <= minute < 9 * 60:
            at = start + minute * 60
            env.archive.append_sample(
                SampleRecord(
                    id=f"s-{minute}",
                    experiment_id=experiment,
                    stage_id="stage-1",
                    device_id="SIMULATED",
                    captured_at=at,
                    received_at=at,
                    clock_synced=True,
                )
            )
    _protected(env, experiment, start + 7200)
    env.archive.open_frozen("co2", 412.0, start + 3600)
    env.clock.advance(1)  # detected before the round is read
    return experiment


def _read_at_once(mem: MemorySources, project_id: str, round_id: str) -> str:
    """The tool's answer as it was when everything was read at once, on the event loop."""
    store, now = mem.workflow.store, mem.clock.now()
    started = [s for s in store.stages_of_round(round_id) if s.started_at is not None]
    windows = [episodes.stage_window(stage, now) for stage in started]
    since, until = min(a for a, _, _ in windows), max(b for _, b, _ in windows)
    reads = (store, mem.archive, mem.book, project_id, since, until, mem.multi_user)
    found = [
        e.model_dump(mode="json")
        for e in episodes.project_episodes(*reads, windows=windows)
        if any(a <= e.start <= b for a, b, _ in windows)
    ]
    whole = {**round_record(mem, project_id, round_id), "episodes": found}
    return json.dumps(whole, ensure_ascii=False)


@pytest.mark.parametrize("running", [True, False], ids=["running", "ended"])
async def test_the_answer_is_the_one_read_at_once(env, running):
    _eventful_round(env, running)
    mem = memory(env)
    expected = _read_at_once(mem, env.project_id, env.round_id)

    outcome = await env.invoke("planner", TOOL, env.make_deps(memory=mem), round_id=env.round_id)

    assert not outcome.is_error and outcome.content == expected
    kinds = [e["kind"] for e in json.loads(expected)["episodes"]]
    assert "protection" in kinds and kinds.count("data_gap") >= 2
    assert ("frozen" in kinds) is running  # found after the ended stages' last moment


async def test_the_episodes_are_as_of_the_moment_the_read_began(env, hold_read):
    experiment = _eventful_round(env, running=True)
    mem = memory(env)
    before = json.loads(_read_at_once(mem, env.project_id, env.round_id))["episodes"]
    held = hold_read()

    def an_hour_passes():
        env.clock.advance(3600)
        now = env.clock.now()
        _protected(env, experiment, now - 60)
        env.archive.open_frozen("temp", 20.0, now - 1800)
        row = env.workflow.store.stage("stage-1")
        env.workflow.store.update_stage(row, state=StageState.ENDED, state_at=now)

    outcome = await held.during(
        env.invoke("planner", TOOL, env.make_deps(memory=mem), round_id=env.round_id),
        an_hour_passes,
    )

    assert json.loads(outcome.content)["episodes"] == before


def _without_holdout_field(env, artifact_id: str) -> None:
    """The report as one written before reports named their holdout: any may be behind it."""
    artifact = env.archive.artifact(artifact_id)
    path = Path(artifact.path)
    body = {k: v for k, v in json.loads(path.read_text()).items() if k != "holdout_id"}
    path.write_text(json.dumps(body))
    old = artifact.model_copy(update={"sha256": file_digest(path)})
    env.db.execute(
        "UPDATE artifacts SET body = ? WHERE id = ?", (old.model_dump_json(), artifact_id)
    )


@pytest.mark.parametrize(
    ("change", "shown_as"),
    [(lambda env: _correct(env, "m1", "e1"), "invalid"), (_registry, "held_out")],
    ids=["correction", "holdout"],
)
async def test_a_report_that_may_no_longer_be_used_is_not_shown(env, hold_read, change, shown_as):
    rounds, task = _rounds(env), env.task("researcher")
    _to_analysis(env)
    published = _payload(await _publish(env, task.id, rounds, round_id=env.round_id))
    _without_holdout_field(env, published["artifact_id"])
    mem = memory(env, holdout=HoldoutRegistry(env.db, env.clock, catalog=TEST_CATALOG))
    downgrade, body = load_report(mem, env.project_id, published["artifact_id"])
    assert downgrade is None and body is not None  # usable when the call begins

    outcome = await hold_read().during(
        env.invoke("planner", TOOL, env.make_deps(memory=mem), round_id=env.round_id),
        lambda: change(env),
    )

    report = json.loads(outcome.content)["report"]
    assert set(report) == {shown_as, "label"} and report[shown_as] is True


async def test_a_round_of_another_project_is_refused_before_its_samples_are_read(env, hold_read):
    _, theirs = env.other_project()
    held = hold_read()
    deps = env.make_deps(memory=memory(env))

    outcome = await env.invoke("planner", TOOL, deps, round_id=theirs)

    assert outcome.is_error and f"unknown round {theirs}" in outcome.content
    assert not held.entered.is_set()


async def test_a_round_that_leaves_the_project_during_the_read_reads_as_unknown(env, hold_read):
    other, _ = env.other_project()
    deps = env.make_deps(memory=memory(env))

    outcome = await hold_read().during(
        env.invoke("planner", TOOL, deps, round_id=env.round_id),
        lambda: env.db.execute(
            "UPDATE wf_rounds SET project_id = ? WHERE id = ?", (other, env.round_id)
        ),
    )

    absent = await env.invoke("planner", TOOL, deps, round_id="round-nowhere")
    assert outcome.is_error
    assert outcome.content == absent.content.replace("round-nowhere", env.round_id)


async def test_a_task_closed_during_the_read_gets_what_a_later_call_gets(env, hold_read):
    """The tool writes nothing and has never asked whether its task is still open."""
    _eventful_round(env, running=False)
    deps, task = env.make_deps(memory=memory(env)), env.task("planner")

    outcome = await hold_read().during(
        env.invoke_as(task.id, "planner", TOOL, deps, round_id=env.round_id),
        lambda: env.tasks.transition(task.id, TaskState.NEEDS_ATTENTION, "late", "deadline"),
    )

    later = await env.invoke_as(task.id, "planner", TOOL, deps, round_id=env.round_id)
    assert not outcome.is_error and outcome == later


async def test_a_cancelled_call_stops_its_read(env, hold_read):
    _eventful_round(env, running=False)
    held = hold_read()
    deps = env.make_deps(memory=memory(env))
    running = asyncio.ensure_future(env.invoke("planner", TOOL, deps, round_id=env.round_id))
    await asyncio.wait_for(held.reached(), TEST_SECONDS)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, TEST_SECONDS)

    assert held.stop is not None and held.stop.is_set()
    held.release.set()
    assert await asyncio.to_thread(held.finished.wait, STUCK_SECONDS)
    assert held.released_in_time and isinstance(held.failure, Stopped)


async def test_samples_that_cannot_be_read_make_the_call_an_error(env, monkeypatch):
    """Episodes without the data gaps would look complete, so nothing is answered."""
    _eventful_round(env, running=False)

    def fails(*_args):
        raise RuntimeError("disk")

    monkeypatch.setattr(episodes, "gaps_in", fails)
    deps = env.make_deps(memory=memory(env))

    outcome = await env.invoke("planner", TOOL, deps, round_id=env.round_id)

    assert outcome.is_error and outcome.content == f"Error: {TOOL} failed (RuntimeError)"


async def test_a_recorded_call_replays_the_same(env, tmp_path):
    _eventful_round(env, running=False)
    env.task("planner")
    deps = env.make_deps(memory=memory(env))
    client = ScriptedClient([tool_reply(call(TOOL, round_id=env.round_id)), text_reply("read")])
    trace = await record(env, client, tmp_path, deps=deps)
    clock = ReplayClock(trace.run["at"], trace.run["clock_synced"])

    report = await replay_trace(trace, make_for(env, deps), clock)

    (step,) = report.steps
    assert step.name == TOOL and step.same and not step.external
    assert step.replayed == trace.tools[0]["content"] and '"data_gap"' in step.replayed
