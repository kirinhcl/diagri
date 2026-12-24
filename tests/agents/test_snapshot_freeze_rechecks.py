"""Freezing a stage and reading a report's samples run in a thread. Whatever other coroutines
change meanwhile is checked again right before the snapshot is registered or the report is
written, and the samples read line by line lead to the same findings as before."""

import asyncio
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from dispatch_env import Env
from photoperiod_support import HEL, light_points, photoperiod_catalog, timed
from vocab_support import TEST_CATALOG

from growbridge.agents import handlers_report
from growbridge.archive import snapshot as snapshots
from growbridge.archive.db import Database
from growbridge.archive.ids import json_lines
from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    ManualMeasurement,
    SampleRecord,
    Treatment,
)
from growbridge.archive.store import Archive
from growbridge.control.action_archive import CHECK_ROWS, ActionArchive
from growbridge.control.ledger import Ledger
from growbridge.ports import StageEvent, StageEventKind
from growbridge.research.holdout import HoldoutRegistry
from growbridge.sim.clock import START, FakeClock
from growbridge.sim.control import FakeControl
from growbridge.vocab import load_catalog, packaged_text
from growbridge.workflow.states import RoundState, TaskState

STUCK_SECONDS = 5.0  # a step that blocks the loop gives up then, so no test can hang
TEST_SECONDS = 20.0
EXPERIMENT = "experiment-stage-1"
REPORT = {"treatment_id": "high", "limitations": ["one cultivar"], "next_round": "repeat"}


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "rechecks.db")
    yield Env(db, clock, FakeControl(clock), tmp_path / "work", tmp_path / "archive")
    db.close()


class Held:
    """A function that waits, on whatever thread calls it, until the loop releases it."""

    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = True

    def __call__(self, *args, **kwargs):
        self.entered.set()
        self.released_in_time &= self.release.wait(STUCK_SECONDS)
        return self.real(*args, **kwargs)

    async def reached(self) -> None:
        while not self.entered.is_set():
            await asyncio.sleep(0.001)

    async def during(self, operation, change=lambda: None):
        """Run ``operation``; the loop makes ``change`` while the thread waits."""
        running = asyncio.ensure_future(operation)
        try:
            await asyncio.wait_for(self.reached(), TEST_SECONDS)
            change()
            self.release.set()
            result = await asyncio.wait_for(running, TEST_SECONDS)
        finally:
            self.release.set()
        assert self.released_in_time, "the event loop was blocked"
        return result


@pytest.fixture
def freezing(monkeypatch):
    held = Held(snapshots.coverage_of)
    monkeypatch.setattr(snapshots, "coverage_of", held)
    yield held
    held.release.set()


@pytest.fixture
def parsing(monkeypatch):
    held = Held(handlers_report._samples)
    monkeypatch.setattr(handlers_report, "_samples", held)
    yield held
    held.release.set()


def _sample(env, experiment_id: str, second: int, light: int = 70) -> None:
    env.archive.append_sample(
        SampleRecord(
            id=f"s-{experiment_id}-{second}",
            experiment_id=experiment_id,
            stage_id="stage-1",
            device_id="SIMULATED",
            captured_at=START + second,
            received_at=START + second,
            clock_synced=True,
            data={"sensor": {"temp": 21.0 + second}, "light": {"level": light, "on": 1}},
        )
    )


def _measure(env, experiment_id: str, ident: str, batch="batch-1", **fields) -> None:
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
        "value": 4.0,
        "unit": "cm2",
        "operator": "op-1",
        **fields,
    }
    env.archive.add_measurement(ManualMeasurement(**values))


def _holdout(env) -> HoldoutRegistry:
    registry = HoldoutRegistry(env.db, env.clock, catalog=TEST_CATALOG)
    registry.register(env.project_id, "hold-1", ["batch-h"], ["canopy_area_growth"], ["d-1", "d-2"])
    registry.register_model("hold-1", "model-sha", "features-sha", "prep-sha")
    return registry


class LateHoldout:
    """A holdout registry whose one holdout is registered when the test says so."""

    def __init__(self, env):
        self.env, self.registry = env, None

    def register(self) -> None:
        self.registry = _holdout(self.env)

    def development_filter(self, project_id):
        if self.registry is None:
            return lambda measurement: True
        return self.registry.development_filter(project_id)


# --- freeze_dataset -----------------------------------------------------------------------------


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


async def _stage_to_freeze(env, batch="batch-1") -> dict:
    """An ended stage with data, its round in data verification: the freeze input."""
    env.workflow.submit_run_sheet(env.round_id, env.sheet(duration_seconds=10), env.operator)
    env.workflow.approve("stage-1", env.operator)
    await env.workflow.start_stage("stage-1", env.operator)
    for second in range(11):
        _sample(env, EXPERIMENT, second)
    _measure(env, EXPERIMENT, "m-stage", batch)
    await _end_stage(env)
    task_id = env.task("researcher").id
    return {"task_id": task_id, "stage_id": "stage-1", "round_id": env.round_id}


def _nothing_frozen(env) -> bool:
    left = list((env.archive.root / "snapshots").glob("*"))
    return env.archive.snapshots(EXPERIMENT) == () and left == []


async def test_a_round_aborted_during_the_freeze_gets_no_snapshot(env, freezing):
    fields = await _stage_to_freeze(env)
    store = env.workflow.store

    refused = await freezing.during(
        env.refusal("researcher", "freeze_dataset", **fields),
        lambda: store.update_round(env.round_id, state=RoundState.ABORTED),
    )

    assert refused.reason == "round_wrong_phase"
    assert _nothing_frozen(env)


async def test_a_holdout_registered_during_the_freeze_keeps_its_outcomes_out(env, freezing):
    fields = await _stage_to_freeze(env, batch="batch-h")
    holdout = LateHoldout(env)
    deps = env.make_deps(holdout=holdout)

    refused = await freezing.during(
        env.refusal("researcher", "freeze_dataset", deps, **fields), holdout.register
    )

    assert refused.reason == "holdout_rows"
    assert _nothing_frozen(env)
    again = await env.invoke("researcher", "freeze_dataset", deps, **fields)  # leaves them out
    assert not again.is_error, again.content


async def test_a_correction_during_the_freeze_keeps_the_round_in_verification(env, freezing):
    fields = await _stage_to_freeze(env)

    refused = await freezing.during(
        env.refusal("researcher", "freeze_dataset", **fields),
        lambda: _measure(env, EXPERIMENT, "m-2", corrects="m-stage", value=9.0),
    )

    assert refused.reason == "snapshot_invalidated"
    assert env.workflow.round_state(env.round_id) is RoundState.DATA_VERIFICATION


# --- action records the archive lacks at a freeze ------------------------------------------------


class ArchivingControl(FakeControl):
    """A fake control with a real ledger, whose copies go through a real ``ActionArchive``."""

    def __init__(self, env):
        super().__init__(env.clock)
        self.ledger = Ledger(env.db)
        self.action_archive = ActionArchive(self.ledger, env.archive, env.clock)

    async def catch_up_archive(self) -> None:
        await self.action_archive.catch_up()

    def unarchived_actions(self, experiment_id):
        return self.action_archive.unarchived(experiment_id)

    def actions_compared(self) -> bool:
        return self.action_archive.checked


def _act(env, control, request_id: str, experiment_id=EXPERIMENT) -> None:
    """An action of the stage that is in the ledger and not in the archive."""
    done = ActionRecord(
        request_id=request_id,
        state=ActionState.CONFIRMED,
        channel=Channel.LIGHT,
        planned_level=70,
        right_number=1,
        right_kind="stage",
        trigger="timed",
        created_at=START + 1,
        experiment_id=experiment_id,
    )
    control.ledger.insert_action(done, "print")


def _refusing(monkeypatch, *request_ids: str) -> None:
    real = Archive.append_action

    def append(self, record):
        if record.request_id in request_ids:
            raise sqlite3.IntegrityError("constraint failed")
        real(self, record)

    monkeypatch.setattr(Archive, "append_action", append)


async def _freeze(env, control, fields) -> tuple[dict, dict, list[str]]:
    """What the tool answers, the manifest and the request ids of the frozen actions."""
    deps = env.make_deps(control=control)
    outcome = await env.invoke("researcher", "freeze_dataset", deps, **fields)
    assert not outcome.is_error, outcome.content
    body = json.loads(outcome.content)
    folder = env.archive.root / "snapshots" / body["snapshot_id"]
    rows = json_lines((folder / "actions.jsonl").read_text(encoding="utf-8"))
    frozen = [json.loads(row)["request_id"] for row in rows if row]
    return body, json.loads((folder / "manifest.json").read_text(encoding="utf-8")), frozen


async def test_a_freeze_first_writes_the_action_records_that_wait(env):
    fields, control = await _stage_to_freeze(env), ArchivingControl(env)
    _act(env, control, "a-1")

    body, manifest, frozen = await _freeze(env, control, fields)

    assert frozen == ["a-1"]
    assert "actions_not_archived" not in body and "actions_not_archived" not in manifest


async def test_a_freeze_names_the_records_the_archive_refuses(env, monkeypatch):
    fields, control = await _stage_to_freeze(env), ArchivingControl(env)
    for request_id, owner in (("b", EXPERIMENT), ("a", EXPERIMENT), ("x", "another")):
        _act(env, control, request_id, owner)
    _act(env, control, "good")
    _refusing(monkeypatch, "a", "b", "x")

    body, manifest, frozen = await _freeze(env, control, fields)

    assert frozen == ["good"]
    assert manifest["actions_not_archived"] == ["a", "b"]
    assert manifest["actions_not_archived_keys"] == [
        {"request_id": "a", "created_at": START + 1},
        {"request_id": "b", "created_at": START + 1},
    ]
    assert body["actions_not_archived"] == 2
    assert await snapshots.verify_in_thread(env.archive, body["snapshot_id"])


