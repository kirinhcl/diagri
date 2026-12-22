"""Verifying a snapshot runs in a thread: the event loop, and the executor tick that shares it,
keeps going. Whatever other coroutines change meanwhile is checked again before anything is
written, and a cancelled call writes nothing."""

import asyncio
import json
import threading

import pytest
from test_dispatch_researcher import (
    PUBLISH_FIELDS,
    RecordingSandbox,
    _measurement,
    _publish,
    _registry,
    _rounds,
    _running_stage,
)

from growbridge.archive import snapshot as snapshots
from growbridge.workflow.states import RoundState, TaskState

STUCK_SECONDS = 5.0  # a verification that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0


class HeldVerify:
    """``snapshots.verify`` that waits, on whatever thread calls it, until the loop releases it."""

    def __init__(self, real):
        self.real = real
        self.only: str | None = None  # hold just this snapshot (default: every one)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = True

    def __call__(self, archive, snapshot_id):
        if self.only in (None, snapshot_id):
            self.entered.set()
            self.released_in_time &= self.release.wait(STUCK_SECONDS)
        return self.real(archive, snapshot_id)

    async def reached(self) -> None:
        while not self.entered.is_set():
            await asyncio.sleep(0.001)

    async def during(self, operation, change=lambda: None):
        """Run ``operation``; the loop makes ``change`` while the verification waits."""
        running = asyncio.ensure_future(operation)
        try:
            await asyncio.wait_for(self.reached(), TEST_SECONDS)
            change()
            self.release.set()
            result = await asyncio.wait_for(running, TEST_SECONDS)
        finally:
            self.release.set()
        assert self.released_in_time, "the event loop was blocked by the verification"
        return result


@pytest.fixture
def held(monkeypatch):
    verify = HeldVerify(snapshots.verify)
    monkeypatch.setattr(snapshots, "verify", verify)
    yield verify
    verify.release.set()


def _correct(env, ident: str, experiment_id: str) -> None:
    env.archive.add_measurement(
        _measurement(experiment_id, 9.0, f"{ident}-corrected", corrects=ident)
    )


def _report_refusal(env, task_id: str, rounds: list[dict], **extra):
    fields = {"task_id": task_id, "protocol_id": env.protocol.id, **PUBLISH_FIELDS, **extra}
    return env.refusal("researcher", "publish_research_report", snapshots=rounds, **fields)


async def _stage_to_verify(env) -> dict:
    """A started stage with one measurement, its round in data verification: the freeze input."""
    await _running_stage(env)
    env.archive.add_measurement(_measurement("experiment-stage-1", 3.0, "m-stage"))
    env.workflow.store.update_round(env.round_id, state=RoundState.DATA_VERIFICATION)
    task_id = env.task("researcher").id
    return {"task_id": task_id, "stage_id": "stage-1", "round_id": env.round_id}


def _analysis_fields(env, snapshot_id: str) -> dict:
    task_id = env.task("researcher").id
    return {"task_id": task_id, "snapshot_id": snapshot_id, "script": "print(1)"}


# --- the loop keeps running ------------------------------------------------------------------


async def test_publishing_verifies_off_the_loop(env, held):
    rounds = _rounds(env)

    outcome = await held.during(_publish(env, env.task("researcher").id, rounds))

    assert not outcome.is_error, outcome.content


async def test_freezing_verifies_off_the_loop(env, held):
    fields = await _stage_to_verify(env)

    outcome = await held.during(env.invoke("researcher", "freeze_dataset", **fields))

    body = json.loads(outcome.content)
    assert body["verified"] is True and body["round_state"] == "analysis"


async def test_a_local_analysis_verifies_off_the_loop(env, held):
    fields = _analysis_fields(env, _rounds(env)[0]["snapshot_id"])
    sandbox = RecordingSandbox()

    outcome = await held.during(
        env.invoke("researcher", "run_local_analysis", env.make_deps(sandbox=sandbox), **fields)
    )

    assert not outcome.is_error and len(sandbox.calls) == 1


# --- what changes meanwhile is checked again ---------------------------------------------------


async def test_a_correction_during_the_verification_refuses_the_report(env, held):
    rounds, task = _rounds(env), env.task("researcher")

    refused = await held.during(
        _report_refusal(env, task.id, rounds), lambda: _correct(env, "m1", "e1")
    )

    assert refused.reason == "snapshot_invalidated"
    assert refused.params == {"snapshot_id": rounds[0]["snapshot_id"]}
    assert env.archive.artifacts(task.id) == ()


async def test_an_already_verified_snapshot_is_checked_again_after_the_last_one(env, held):
    rounds, task = _rounds(env), env.task("researcher")
    held.only = rounds[-1]["snapshot_id"]

    refused = await held.during(
        _report_refusal(env, task.id, rounds), lambda: _correct(env, "m1", "e1")
    )

    assert refused.params == {"snapshot_id": rounds[0]["snapshot_id"]}
    assert env.archive.artifacts(task.id) == ()


