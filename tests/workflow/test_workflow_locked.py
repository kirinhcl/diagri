"""The workflow service while another program holds the workflow database's write lock: a refused
operation hands back and grants nothing, and what the system has to tell is kept until the lock is
over. The real runtime is in ``tests/test_runtime_locked_workflow.py``."""

import json
import logging
import sqlite3

import pytest
from hand_support import make_hand_rig

from growbridge.archive.db import is_busy
from growbridge.archive.models import Channel, RightKind
from growbridge.ports import Denied, PumpOffClearance
from growbridge.ports import StageEventKind as Kind
from growbridge.sim.control import WritingFakeControl
from growbridge.sim.fixtures import DEVICE
from growbridge.workbench.api import resumes_by_itself

ALERT = {"rule": "too hot", "alert": "alert-1"}  # as the observer reports a threshold rule
STUCK = {"channel": "light", "level": 0, "failed": 3}  # as the executor reports a stuck channel


@pytest.fixture
def control(clock) -> WritingFakeControl:
    return WritingFakeControl(clock)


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


async def _outage(world):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)


REQUESTS = {
    "start": (_approved, lambda w: w.svc.start_stage("stage-1", w.op)),
    "pause": (_running, lambda w: w.svc.pause_stage("stage-1", w.op, "look")),
    "keep paused": (_outage, lambda w: w.svc.pause_stage("stage-1", w.op, "look")),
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


# --- greenhouses, hand sessions and device tests --------------------------------------------------


@pytest.fixture
def rig(world):
    made = make_hand_rig(world)
    world.svc.hand_control = made.people.locks.hand = made.tests.hand = made.hand
    return made


async def _cared(rig):
    """The stage is over; its care right still keeps the plants."""
    await rig.people.running()
    await rig.world.svc.stop_stage("stage-1", rig.people.alice)


async def _session(rig):
    rig.idle.restore()
    await rig.hand.take("gh-01", rig.people.alice)


async def _idle(rig):
    rig.idle.restore()


async def _unrestored(rig):
    rig.idle.restore()
    rig.control.fail_restore = True
    await rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice)
    rig.control.fail_restore = False
    rig.idle.restore()


def _release(rig):
    return rig.people.locks.release("gh-01", "alice", plants_removed=True)


def _forced(rig):
    return rig.people.locks.release("gh-01", "root", force=True, note="left")


HOUSE_REQUESTS = {
    "release": (_cared, _release),
    "forced release": (_cared, _forced),
    "release in a hand session": (_session, _release),
    "forced release in a hand session": (_session, _forced),
    "hand back": (_session, lambda r: r.hand.back("gh-01", r.people.alice)),
    "take": (_idle, lambda r: r.hand.take("gh-01", r.people.alice)),
    "device test": (_idle, lambda r: r.tests.run("gh-01", Channel.LIGHT, r.people.alice)),
    "retry": (
        _unrestored,
        lambda r: r.tests.retry("gh-01", r.tests.unsettled(DEVICE).test_id, r.people.alice),
    ),
}


def house_state(rig) -> tuple:
    """The valid rights, the open session, idle care and who holds the greenhouse."""
    rights, session = rig.control.rights_at_rest(), rig.hand.open_session(DEVICE)
    return rights, session, rig.idle.runtime(), rig.people.locks.held_by("alice")


@pytest.mark.parametrize("name", HOUSE_REQUESTS)
async def test_a_refused_greenhouse_request_takes_no_right_back(world, lock, rig, name):
    prepare, request = HOUSE_REQUESTS[name]
    await prepare(rig)
    before, sent = house_state(rig), told(world)
    assert before[0]
    release = lock()

    await locked_out(request(rig))

    assert house_state(rig) == before and told(world) == sent
    rig.idle.restore()  # as the next tick: a hand session goes on holding idle care back
    assert house_state(rig) == before
    release()
    await request(rig)
    assert house_state(rig) != before or told(world) != sent


@pytest.mark.parametrize(
    ("request_name", "reason", "by"),
    [
        ("hand back", "hand_back", "alice"),
        ("release in a hand session", "release", "alice"),
        ("forced release in a hand session", "release", "root"),
    ],
)
async def test_the_second_press_records_who_ended_the_session(
    world, lock, rig, request_name, reason, by
):
    prepare, request = HOUSE_REQUESTS[request_name]
    await prepare(rig)
    session = rig.hand.open_session(DEVICE)
    release = lock()
    await locked_out(request(rig))
    release()
    await rig.hand.resume()  # the tick finds nothing lost

    await request(rig)

    ended = rig.hand.record(session.session_id)
    assert (ended.end_reason, ended.ended_by) == (reason, by)


async def test_a_lock_during_a_device_tests_read_leaves_idle_care_its_right(world, lock, rig):
    """The test's record is stored by then; the tick drops it, since nothing was written."""
    rig.idle.restore()
    snapshot, releases = rig.control.snapshot, []

    async def then_locked(channel):
        found = await snapshot(channel)
        releases.append(lock())
        return found

    rig.control.snapshot = then_locked
    valid = rig.control.rights_at_rest()

    await locked_out(rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice))

    assert rig.control.rights_at_rest() == valid
    releases[0]()
    await rig.tests.resume()
    assert rig.tests.open_test(DEVICE) is None