async def test_a_freeze_names_every_missing_record_when_a_lock_goes_away_meanwhile(
    env, monkeypatch
):
    fields, control = await _stage_to_freeze(env), ArchivingControl(env)
    names = [f"a-{index:05}" for index in range(2 * CHECK_ROWS + 500)]
    with env.db.transaction():
        for name in names:
            _act(env, control, name)
    real, locked = Archive.append_action, [True]

    def append(self, record):
        if locked[0]:
            raise sqlite3.OperationalError("database is locked")
        real(self, record)

    monkeypatch.setattr(Archive, "append_action", append)
    held = Held(snapshots._prepare)
    monkeypatch.setattr(snapshots, "_prepare", held)

    def free():  # and the tick begins to write them, before the files are read
        locked[0] = False
        control.action_archive.step()
        assert len(control.action_archive.waiting) < len(names)

    body, manifest, _ = await held.during(_freeze(env, control, fields), free)

    assert manifest["actions_not_archived"] == names
    assert body["actions_not_archived"] == len(names)
    assert "actions_not_fully_compared" not in manifest and "actions_not_fully_compared" not in body


async def test_a_freeze_says_when_the_records_could_not_all_be_compared(env, monkeypatch):
    fields, control = await _stage_to_freeze(env), ArchivingControl(env)
    _act(env, control, "a-1")

    def unreadable(self, request_id, created_at):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Archive, "last_action", unreadable)

    body, manifest, _ = await _freeze(env, control, fields)

    assert manifest["actions_not_fully_compared"] is True
    assert body["actions_not_fully_compared"] is True
    assert "actions_not_archived" not in manifest and "actions_not_archived" not in body


async def test_a_round_aborted_while_the_records_are_written_is_refused(env, monkeypatch):
    fields, control = await _stage_to_freeze(env), ArchivingControl(env)

    async def catch_up():
        env.workflow.store.update_round(env.round_id, state=RoundState.ABORTED)

    monkeypatch.setattr(control, "catch_up_archive", catch_up)
    deps = env.make_deps(control=control)

    refused = await env.refusal("researcher", "freeze_dataset", deps, **fields)

    assert refused.reason == "round_wrong_phase"
    assert _nothing_frozen(env)


# --- publish_research_report --------------------------------------------------------------------


def _frozen(env, name: str) -> str:
    return snapshots.freeze(env.archive, name, env.clock, START, START + 10, 1, 2).id


def _rounds(env, first_batch="batch-1") -> list[dict]:
    """Four frozen rounds; e1 and e4 ran light 70, e2 and e3 light 40, as allocated."""
    rounds = []
    for number, light in enumerate((70, 40, 40, 70), 1):
        name = f"e{number}"
        env.stage_for(name, number)
        for second in range(11):
            _sample(env, name, second, light)
        batch = first_batch if number == 1 else "batch-1"
        _measure(env, name, f"m{number}", batch, value=float(light))
        rounds.append({"snapshot_id": _frozen(env, name), "round": number})
    return rounds


def _report(env, rounds, **extra) -> dict:
    fields = {"task_id": env.task("researcher").id, "protocol_id": env.protocol.id}
    return {**fields, **REPORT, "snapshots": rounds, **extra}


def _correct_first(env) -> None:
    _measure(env, "e1", "m1-again", corrects="m1", value=9.0)


def _end_task(env) -> None:
    task_id = env.task("researcher").id
    env.tasks.transition(task_id, TaskState.NEEDS_ATTENTION, "late", "deadline")


def _abort_round(env) -> None:
    env.workflow.store.update_round(env.round_id, state=RoundState.ABORTED)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_correct_first, "snapshot_invalidated"),
        (_end_task, "task_not_in_progress"),
        (_abort_round, "round_wrong_phase"),
    ],
)
async def test_a_change_while_the_samples_are_read_refuses_the_report(env, parsing, change, reason):
    rounds, registry = _rounds(env), _holdout(env)
    env.workflow.store.update_round(env.round_id, state=RoundState.ANALYSIS)
    deps = env.make_deps(holdout=registry)
    fields = _report(env, rounds, round_id=env.round_id, holdout_id="hold-1", model_sha="model-sha")

    refused = await parsing.during(
        env.refusal("researcher", "publish_research_report", deps, **fields), lambda: change(env)
    )

    assert refused.reason == reason
    assert env.archive.artifacts(fields["task_id"]) == ()
    assert registry.reads("hold-1") == []  # the one confirmatory read is not spent


async def test_a_holdout_registered_while_the_samples_are_read_refuses_the_report(env, parsing):
    fields, holdout = _report(env, _rounds(env, first_batch="batch-h")), LateHoldout(env)
    deps = env.make_deps(holdout=holdout)

    refused = await parsing.during(
        env.refusal("researcher", "publish_research_report", deps, **fields), holdout.register
    )

    assert refused.reason == "holdout_rows"
    assert env.archive.artifacts(fields["task_id"]) == ()


async def test_two_reports_of_one_round_read_at_once_write_one(env, parsing):
    fields = _report(env, _rounds(env), round_id=env.round_id)
    env.workflow.store.update_round(env.round_id, state=RoundState.ANALYSIS)

    outcomes = await parsing.during(
        asyncio.gather(
            env.invoke("researcher", "publish_research_report", **fields),
            env.invoke("researcher", "publish_research_report", **fields),
        )
    )

    assert sorted(o.is_error for o in outcomes) == [False, True]
    assert len(env.archive.artifacts(fields["task_id"])) == 1


async def test_a_cancelled_report_stops_reading_and_writes_nothing(env, parsing):
    fields = _report(env, _rounds(env))
    read, real = [], parsing.real
    parsing.real = lambda *args: read.append(args) or real(*args)
    running = asyncio.create_task(env.invoke("researcher", "publish_research_report", **fields))
    await asyncio.wait_for(parsing.reached(), TEST_SECONDS)

    running.cancel()
    await asyncio.wait([running], timeout=TEST_SECONDS)
    assert running.cancelled() and not parsing.release.is_set()
    parsing.release.set()
    await asyncio.get_running_loop().shutdown_default_executor()  # the thread has finished

    assert len(read) == 1  # the other three snapshots were never opened
    assert env.archive.artifacts(fields["task_id"]) == ()


# --- the samples read line by line --------------------------------------------------------------


def _read_whole(path) -> list:
    """The reader this one replaces: every row of the file at once, with every block."""
    found = []
    for line in json_lines(path.read_text(encoding="utf-8")):
        if line:
            row = json.loads(line)
            at = row.get("captured_at")
            found.append((row["received_at"] if at is None else at, row.get("data", {})))
    return found


POWERED = {"light": {"level": 70, "on": 1}, "outlet": {"O1": {"on": 1}}}
UNPOWERED = {"light": {"level": 70, "on": 1}, "outlet": {"O1": {"on": 0}}}
HIGH = Treatment(id="high", name="high", factors={"light": 70})
NINE_HOURS = Treatment(id="s", name="9 h", factors={"light": 80, "photoperiod": 9})
PACKAGED = load_catalog(packaged_text())
CASES = {
    "powered": ([(float(i), POWERED) for i in range(20)], HIGH, 1, PACKAGED),
    "unpowered": ([(float(i), UNPOWERED) for i in range(20)], HIGH, 1, PACKAGED),
    "no device block": ([(float(i), {}) for i in range(20)], HIGH, None, PACKAGED),
    "mixed": ([(float(i), POWERED if i % 3 else UNPOWERED) for i in range(20)], HIGH, 1, PACKAGED),
    "hours a day": (
        timed(light_points("2026-05-01T00:00", "2026-05-04T00:00", on=("06:00", "18:00"))),
        NINE_HOURS,
        None,
        photoperiod_catalog(),
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_reading_line_by_line_leads_to_the_same_findings(tmp_path, monkeypatch, case):
    samples, treatment, outlet, catalog = CASES[case]
    rows = [
        {
            "captured_at": None if index % 2 else at,
            "received_at": at,
            "data": {**data, "sensor": {"temp": 20.0 + index}},
        }
        for index, (at, data) in enumerate(samples)
    ]
    path = tmp_path / "s1" / "samples.jsonl"
    path.parent.mkdir()
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setattr(handlers_report, "allocated", lambda protocol, number: treatment)
    snap, stop = SimpleNamespace(id="s1", experiment_id="e1"), threading.Event()
    frozen = SimpleNamespace(snaps=[snap], round_of={"e1": 1})
    context = handlers_report.CheckContext(tmp_path, catalog, outlet, {"e1": HEL})

    check = handlers_report._treatment_check(context, None, frozen, stop)
    streamed = handlers_report._samples(context, snap, stop)
    whole = _read_whole(path)
    monkeypatch.setattr(handlers_report, "_samples", lambda *args: whole)

    assert handlers_report._treatment_check(context, None, frozen, stop) == check
    assert [at for at, _ in streamed] == [at for at, _ in whole]
    assert all("sensor" not in data for _, data in streamed)
    # equal device states are one object, so a long stage does not fill the memory
    assert len({id(data) for _, data in streamed}) == len({json.dumps(d) for _, d in streamed})
