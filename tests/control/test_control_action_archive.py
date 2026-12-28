"""The archive's copy of the action records: a copy that fails never touches the device's side, and
is made good from the ledger afterwards, once and never with an older state."""

import asyncio
import sqlite3
import time

import pytest

from growbridge.archive.db import BUSY_SECONDS, Database
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.archive.store import Archive
from growbridge.control import action_archive
from growbridge.control.action_archive import ActionArchive, Waiting
from growbridge.control.service import ControlService
from growbridge.ports import ActionKey, PumpOffRequest
from growbridge.sim.fixtures import make_safety

FULL_WAIT = BUSY_SECONDS  # the least a wait for the lock takes; without one, milliseconds
DOWN = sqlite3.OperationalError("database is locked")


class Sink:
    """An archive in memory that can be down, fail for some calls or refuse some requests."""

    def __init__(self):
        self.actions: list[ActionRecord] = []
        self.down: Exception | None = None
        self.fail_states: set[ActionState] = set()  # appends of these states fail once each
        self.refuse: set[str] = set()
        self.tried: list[tuple[str, str]] = []

    def append_action(self, record):
        self.tried.append((record.request_id, record.state.value))
        if self.down is not None:
            raise self.down
        if record.state in self.fail_states:
            self.fail_states.discard(record.state)
            raise OSError("disk I/O error")
        if record.request_id in self.refuse:
            raise sqlite3.IntegrityError("constraint failed")
        self.actions.append(record)

    def last_action(self, request_id, created_at):
        key = (request_id, created_at)
        found = [record for record in self.actions if (record.request_id, record.created_at) == key]
        return found[-1] if found else None

    def append_sample(self, record):
        raise AssertionError("no samples here")

    def last(self, request_id):
        return [record for record in self.actions if record.request_id == request_id][-1]

    def states(self, request_id):
        return [r.state.value for r in self.actions if r.request_id == request_id]


def service_with(rig, sink) -> ControlService:
    """A service on the rig's device and ledger that archives into ``sink``, ready to write."""
    service = ControlService(rig.bridge, rig.db, rig.clock, "host-a", sink)
    service.ready = True
    return service


@pytest.fixture
def sink(rig):
    made = Sink()
    rig.service = service_with(rig, made)
    rig.service.action_archive.step()
    return made


def record(request_id, state=ActionState.CONFIRMED, **fields) -> ActionRecord:
    base = dict(
        request_id=request_id,
        state=state,
        channel=Channel.LIGHT,
        planned_level=40,
        right_number=1,
        right_kind=RightKind.STAGE,
        trigger="test",
        created_at=1000.0,
        experiment_id="experiment-1",
    )
    return ActionRecord(**{**base, **fields})


def keys(*request_ids) -> tuple[ActionKey, ...]:
    """How ``unarchived`` names the actions that ``record`` makes."""
    return tuple(ActionKey(request_id, 1000.0) for request_id in request_ids)


def store(rig, *records) -> None:
    for item in records:
        rig.service.ledger.insert_action(item, "print")


def keeper(rig, sink, **options) -> ActionArchive:
    """The copy as a new process has it: nothing in memory, the whole ledger to check."""
    return ActionArchive(rig.service.ledger, sink, rig.clock, **options)


async def light(rig, right, level, request_id):
    return await rig.service.submit(rig.request(right, Channel.LIGHT, level, request_id))


# --- 1: the device's side ------------------------------------------------------------------------


async def _device_story(rig, tag) -> tuple[list, list]:
    """What the calls answer and what the device is sent."""
    rig.sim.commands.clear()
    stage = rig.stage_right()
    results = [(await light(rig, stage, 40, f"light-{tag}")).state]
    await rig.service.handover(stage, "test")
    pump = rig.request(rig.manual_right(), Channel.PUMP, 1, f"pump-{tag}")
    results.append((await rig.service.irrigate(pump, 0.01)).state)
    results.append(await rig.service.pump_off())
    return results, [command["params"]["keyPath"] for command in rig.writes()]


async def test_a_failing_archive_changes_nothing_about_the_device(rig):
    expected = await _device_story(rig, "good")
    broken = Sink()
    broken.down = DOWN
    rig.service = service_with(rig, broken)

    assert await _device_story(rig, "broken") == expected
    assert expected[0] == [ActionState.CONFIRMED, ActionState.CONFIRMED, True]
    assert broken.actions == []