async def test_a_task_that_ends_during_the_verification_publishes_nothing(env, held):
    rounds, task = _rounds(env), env.task("researcher")

    refused = await held.during(
        _report_refusal(env, task.id, rounds),
        lambda: env.tasks.transition(task.id, TaskState.NEEDS_ATTENTION, "late", "deadline"),
    )

    assert refused.reason == "task_not_in_progress"
    assert env.archive.artifacts(task.id) == ()


async def test_a_round_aborted_during_the_verification_gets_no_report(env, held):
    rounds, task = _rounds(env), env.task("researcher")
    store = env.workflow.store
    store.update_round(env.round_id, state=RoundState.ANALYSIS)

    refused = await held.during(
        _report_refusal(env, task.id, rounds, round_id=env.round_id),
        lambda: store.update_round(env.round_id, state=RoundState.ABORTED),
    )

    assert refused.reason == "round_wrong_phase"
    assert env.archive.artifacts(task.id) == ()


async def test_two_reports_of_one_round_at_once_write_one(env, held):
    rounds, task = _rounds(env), env.task("researcher")
    env.workflow.store.update_round(env.round_id, state=RoundState.ANALYSIS)

    outcomes = await held.during(
        asyncio.gather(
            _publish(env, task.id, rounds, round_id=env.round_id),
            _publish(env, task.id, rounds, round_id=env.round_id),
        )
    )

    assert sorted(o.is_error for o in outcomes) == [False, True]
    assert len(env.archive.artifacts(task.id)) == 1


async def test_a_correction_during_the_verification_keeps_the_round_in_verification(env, held):
    fields = await _stage_to_verify(env)

    refused = await held.during(
        env.refusal("researcher", "freeze_dataset", **fields),
        lambda: _correct(env, "m-stage", "experiment-stage-1"),
    )

    assert refused.reason == "snapshot_invalidated"
    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION
    again = await env.invoke("researcher", "freeze_dataset", **fields)  # holds the correction
    assert json.loads(again.content)["round_state"] == "analysis"


async def test_a_round_aborted_during_the_verification_is_not_advanced(env, held):
    fields = await _stage_to_verify(env)
    store = env.workflow.store

    refused = await held.during(
        env.refusal("researcher", "freeze_dataset", **fields),
        lambda: store.update_round(env.round_id, state=RoundState.ABORTED),
    )

    assert refused.reason == "round_wrong_phase"
    assert env.workflow.round_state(env.round_id) is RoundState.ABORTED
    assert store.round(env.round_id).snapshot_id is None


class LateHoldout:
    """A holdout registry whose one holdout is registered when the test says so."""

    def __init__(self, env):
        self.env, self.registry = env, None

    def register(self) -> None:
        self.registry = _registry(self.env)

    def development_filter(self, project_id):
        if self.registry is None:
            return lambda measurement: True
        return self.registry.development_filter(project_id)


async def test_a_holdout_registered_during_the_verification_stops_the_analysis(env, held):
    shot = _rounds(env, values=(5.0,), batch="batch-h")[0]["snapshot_id"]
    sandbox, holdout = RecordingSandbox(), LateHoldout(env)
    deps = env.make_deps(sandbox=sandbox, holdout=holdout)

    refused = await held.during(
        env.refusal("researcher", "run_local_analysis", deps, **_analysis_fields(env, shot)),
        holdout.register,
    )

    assert refused.reason == "holdout_rows" and sandbox.calls == []


# --- refusals and cancellation -----------------------------------------------------------------


async def test_a_damaged_snapshot_is_refused_in_the_same_words(env):
    rounds, task = _rounds(env), env.task("researcher")
    ident = rounds[0]["snapshot_id"]
    (env.archive.root / "snapshots" / ident / "samples.jsonl").write_text("{}\n")
    expected = f"denied (snapshot_incomplete): snapshot {ident} fails verification"
    deps = env.make_deps(sandbox=RecordingSandbox())

    published = await _publish(env, task.id, rounds)
    analysed = await env.invoke(
        "researcher", "run_local_analysis", deps, **_analysis_fields(env, ident)
    )

    assert expected in published.content and expected in analysed.content


async def _cancelled_while_held(held, operation) -> None:
    """Cancel ``operation`` during the verification: it ends at once, before the thread does."""
    running = asyncio.create_task(operation)
    await asyncio.wait_for(held.reached(), TEST_SECONDS)
    running.cancel()
    await asyncio.wait([running], timeout=TEST_SECONDS)
    assert running.cancelled() and not held.release.is_set()
    held.release.set()
    await asyncio.get_running_loop().shutdown_default_executor()  # the thread has finished
    assert held.released_in_time


async def test_a_report_cancelled_during_the_verification_writes_nothing(env, held):
    rounds, task = _rounds(env), env.task("researcher")

    await _cancelled_while_held(held, _publish(env, task.id, rounds))

    assert env.archive.artifacts(task.id) == ()


async def test_a_freeze_cancelled_during_the_verification_leaves_the_round_alone(env, held):
    fields = await _stage_to_verify(env)

    await _cancelled_while_held(held, env.invoke("researcher", "freeze_dataset", **fields))

    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION
