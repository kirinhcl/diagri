"""The workflow service while another program holds the workflow database's write lock: a refused
operation hands back and grants nothing, and what the system has to tell is kept until the lock is
over. The real runtime is in ``tests/test_runtime_locked_workflow.py``."""

import json
import logging
import sqlite3

import pytest

from growbridge.archive.db import is_busy
from growbridge.archive.models import RightKind
from growbridge.ports import StageEventKind as Kind

ALERT = {"rule": "too hot", "alert": "alert-1"}  # as the observer reports a threshold rule
STUCK = {"channel": "light", "level": 0, "failed": 3}  # as the executor reports a stuck channel


@pytest.fixture
def lock(db):
    """``lock()`` takes the write lock as another program would; returns the release."""
    db.never_wait()
    held = []

    def take():
        held.append(sqlite3.connect(db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


async def locked_out(call) -> None:
    with pytest.raises(sqlite3.OperationalError) as caught:
        await call
    assert is_busy(caught.value)


def history(world, stage_id="stage-1") -> list[str]:
    return [row["event"] for row in world.svc.history(stage_id)]


def told(world) -> list[tuple]:
    """What the control service was told to do; settling old actions changes no right."""
    return [entry for entry in world.control.log if entry[0] != "reconcile"]


def kinds(world) -> list[tuple]:
    rows = world.svc.interventions("experiment-stage-1")
    return [(row["kind"], row["at"], row.get("n")) for row in rows]


# --- a person's operation ------------------------------------------------------------------------


async def _running(world):
    await world.running()


async def _approved(world):
    await world.approved()


async def _manual(world):
    await world.running()
    await world.svc.takeover("stage-1", world.op)


async def _paused(world):
    await world.running()
    await world.svc.pause_stage("stage-1", world.op, "look")


async def _recovering(world):
    await world.running()
    world.control.stopped = False
    await world.svc.on_restart()


REQUESTS = {
    "start": (_approved, lambda w: w.svc.start_stage("stage-1", w.op)),
    "pause": (_running, lambda w: w.svc.pause_stage("stage-1", w.op, "look")),
    "stop": (_running, lambda w: w.svc.stop_stage("stage-1", w.op)),
    "takeover": (_running, lambda w: w.svc.takeover("stage-1", w.op)),
    "switch": (
        _running,
        lambda w: w.svc.switch_run_sheet("stage-1", w.sheet(version=2), w.op),
    ),
    "abort": (_running, lambda w: w.svc.abort_round(w.round_id, w.op)),
    "resume": (_paused, lambda w: w.svc.resume_stage("stage-1", w.op)),
    "handback": (_manual, lambda w: w.svc.handback("stage-1", w.op, True)),
    "onsite check": (_recovering, lambda w: w.svc.record_onsite_check("stage-1", w.op, "seen")),
}


@pytest.mark.parametrize("name", REQUESTS)
async def test_a_refused_operation_changes_nothing_and_works_afterwards(world, lock, name):
    prepare, request = REQUESTS[name]
    await prepare(world)
    row = world.svc.store.stage("stage-1")
    before = (told(world), history(world))
    release = lock()

    await locked_out(request(world))

    assert world.svc.store.stage("stage-1") == row
    assert (told(world), history(world)) == before
    release()
    await request(world)
    assert world.svc.store.stage("stage-1") != row


async def test_a_lock_that_comes_during_a_hand_over_grants_nothing(world, lock, monkeypatch):
    await world.running()
    handover = world.control.handover
    release = []

    async def then_locked(number, reason):
        await handover(number, reason)
        if not release:
            release.append(lock())

    monkeypatch.setattr(world.control, "handover", then_locked)
    grants = len(world.control.grants)

    await locked_out(world.svc.takeover("stage-1", world.op))

    assert len(world.control.grants) == grants
    assert len(world.control.handovers) == 1  # the care right was not handed back any more


async def test_missing_care_is_not_granted_during_a_lock(world, lock):
    await world.running()
    store = world.svc.store
    care = store.stage("stage-1").care_right
    await world.control.handover(care, "test")
    store.drop_care("stage-1", care)
    grants = len(world.control.grants)
    release = lock()

    await locked_out(world.svc.restore_care())

    assert len(world.control.grants) == grants
    release()
    await world.svc.restore_care()
    assert world.control.live(RightKind.CARE) == [store.stage("stage-1").care_right]


# --- system interventions ------------------------------------------------------------------------


async def test_interventions_wait_with_their_time_and_are_stored_once_in_order(world, lock, clock):
    await world.running()
    handed = []
    world.svc.on_intervention = handed.append
    release, times = lock(), []
    for n in (1, 2):
        clock.advance(10)
        times.append(clock.now())
        world.svc.record_intervention("stage-1", "unexpected_watering", {"n": n})
        await world.svc.catch_up()
    assert kinds(world) == [] and handed == []
    release()
    clock.advance(10)
    world.svc.record_intervention("stage-1", "edge_pump_off", {"n": 3})

    await world.svc.catch_up()
    await world.svc.catch_up()

    late = [("unexpected_watering", at, n) for n, at in enumerate(times, 1)]
    assert kinds(world) == [*late, ("edge_pump_off", clock.now(), 3)]
    assert [(item["at"], item["detail"]) for item in handed] == [
        (times[0], {"n": 1}),
        (times[1], {"n": 2}),
        (clock.now(), {"n": 3}),
    ]


async def test_an_intervention_that_can_never_be_stored_is_refused_at_once(world, lock):
    await world.running()
    lock()

    with pytest.raises(TypeError):
        world.svc.record_intervention("stage-1", "unexpected_watering", {"n": object()})

    assert not world.svc.late.interventions


async def test_only_a_lock_keeps_an_intervention_in_memory(world, monkeypatch):
    await world.running()

    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(world.svc.store, "add_intervention", full)

    with pytest.raises(sqlite3.OperationalError, match="full"):
        world.svc.record_intervention("stage-1", "unexpected_watering", {"n": 1})

    assert not world.svc.late.interventions


async def test_the_last_try_names_what_is_lost(world, lock, caplog):
    await world.running()
    lock()
    world.svc.record_intervention("stage-1", "unexpected_watering", {"n": 1})
    await world.report(Kind.ALERT_PAUSE, detail=ALERT)

    with caplog.at_level(logging.ERROR):
        world.svc.close_late()

    assert "unexpected_watering" in caplog.text and "alert_pause" in caplog.text


# --- events ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", [Kind.PUMP_OFF_UNCONFIRMED, Kind.READINGS_STALE, Kind.ALERT_PAUSE])
async def test_an_event_that_is_reported_again_fails_and_hands_nothing_back(world, lock, kind):
    await world.running()
    detail = {"rule": "frozen:temp", "period": "p-1"} if kind is Kind.ALERT_PAUSE else {}
    event = world.event(kind, detail=detail)
    release = lock()

    await locked_out(world.svc.report(event))

    assert world.control.handovers == []
    release()
    await world.svc.catch_up()
    assert world.state() == "running"  # its reporter says it again while it still holds
    await world.svc.report(event)
    await world.svc.report(event)
    assert history(world).count(kind.value) == 1 and world.state() != "running"


@pytest.mark.parametrize(
    ("kind", "detail"), [(Kind.ALERT_PAUSE, ALERT), (Kind.EXTERNAL_CHANGE, STUCK)]
)
async def test_an_event_said_only_once_pauses_the_stage_after_the_lock(world, lock, kind, detail):
    await world.running()
    event = world.event(kind, detail=detail)
    release = lock()

    await world.svc.report(event)
    await world.svc.catch_up()

    assert world.state() == "running" and world.control.handovers == []
    release()
    await world.svc.catch_up()
    await world.svc.catch_up()
    assert world.state() == "paused" and history(world).count(kind.value) == 1
    row = world.db.one("SELECT at, outcome FROM wf_events WHERE event_id = ?", (event.event_id,))
    assert tuple(row) == (event.at, "applied")
    stored = world.svc.history("stage-1")[-1]["detail"]
    assert detail.items() <= stored.items() and json.loads(json.dumps(stored)) == stored


async def test_a_kept_event_never_pauses_a_stage_a_person_has_resumed(world, lock):
    await world.running()
    release = lock()
    await world.report(Kind.ALERT_PAUSE, detail=ALERT)
    release()
    await world.svc.pause_stage("stage-1", world.op, "look")
    await world.svc.resume_stage("stage-1", world.op)

    await world.svc.catch_up()

    assert world.state() == "running"


async def test_a_kept_event_of_a_paused_stage_still_keeps_it_from_resuming_by_itself(world, lock):
    """As without a lock: an alert that came while the stage was paused is for a person."""
    await world.running()
    await world.report(Kind.READINGS_STALE)
    assert world.svc.auto_resume_reason_for("stage-1") is not None
    release = lock()
    await world.report(Kind.ALERT_PAUSE, detail=ALERT)
    release()

    await world.svc.catch_up()

    assert world.state() == "paused"
    assert world.svc.auto_resume_reason_for("stage-1") is None


async def test_the_kept_event_of_a_pause_a_person_has_ended_pauses_nothing(world, lock):
    await world.running()
    await world.svc.pause_stage("stage-1", world.op, "look")
    release = lock()
    await world.report(Kind.ALERT_PAUSE, detail=ALERT)
    release()
    await world.svc.resume_stage("stage-1", world.op)

    await world.svc.catch_up()

    assert world.state() == "running"