# --- 2 to 4: which record is written later -------------------------------------------------------


async def test_a_missed_confirmation_is_written_once(rig, sink):
    sink.fail_states = {ActionState.CONFIRMED}
    await light(rig, rig.stage_right(), 40, "a")
    assert sink.states("a") == ["pending", "maybe_sent"]

    for _ in range(3):
        rig.service.action_archive.step()

    assert sink.states("a") == ["pending", "maybe_sent", "confirmed"]
    assert sink.last("a") == rig.service.receipt("a")
    events = rig.service.ledger.events("actions_archived_late")
    assert events == [{"request_ids": ["a"]}]


async def test_a_missed_state_that_a_later_one_overtook_is_not_made_up(rig, sink):
    right = rig.stage_right()
    sink.fail_states = {ActionState.PENDING}
    await light(rig, right, 40, "a")

    rig.service.action_archive.step()

    # from the first miss on, nothing is tried before the bytes leave; the step writes the last
    assert sink.states("a") == ["confirmed"]
    assert sink.tried == [("a", "pending"), ("a", "confirmed")]


def test_a_request_the_archive_already_has_adds_no_row(rig, sink):
    store(rig, record("a"))
    sink.actions.append(record("a"))
    copy = keeper(rig, sink)
    copy.waiting["a"] = Waiting("experiment-1", 1000.0)

    copy.step()

    assert sink.states("a") == ["confirmed"] and not copy.waiting


def test_only_the_ledgers_present_state_is_written(rig, sink):
    copy = keeper(rig, sink)
    copy.step()
    sent = record("a", ActionState.MAYBE_SENT)
    store(rig, sent)
    sink.down = DOWN
    copy.publish([sent])
    rig.service.ledger.update_action(record("a"))
    copy.publish([record("a")])
    sink.down = None

    copy.step()

    assert sink.states("a") == ["confirmed"]


# --- 5 to 7: failures ----------------------------------------------------------------------------


async def test_with_a_record_waiting_the_archive_is_not_tried_before_sending(rig, sink):
    sink.down = DOWN
    right = rig.stage_right()
    await light(rig, right, 40, "a")
    assert sink.tried == [("a", "pending")]

    assert (await light(rig, right, 50, "b")).state is ActionState.CONFIRMED

    assert len(sink.tried) == 1
    assert list(rig.service.action_archive.waiting) == ["a", "b"]


async def test_an_archive_that_is_down_is_tried_once_a_step_until_it_is_back(rig, sink):
    copy = rig.service.action_archive
    sink.down = DOWN
    right = rig.stage_right()
    for index in range(3):
        await light(rig, right, 40 + index, f"r{index}")
    sink.tried.clear()

    assert copy.step() is False
    assert len(sink.tried) == 1 and len(copy.waiting) == 3 and copy.stuck
    sink.down = None
    copy.step()

    assert not copy.waiting and not copy.stuck
    assert [r.request_id for r in sink.actions] == ["r0", "r1", "r2"]


async def test_a_refused_record_lets_the_others_pass_and_is_tried_with_its_next_state(rig, sink):
    copy = rig.service.action_archive
    store(rig, record("bad"), record("good"))
    sink.refuse = {"bad"}
    copy.publish([record("bad"), record("good")])

    copy.step()
    copy.step()

    assert sink.states("good") == ["confirmed"] and not copy.waiting
    assert list(copy.refused) == ["bad"] and "constraint failed" in copy.refused["bad"].error
    assert copy.unarchived("experiment-1") == keys("bad")
    assert copy.unarchived("experiment-2") == ()
    assert len([t for t in sink.tried if t[0] == "bad"]) == 2  # the copy and one retry
    sink.refuse = set()
    settled = record("bad", settled_at=2000.0)
    rig.service.ledger.update_action(settled)
    copy.publish([settled])
    assert not copy.refused and sink.last("bad") == settled


# --- 8 and 9: the check at a start ---------------------------------------------------------------


def test_a_new_process_makes_good_what_earlier_ones_lost(rig, sink):
    settled = record("ahead", ActionState.UNKNOWN, settled_at=2000.0)
    store(
        rig,
        record("absent"),
        record("behind"),
        record("same"),
        record("ahead", ActionState.UNKNOWN),
        record("broken"),
        record("last"),
    )
    rig.db.execute("UPDATE control_actions SET record = '{}' WHERE request_id = 'broken'")
    sink.actions += [record("behind", ActionState.MAYBE_SENT), record("same"), settled]
    copy = keeper(rig, sink)
    assert not copy.checked

    copy.step()

    assert copy.checked and not copy.waiting
    assert sink.states("absent") == ["confirmed"]
    assert sink.states("behind") == ["maybe_sent", "confirmed"]
    assert sink.states("same") == ["confirmed"]
    assert [r for r in sink.actions if r.request_id == "ahead"] == [settled]
    assert sink.states("last") == ["confirmed"]
    assert list(copy.refused) == ["broken"] and copy.refused["broken"].created_at is None
    assert not copy.missed  # an old gap made good on the spot is no new failure


def test_a_row_of_an_older_version_is_not_a_gap(rig, tmp_path):
    db = Database(tmp_path / "archive.sqlite3")
    archive = Archive(db, tmp_path / "archive", rig.clock)
    store(rig, record("old"))
    archive.append_action(record("old"))
    db.execute("UPDATE actions SET body = json_remove(body, '$.outlet', '$.ended_early_params')")

    keeper(rig, archive).step()

    assert len(archive.actions()) == 1
    db.close()


def test_a_step_stops_at_its_time_limit_and_goes_on_from_there(rig, sink):
    store(rig, *(record(f"r{index}") for index in range(5)))
    now = [0.0]

    def timer():
        now[0] += action_archive.STEP_SECONDS  # every look at the clock uses the limit up
        return now[0]

    copy = keeper(rig, sink, timer=timer)
    steps = 0
    while copy.step():
        steps += 1
        assert steps < 50

    assert steps > 1 and copy.checked
    assert [r.request_id for r in sink.actions] == [f"r{index}" for index in range(5)]


def test_an_archive_that_cannot_be_read_stops_the_check_where_it_is(rig, sink, monkeypatch):
    store(rig, record("a"))
    copy = keeper(rig, sink)

    def unreadable(request_id, created_at):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(sink, "last_action", unreadable)
        assert copy.step() is False
    assert not copy.checked and not copy.refused

    copy.step()
    assert copy.checked and sink.states("a") == ["confirmed"]


def test_a_readable_record_refused_by_the_check_keeps_its_time(rig, sink, monkeypatch):
    store(rig, record("a"))
    copy = keeper(rig, sink)

    def refusing(request_id, created_at):
        raise RuntimeError("no reason that has to do with the archive's file")

    monkeypatch.setattr(sink, "last_action", refusing)
    copy.step()

    assert copy.checked and list(copy.refused) == ["a"]
    assert copy.unarchived("experiment-1") == keys("a")


MANY = 2 * action_archive.CHECK_ROWS + 500


async def test_the_check_finds_every_gap_while_nothing_can_be_written(rig, sink):
    names = [f"r{index:05}" for index in range(MANY)]
    with rig.db.transaction():
        store(rig, *(record(name) for name in names))
    copy = keeper(rig, sink)
    sink.down = DOWN

    await copy.catch_up()

    assert copy.checked and copy.stuck
    assert copy.unarchived("experiment-1") == keys(*names)
    sink.down = None
    copy.step()
    assert sink.actions


def test_the_check_goes_on_even_when_a_failed_write_uses_the_time_up(rig, sink):
    store(rig, *(record(f"r{index}") for index in range(5)))
    now = [0.0]

    def timer():
        now[0] += action_archive.STEP_SECONDS
        return now[0]

    copy = keeper(rig, sink, timer=timer)
    sink.down = DOWN
    steps = 0
    while copy.step():
        steps += 1
        assert steps < 50

    assert steps > 1 and copy.checked and len(copy.waiting) == 5


def _unreadable(request_id, created_at):
    raise sqlite3.OperationalError("disk I/O error")


def test_a_read_failure_that_is_over_does_not_count_as_a_failed_copy(rig, sink, monkeypatch):
    store(rig, record("gap"))
    copy = keeper(rig, sink)
    with monkeypatch.context() as patch:
        patch.setattr(sink, "last_action", _unreadable)
        copy.step()
    assert copy.stuck
    now = [0.0]

    def timer():  # the time is up once the gap is found, before it is written
        now[0] += action_archive.STEP_SECONDS
        return now[0]

    copy.timer = timer
    copy.step()

    assert list(copy.waiting) == ["gap"] and not copy.stuck


# --- a ledger restored from an older copy: the archive is ahead of it ----------------------------


SENT_STATES = (ActionState.PENDING, ActionState.MAYBE_SENT)
RESTORED = pytest.mark.parametrize("restored", SENT_STATES)


def _restored(rig, sink, state, final=ActionState.CONFIRMED) -> None:
    """The ledger holds an early state of a request whose end the archive has."""
    store(rig, record("a", state))
    sink.actions += [record("a", early) for early in SENT_STATES]
    sink.actions.append(record("a", final))


@RESTORED
@pytest.mark.parametrize("final", [ActionState.CONFIRMED, ActionState.FAILED, ActionState.UNKNOWN])
async def test_a_start_after_a_restore_does_not_cover_an_archived_end(rig, sink, restored, final):
    _restored(rig, sink, restored, final)
    before = list(sink.actions)

    await rig.service.startup()
    rig.service.action_archive.step()
    keeper(rig, sink).step()  # nor does the check of the next process

    assert rig.service.receipt("a").state in (ActionState.VOID, ActionState.UNKNOWN)
    assert sink.actions == before
    assert rig.service.unarchived_actions("experiment-1") == ()


async def test_a_new_recovery_number_after_a_restore_does_not_cover_an_archived_end(rig, sink):
    _restored(rig, sink, ActionState.PENDING)
    before = list(sink.actions)

    rig.service.bump_recovery("restored")
    rig.service.action_archive.step()

    assert rig.service.receipt("a").state is ActionState.VOID
    assert sink.actions == before


@RESTORED
async def test_nor_does_a_record_that_had_to_wait(rig, sink, restored):
    _restored(rig, sink, restored)
    store(rig, record("other"))
    before = list(sink.actions)
    copy = rig.service.action_archive
    sink.down = DOWN
    copy.publish([record("other")])

    await rig.service.startup()
    assert "a" in copy.waiting
    sink.down = None
    copy.step()

    assert sink.actions == [*before, record("other")] and not copy.waiting


async def test_an_archive_that_cannot_be_read_at_a_start_is_compared_later(rig, sink, monkeypatch):
    _restored(rig, sink, ActionState.PENDING)
    before = list(sink.actions)
    with monkeypatch.context() as patch:
        patch.setattr(sink, "last_action", _unreadable)
        await rig.service.startup()
    assert list(rig.service.action_archive.waiting) == ["a"] and sink.actions == before

    rig.service.action_archive.step()

    assert sink.actions == before and not rig.service.action_archive.waiting


@pytest.mark.parametrize(
    ("early", "closed"),
    [(ActionState.PENDING, "void"), (ActionState.MAYBE_SENT, "unknown")],
)
async def test_without_a_restore_a_start_archives_what_it_closes(rig, sink, early, closed):
    store(rig, record("a", early))
    sink.actions.append(record("a", early))

    await rig.service.startup()

    assert sink.states("a") == [early.value, closed]


WAITS = pytest.mark.parametrize("waits", [False, True])
SETTLED_BY = pytest.mark.parametrize("settled_by", ["pump_off", "reconcile", "onsite_check"])
PATHS = pytest.mark.parametrize("path", ["direct", "waiting", "next process"])


@WAITS
async def test_a_result_settled_later_still_reaches_the_archive(rig, sink, waits):
    _restored(rig, sink, ActionState.MAYBE_SENT, ActionState.UNKNOWN)
    await rig.service.startup()
    sink.down = DOWN if waits else None

    await rig.service.onsite_check("alice", "looked at it")
    sink.down = None
    rig.service.action_archive.step()

    assert sink.last("a") == rig.service.receipt("a")
    assert sink.last("a").settled_at is not None


async def _settled(rig, sink, settled_by, path, *archived, early=ActionState.MAYBE_SENT) -> list:
    """The archive's rows of "a" after a start on a restored ledger, which holds it as ``early``,
    and its settlement. ``archived`` are the rows from before the restore, as (state, fields)."""
    pump = {"channel": Channel.PUMP, "planned_level": 1} if settled_by == "pump_off" else {}
    lost = {"error_code": "lost_receipt"} if early is ActionState.UNKNOWN else {}
    store(rig, record("a", early, **pump, **lost), record("other"))
    sink.actions += [record("a", state, **pump, **fields) for state, fields in archived]
    if path == "waiting":
        sink.down = DOWN
        rig.service.action_archive.publish([record("other")])
    elif path == "next process":  # it stopped before it copied anything
        rig.service = service_with(rig, None)

    await rig.service.startup()
    if settled_by == "pump_off":
        assert await rig.service.pump_off()
    elif settled_by == "reconcile":
        assert await rig.service.reconcile_unsettled() == ()
    else:
        await rig.service.onsite_check("alice", "looked at it")
    sink.down = None
    if path == "next process":
        rig.service = service_with(rig, sink)
    while rig.service.action_archive.step():
        pass

    held = rig.service.receipt("a")
    assert held.state is ActionState.UNKNOWN and held.settled_at is not None
    assert rig.service.unarchived_actions("experiment-1") == ()
    keeper(rig, sink).step()  # the check of yet another process changes nothing
    return [item for item in sink.actions if item.request_id == "a"]


