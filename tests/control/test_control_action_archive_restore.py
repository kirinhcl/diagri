"""What a ledger record may be written after, in the archive: every order of the two, for the same
action and for another one under the same request id, as in the table of the design
2026-12-22-action-archive-retry. Mostly it matters once the ledger was restored from a backup."""

import pytest
from test_control_action_archive import DOWN, Sink, keeper, keys, record, service_with, store
from test_control_edge_guard import PUMP_SECONDS, Edge

from growbridge.archive.models import ActionRecord, ActionState, Channel

PENDING, SENT, UNKNOWN = ActionState.PENDING, ActionState.MAYBE_SENT, ActionState.UNKNOWN
CONFIRMED, FAILED, VOID = ActionState.CONFIRMED, ActionState.FAILED, ActionState.VOID
PATHS = pytest.mark.parametrize("path", ["direct", "waiting", "next process"])
VOID_CODES = pytest.mark.parametrize("code", ["void_restart", "void_recovery_changed"])


@pytest.fixture
def sink(rig):
    made = Sink()
    rig.service = service_with(rig, made)
    rig.service.action_archive.step()
    return made


def rows(sink, request_id="a") -> list[ActionRecord]:
    return [item for item in sink.actions if item.request_id == request_id]


def copy_by(rig, sink, path, item) -> None:
    """The ledger holds ``item`` now, and it reaches the archive the given way."""
    store(rig, item)
    copy = keeper(rig, sink)
    if path == "direct":
        copy.publish([item])
        assert not copy.waiting
        return
    if path == "waiting":
        store(rig, record("other"))
        sink.down = DOWN
        copy.publish([record("other")])
        copy.publish([item])
        assert list(copy.waiting) == ["other", item.request_id]
        sink.down = None
    while copy.step():
        pass


def before_the_start(rig, sink, path) -> None:
    """How what the next start closes will reach the archive (then ``after_the_start``)."""
    if path == "waiting":
        store(rig, record("other"))
        sink.down = DOWN
        rig.service.action_archive.publish([record("other")])
    elif path == "next process":  # this one stops before it copies anything
        rig.service = service_with(rig, None)


def after_the_start(rig, sink, path) -> None:
    sink.down = None
    if path == "next process":
        rig.service = service_with(rig, sink)
    while rig.service.action_archive.step():
        pass


def assert_at_rest(rig, sink) -> None:
    """Another process finds nothing missing and adds nothing: no record is written for ever."""
    before = list(sink.actions)
    copy = keeper(rig, sink)
    while copy.step():
        pass
    assert sink.actions == before
    assert copy.checked and not copy.waiting and copy.unarchived("experiment-1") == ()


# --- the whole table -----------------------------------------------------------------------------

ARCHIVED = {
    "pending": record("a", PENDING),
    "maybe_sent": record("a", SENT),
    "unknown": record("a", UNKNOWN, error_code="lost_receipt"),
    "settled": record("a", UNKNOWN, error_code="settled_applied", settled_at=1500.0),
    "confirmed": record("a", CONFIRMED, ran_seconds=4.2),
    "failed": record("a", FAILED, error_code="device_rejected"),
    "void": record("a", VOID, error_code="void_handover"),
}
LEDGER = {
    "pending": record("a", PENDING),
    "maybe_sent": record("a", SENT),
    "void by a start": record("a", VOID, error_code="void_restart"),
    "void by a new number": record("a", VOID, error_code="void_recovery_changed"),
    "other void": record("a", VOID, error_code="void_handover"),
    "unknown by a start": record("a", UNKNOWN, error_code="lost_receipt"),
    "unknown answer": record("a", UNKNOWN, error_code="readback_timeout"),
    "settled": record("a", UNKNOWN, error_code="settled_not_applied", settled_at=2000.0),
    "confirmed": record("a", CONFIRMED, ran_seconds=4.2),
    "failed": record("a", FAILED, error_code="device_rejected"),
}
# "+" written, "." not written; one mark per row of ARCHIVED, in its order
COMPARED = {
    "pending": ".......",
    "maybe_sent": "+......",
    "void by a start": "+......",
    "void by a new number": "+......",
    "other void": "+......",
    "unknown by a start": "++.....",
    "unknown answer": "+++....",
    "settled": "+++....",
    "confirmed": "++++.++",
    "failed": "+++++.+",
}
# publish looks at the archive for these alone; any other record may precede a device command
LOOKED_AT = {"void by a start", "void by a new number", "unknown by a start", "settled"}
SAME = 1000.0  # ``created_at`` of every ledger record above