async def test_a_lock_during_the_idle_hand_over_grants_no_test_right(world, lock, rig):
    rig.idle.restore()
    handover = rig.control.handover

    async def then_locked(number, reason):
        await handover(number, reason)
        lock()

    rig.control.handover = then_locked

    await locked_out(rig.tests.run("gh-01", Channel.LIGHT, rig.people.alice))

    assert rig.control.granted(RightKind.TEST) == []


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


async def refused_resume(world) -> None:
    with pytest.raises(Denied) as refused:
        await world.svc.auto_resume_stage("stage-1", 60.0)
    assert refused.value.reason == "not_auto_resumable" and world.state() == "paused"
    assert len(world.control.granted(RightKind.STAGE)) == 1  # the start's


async def test_an_event_still_in_memory_keeps_the_stage_from_resuming_by_itself(world, lock):
    """The lock may end between the step that stores it and the one that resumes the stage."""
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    release = lock()
    await world.report(Kind.ALERT_PAUSE, detail=ALERT)
    assert world.svc.auto_resume_reason_for("stage-1") is None
    release()

    await refused_resume(world)

    await world.svc.catch_up()
    await refused_resume(world)
    await world.svc.resume_stage("stage-1", world.op)  # a person may
    assert world.state() == "running"


@pytest.mark.parametrize("awaits_edge", [False, True])
async def test_an_event_still_in_memory_shows_that_the_stage_waits_for_a_person(
    world, lock, awaits_edge
):
    await world.running()
    if awaits_edge:  # a recovery left on the pump's read-back alone
        await world.report(Kind.PUMP_OFF_UNCONFIRMED)
        now = world.clock.now()
        world.control.clearance = PumpOffClearance("off-1", now, "run-1", None, None)
        await world.svc.try_exit_recovery("stage-1")
    else:
        await world.report(Kind.DISCONNECT_AFFECTS)
    assert resumes_by_itself(world.svc, world.svc.stage("stage-1")) is True
    release = lock()
    await world.report(Kind.ALERT_PAUSE, detail=ALERT)
    release()

    assert resumes_by_itself(world.svc, world.svc.stage("stage-1")) is False
    await world.svc.pause_stage("stage-1", world.op, "look")
    for _ in range(2):  # in memory, then stored
        (waiting,) = world.svc.waiting_stages()
        assert waiting["held"] is False
        await world.svc.catch_up()


async def test_an_event_of_another_stage_blocks_nothing(world, lock):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    world.svc.late.events["other"] = world.event(Kind.ALERT_PAUSE, "stage-2", detail=ALERT)

    assert world.svc.auto_resume_reason_for("stage-1") == "disconnect_affects"


@pytest.mark.parametrize("locked", [True, False])
async def test_an_alert_during_the_checks_of_a_resume_stops_it(world, lock, monkeypatch, locked):
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    differences = world.control.differences

    async def meanwhile(expected):
        release = lock() if locked else lambda: None
        await world.report(Kind.ALERT_PAUSE, detail=ALERT)
        release()
        return await differences(expected)

    monkeypatch.setattr(world.control, "differences", meanwhile)

    await refused_resume(world)


async def test_one_kept_event_that_fails_does_not_hold_up_the_next(world, lock, monkeypatch):
    await world.running()
    release = lock()
    broken, fine = world.event(Kind.ALERT_PAUSE, detail=ALERT), None
    await world.svc.report(broken)
    fine = world.event(Kind.EXTERNAL_CHANGE, detail=STUCK)
    await world.svc.report(fine)
    release()
    take = world.svc._take

    async def fails_on_the_first(event):
        if event.event_id == broken.event_id:
            raise RuntimeError("broken")
        await take(event)

    monkeypatch.setattr(world.svc, "_take", fails_on_the_first)

    with pytest.raises(RuntimeError, match="broken"):
        await world.svc.catch_up()

    assert world.state() == "paused" and history(world)[-1] == "external_change"
    assert list(world.svc.late.events) == [broken.event_id]  # tried again, and told of


@pytest.mark.parametrize("kind", [Kind.ALERT_PAUSE, Kind.EXTERNAL_CHANGE])
async def test_a_stop_after_the_lock_stores_a_kept_event(world, lock, kind):
    """The control ledger is closed by then: a running stage pauses without a hand-over, and the
    next start voids every right. So the next process does not resume the stage by itself."""
    await world.running()
    release = lock()
    await world.report(kind, detail=ALERT if kind is Kind.ALERT_PAUSE else STUCK)
    release()
    before = told(world)

    world.svc.close_late()

    assert world.state() == "paused" and history(world)[-1] == kind.value
    assert told(world) == before and world.svc.late.events == {}
    await world.svc.on_restart()
    await world.svc.try_exit_recovery("stage-1")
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