@PATHS
@SETTLED_BY
@pytest.mark.parametrize("early", [ActionState.MAYBE_SENT, ActionState.UNKNOWN])
@pytest.mark.parametrize("final", [ActionState.CONFIRMED, ActionState.FAILED])
async def test_a_settled_unknown_never_covers_an_archived_known_end(
    rig, sink, settled_by, path, early, final
):
    known = (final, {"ran_seconds": 4.2})
    rows = await _settled(
        rig, sink, settled_by, path, (ActionState.MAYBE_SENT, {}), known, early=early
    )

    assert [row.state for row in rows] == [ActionState.MAYBE_SENT, final]
    assert rows[-1].ran_seconds == 4.2


@PATHS
@SETTLED_BY
@pytest.mark.parametrize("last", [*SENT_STATES, ActionState.UNKNOWN])
async def test_a_settled_unknown_follows_an_archived_open_end(rig, sink, settled_by, path, last):
    rows = await _settled(rig, sink, settled_by, path, (last, {}))

    assert rows[-1] == rig.service.receipt("a")


async def test_settling_reads_the_archive_only_after_the_device_write(rig, sink, monkeypatch):
    store(rig, record("a", ActionState.MAYBE_SENT, channel=Channel.PUMP, planned_level=1))
    await rig.service.startup()
    rig.sim.commands.clear()
    reads = []

    def last_action(request_id, created_at):
        reads.append((request_id, len(rig.writes())))

    monkeypatch.setattr(sink, "last_action", last_action)

    assert await rig.service.pump_off()

    assert reads == [("a", 1)]  # none for the pump-off's own records


@pytest.mark.parametrize("settled_at", [None, 2000.0])
@PATHS
def test_a_result_that_arrives_after_a_start_closed_its_action_is_archived(
    rig, sink, path, settled_at
):
    """A start in the same process closes a write still on its way; its answer comes afterwards,
    even after the action was settled. What is known then follows what was not."""
    store(rig, record("a"))
    closed = {"error_code": "lost_receipt", "settled_at": settled_at}
    sink.actions.append(record("a", ActionState.UNKNOWN, **closed))
    copy = keeper(rig, sink)
    if path == "waiting":
        copy.waiting["a"] = Waiting("experiment-1", 1000.0)
    elif path == "direct":
        copy.publish([record("a")])

    copy.step()

    assert sink.states("a") == ["unknown", "confirmed"]


async def _protect(rig) -> ActionRecord:
    right = rig.service.approve_safety(make_safety(), "alice")
    return await rig.service.submit(rig.request(right, Channel.LIGHT, 0, "a"))


async def _interlock_off(rig) -> ActionRecord:
    assert await rig.service.pump_off()
    return rig.service.receipt(rig.service.last_pump_off_id())


async def _operators_off(rig) -> ActionRecord:
    request = PumpOffRequest(request_id="a", operator="alice", trigger="operator")
    return await rig.service.operator_pump_off(request)


async def _watering(rig) -> ActionRecord:
    pump = rig.request(rig.manual_right(), Channel.PUMP, 1, "a")
    return await rig.service.irrigate(pump, 0.01)


COMMANDS = {
    "ordinary": lambda rig: light(rig, rig.stage_right(), 40, "a"),
    "protection": _protect,
    "interlock": _interlock_off,
    "operator": _operators_off,
    "watering": _watering,
}


@pytest.mark.parametrize("command", COMMANDS.values(), ids=COMMANDS)
async def test_a_device_command_never_reads_the_archive(rig, sink, monkeypatch, command):
    read = []
    monkeypatch.setattr(sink, "last_action", lambda *key: read.append(key))

    sent = await command(rig)

    assert sent.state is ActionState.CONFIRMED and read == []
    assert sink.actions[-1] == sent and not rig.service.action_archive.waiting