@PATHS
@pytest.mark.parametrize("created_at", [None, SAME, SAME + 0.5, SAME - 1])
@pytest.mark.parametrize("held", LEDGER)
def test_every_order_of_ledger_record_and_archived_row(rig, sink, held, created_at, path):
    """``created_at`` of the archived action: None for no row at all, ``SAME`` for the ledger's
    own action, any other for another action that had the same request id."""
    item = LEDGER[held]
    archived = {"nothing": None} if created_at is None else ARCHIVED
    for index, (name, row) in enumerate(archived.items()):
        rig.db.execute("DELETE FROM control_actions")
        before = [] if row is None else [row.model_copy(update={"created_at": created_at})]
        sink.actions[:] = before

        copy_by(rig, sink, path, item)

        always = created_at != SAME or (path == "direct" and held not in LOOKED_AT)
        written = always or COMPARED[held][index] == "+"
        assert rows(sink) == before + [item] * written, name
        assert_at_rest(rig, sink)


# --- a settled unknown after another one ---------------------------------------------------------


@PATHS
async def test_the_settlement_nearest_to_the_event_stands(rig, sink, path):
    """Read back as applied, then the ledger is restored; by now the device shows another level."""
    store(rig, record("a", SENT))
    first = record("a", UNKNOWN, error_code="settled_applied", settled_at=1500.0)
    sink.actions += [record("a", SENT), first]
    before_the_start(rig, sink, path)

    await rig.service.startup()
    assert await rig.service.reconcile_unsettled() == ()
    after_the_start(rig, sink, path)

    assert rig.service.receipt("a").error_code == "settled_not_applied"
    assert rows(sink) == [record("a", SENT), first]
    assert_at_rest(rig, sink)


# --- never void after maybe_sent -----------------------------------------------------------------


@PATHS
@VOID_CODES
async def test_a_command_that_may_have_gone_out_is_never_called_void(rig, sink, path, code):
    store(rig, record("a", PENDING))
    sink.actions += [record("a", PENDING), record("a", SENT)]
    before = rows(sink)
    before_the_start(rig, sink, path)

    if code == "void_restart":
        await rig.service.startup()
    else:
        rig.service.bump_recovery("restored")
    after_the_start(rig, sink, path)

    assert rig.service.receipt("a").error_code == code
    assert rows(sink) == before
    assert_at_rest(rig, sink)


# --- the request id used again -------------------------------------------------------------------


@PATHS
async def test_a_second_action_under_a_used_request_id_is_archived_too(rig, sink, path):
    """The restored ledger does not know the id, so it is used for a second device write. That
    was on its way when the process stopped: how it ended is unknown."""
    now = rig.clock.now()
    first = record("a", CONFIRMED, ran_seconds=4.2, created_at=now - 60)
    sink.actions.append(first)
    store(rig, record("a", SENT, created_at=now))
    before_the_start(rig, sink, path)

    await rig.service.startup()
    after_the_start(rig, sink, path)

    second = rig.service.receipt("a")
    assert second.state is UNKNOWN and second.created_at == now
    assert rows(sink) == [first, second]
    assert_at_rest(rig, sink)


@PATHS
@pytest.mark.parametrize("held", LEDGER)
def test_a_second_action_under_the_id_does_not_hide_the_first_ones_rows(rig, sink, held, path):
    """The ledger was restored twice: it has the first action again, and the archive has rows of
    a second one behind it. The first is compared with its own last row, as in the table."""
    item = LEDGER[held]
    second = record("a", CONFIRMED, created_at=SAME + 60)
    for index, (name, row) in enumerate(ARCHIVED.items()):
        rig.db.execute("DELETE FROM control_actions")
        before = [row, second]
        sink.actions[:] = before

        copy_by(rig, sink, path, item)

        written = (path == "direct" and held not in LOOKED_AT) or COMPARED[held][index] == "+"
        assert rows(sink) == before + [item] * written, name
        assert_at_rest(rig, sink)


@PATHS
@pytest.mark.parametrize("held", [PENDING, SENT])
async def test_two_restores_leave_the_first_watering_as_it_was_archived(rig, sink, path, held):
    """What the start makes of the first action, void or unknown, is not written again."""
    now = rig.clock.now()
    pump = {"channel": Channel.PUMP, "planned_level": 1, "created_at": now - 60}
    watered = [record("a", SENT, **pump), record("a", CONFIRMED, ran_seconds=4.2, **pump)]
    second = record("a", VOID, error_code="void_restart", created_at=now - 30)
    sink.actions += [*watered, second]
    store(rig, record("a", held, **pump))
    before_the_start(rig, sink, path)

    await rig.service.startup()
    after_the_start(rig, sink, path)

    assert rig.service.receipt("a").state is (VOID if held is PENDING else UNKNOWN)
    assert rows(sink) == [*watered, second]
    assert_at_rest(rig, sink)


# --- an answer that comes after the settlement ---------------------------------------------------


@pytest.mark.parametrize("stopped", [False, True])
def test_a_late_unknown_answer_that_waited_is_covered_by_the_settlement(rig, sink, stopped):
    """A start in the same process closed a write on its way and a person settled it; then its
    answer comes, unknown as well. The ledger is unsettled again, the archive knows more."""
    settled = record("a", UNKNOWN, error_code="lost_receipt", settled_at=1500.0)
    late = record("a", UNKNOWN, error_code="readback_timeout")
    store(rig, settled, record("other"))
    sink.actions.append(settled)
    copy = rig.service.action_archive
    sink.down = DOWN
    copy.publish([record("other")])
    rig.service.ledger.update_action(late)
    copy.publish([late])
    assert copy.unarchived("experiment-1") == keys("a", "other")  # named as long as it waits
    sink.down = None
    if stopped:
        copy = keeper(rig, sink)

    copy.step()

    assert rows(sink) == [settled]
    assert copy.unarchived("experiment-1") == ()
    rig.service.ledger.update_action(late.model_copy(update={"settled_at": 2000.0}))
    assert_at_rest(rig, sink)  # the first settlement stands, also once it is settled again


# --- the device's side ---------------------------------------------------------------------------


async def test_an_unreadable_archive_does_not_disturb_a_settling_pump_off(rig, sink, monkeypatch):
    edge = Edge(rig.service, rig.bridge, rig.clock, rig.db)
    session = await edge.reconnect()
    session.fail_off = True
    run = await rig.service.irrigate(edge.pump(edge.manual_right()), PUMP_SECONDS)
    session.fail_off = False
    assert run.state is UNKNOWN and rig.service.interlocked()
    assert session.armed is not None
    asked = []

    def last_action(request_id, created_at):
        asked.append((request_id, rig.service.interlocked()))
        raise RuntimeError("the archive cannot be read")

    with monkeypatch.context() as patch:
        patch.setattr(sink, "last_action", last_action)
        assert await rig.service.pump_off() is True

    assert asked == [("run-1", False)]  # only for the settled run, with the interlock off already
    assert not rig.service.interlocked()
    assert edge.calls[-1] == ("disarm",) and session.armed is None
    assert session.config["outlet"]["O4"]["mOnOff"] == 0
    assert list(rig.service.action_archive.waiting) == ["run-1"]

    rig.service.action_archive.step()

    settled = rig.service.receipt("run-1")
    assert settled.settled_at is not None and settled.channel is Channel.PUMP
    assert sink.last_action("run-1", settled.created_at) == settled