def test_without_an_archive_there_is_nothing_to_do(rig):
    store(rig, record("a"))
    copy = keeper(rig, None)
    copy.publish([record("a")])
    assert copy.step() is False
    assert copy.checked and not copy.waiting


# --- 10: the record is copied as it is -----------------------------------------------------------


async def test_an_irrigation_written_later_keeps_the_measured_time(rig, sink):
    sink.fail_states = {ActionState.CONFIRMED}
    pump = rig.request(rig.manual_right(), Channel.PUMP, 1, "pump")
    done = await rig.service.irrigate(pump, 0.05)

    rig.service.action_archive.step()

    assert done.ran_seconds is not None
    assert sink.last("pump").ran_seconds == done.ran_seconds


# --- another program holds the archive's lock ----------------------------------------------------


@pytest.fixture
def locked(rig, tmp_path):
    """The rig's service with a real archive whose write lock another connection holds."""
    db = Database(tmp_path / "archive.sqlite3")
    archive = Archive(db, tmp_path / "archive", rig.clock)
    rig.service = service_with(rig, archive)
    rig.service.approve_safety(make_safety(), "alice")
    blocker = sqlite3.connect(tmp_path / "archive.sqlite3", isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    yield archive, blocker
    blocker.close()
    db.close()


def _written_later(rig, archive, blocker, request_id) -> None:
    assert archive.actions() == ()
    blocker.execute("ROLLBACK")
    for _ in range(3):
        rig.service.action_archive.step()
    rows = [row for row in archive.actions() if row.request_id == request_id]
    assert rows == [rig.service.receipt(request_id)]


async def test_a_locked_archive_is_compared_in_full_without_waiting(rig, locked, database_waits):
    archive, blocker = locked
    names = [f"r{index:05}" for index in range(MANY)]
    with rig.db.transaction():
        store(rig, *(record(name) for name in names))
    copy = keeper(rig, archive)
    started = time.monotonic()

    async with asyncio.timeout(FULL_WAIT):  # ends it between two steps; each could wait anew
        await copy.catch_up()

    assert time.monotonic() - started < FULL_WAIT
    database_waits.assert_none_waited()
    assert copy.checked and copy.unarchived("experiment-1") == keys(*names)
    blocker.execute("ROLLBACK")


def test_comparing_a_settled_record_does_not_wait_for_a_locked_archive(rig, locked, database_waits):
    settled = record("a", ActionState.UNKNOWN, settled_at=2000.0)
    store(rig, settled)
    started = time.monotonic()

    rig.service.action_archive.publish([settled])

    assert time.monotonic() - started < FULL_WAIT
    database_waits.assert_none_waited()
    _written_later(rig, *locked, "a")


async def test_a_protection_write_does_not_wait_for_a_locked_archive(rig, locked, database_waits):
    request = rig.request(rig.service.protection_right(), Channel.LIGHT, 0, "protect")
    started = time.monotonic()

    sent = await rig.service.submit(request)

    assert time.monotonic() - started < FULL_WAIT
    database_waits.assert_none_waited()
    assert sent.state is ActionState.CONFIRMED and rig.writes()
    _written_later(rig, *locked, "protect")


async def test_an_operators_pump_off_does_not_wait_for_a_locked_archive(
    rig, locked, database_waits
):
    rig.sim.external_change("outlet", "O4", mOnOff=1)
    started = time.monotonic()

    sent = await rig.service.operator_pump_off(
        PumpOffRequest(request_id="off", operator="alice", trigger="operator")
    )

    assert time.monotonic() - started < FULL_WAIT
    database_waits.assert_none_waited()
    assert sent.state is ActionState.CONFIRMED
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0
    _written_later(rig, *locked, "off")


@pytest.mark.parametrize("command", [_interlock_off, _watering])
async def test_no_other_pump_off_waits_for_a_locked_archive(rig, locked, database_waits, command):
    if command is _interlock_off:
        rig.sim.external_change("outlet", "O4", mOnOff=1)
    started = time.monotonic()

    sent = await command(rig)

    assert time.monotonic() - started < FULL_WAIT
    database_waits.assert_none_waited()
    assert sent.state is ActionState.CONFIRMED
    assert rig.writes()[-1]["params"]["O4"]["mOnOff"] == 0
    assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0
    _written_later(rig, *locked, sent.request_id)
