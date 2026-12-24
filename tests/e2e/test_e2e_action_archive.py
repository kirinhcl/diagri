"""An action record that does not reach the archive raises an alert, and the tick writes it later:
in this process or in the next one. The device's side goes on as if nothing had happened."""

import sqlite3

import pytest
from e2e_support import STAGE

from growbridge.archive.models import ActionState
from growbridge.archive.store import Archive
from growbridge.control import action_archive

KIND = "action_archive"


class Faults:
    """What ``Archive.append_action`` does before it stores a record, in every runtime."""

    def __init__(self):
        self.failures = 0  # how many calls still fail as if the disk did
        self.refuse = False  # refuse every confirmed record


@pytest.fixture
def faults(monkeypatch):
    made, real = Faults(), Archive.append_action

    def append(self, record):
        if made.failures:
            made.failures -= 1
            raise OSError("disk I/O error")
        if made.refuse and record.state is ActionState.CONFIRMED:
            raise sqlite3.IntegrityError("constraint failed")
        real(self, record)

    monkeypatch.setattr(Archive, "append_action", append)
    return made


def alerts(runtime) -> dict:
    return {a.key: a for a in runtime.book.open() if a.kind == KIND}


def raised(runtime, key) -> list:
    """Every alert of this key ever stored, open or closed."""
    wanted = "SELECT event_id FROM observer_alerts WHERE kind = ? AND key = ? ORDER BY rowid"
    rows = runtime.book.db.query(wanted, (KIND, key))
    return [runtime.book.get(row["event_id"]) for row in rows]


def assert_complete(runtime) -> None:
    """The archive's last row of every request is the ledger's record, and no row is there twice."""
    ledger = runtime.control.ledger
    stored = [ledger.action(request_id)[0] for _, request_id, _ in ledger.actions_after(0, 9999)]
    assert stored
    assert [runtime.archive.last_action(r.request_id, r.created_at) for r in stored] == stored
    rows = [record.model_dump_json() for record in runtime.archive.actions()]
    assert len(rows) == len(set(rows))


async def running(world):
    runtime = await world.boot()
    await world.beat(runtime)
    await world.approved_stage(runtime)
    return runtime


async def test_one_failed_copy_is_told_and_made_good_by_the_next_tick(world, faults):
    runtime = await running(world)
    faults.failures = 1

    await world.beat(runtime)
    await world.beat(runtime)

    assert_complete(runtime)
    assert alerts(runtime) == {}
    (told,) = raised(runtime, "waiting")
    assert (told.code, told.severity) == ("action_archive_waiting", "warning")
    assert told.params["count"] >= 1 and "disk I/O error" in told.params["error"]
    assert told.resolved_at is not None


async def test_while_copies_fail_the_alert_stays_open_and_the_stage_goes_on(world, faults):
    runtime = await running(world)
    faults.failures = 10**6

    for _ in range(3):
        await world.beat(runtime)

    assert runtime.archive.actions() == ()
    writes = [c for c in world.sim.commands if c["method"] == "setConfigField"]
    assert writes and runtime.workflow.stage(STAGE).state.value == "running"
    assert set(alerts(runtime)) == {"waiting"}
    assert alerts(runtime)["waiting"].count == 1  # told once while nothing about it changes
    assert "tick_step" not in {a.kind for a in runtime.book.open()}

    faults.failures = 0
    await world.beat(runtime)

    assert_complete(runtime)
    assert alerts(runtime) == {}


async def test_a_refused_record_stays_told_over_a_restart_until_it_is_taken(world, faults):
    runtime = await running(world)
    faults.refuse = True
    await world.beat(runtime)
    await world.beat(runtime)

    told = alerts(runtime)["refused"]
    assert told.code == "action_archive_refused" and told.params["count"] >= 1
    assert "constraint failed" in told.params["error"]
    assert set(told.params["request_ids"]) == set(runtime.control.action_archive.refused)
    await runtime.stop()

    again = await world.boot()
    await world.beat(again)
    assert alerts(again)["refused"].event_id == told.event_id
    await again.stop()
    faults.refuse = False

    mended = await world.boot()
    await world.beat(mended)
    assert alerts(mended) == {}
    assert_complete(mended)


async def test_an_alert_of_the_last_process_stays_until_the_ledger_is_checked(
    world, faults, monkeypatch
):
    runtime = await running(world)
    await world.beat(runtime)
    runtime.alert(KIND, "waiting", "left open", "warning")
    await runtime.stop()
    monkeypatch.setattr(action_archive, "STEP_SECONDS", 0.0)  # one record a step

    again = await world.boot()
    await world.beat(again)
    assert not again.control.action_archive.checked and "waiting" in alerts(again)
    for _ in range(20):
        await world.beat(again)

    assert again.control.action_archive.checked and alerts(again) == {}


async def test_an_alert_that_could_not_be_stored_is_raised_again(world, faults, monkeypatch):
    runtime = await running(world)
    real, lost = runtime.book.raise_alert, []

    def raise_alert(kind, *args, **kwargs):
        if kind == KIND and not lost:
            lost.append(kind)
            raise sqlite3.OperationalError("database is locked")
        return real(kind, *args, **kwargs)

    monkeypatch.setattr(runtime.book, "raise_alert", raise_alert)
    faults.failures = 1
    await world.beat(runtime)
    assert lost and raised(runtime, "waiting") == []

    await world.beat(runtime)

    assert len(raised(runtime, "waiting")) == 1 and alerts(runtime) == {}


async def test_old_gaps_found_at_a_start_are_filled_without_an_alert(world, faults):
    runtime = await running(world)
    await world.beat(runtime)
    runtime.archive.db.execute("DELETE FROM actions")  # as a crash between the two writes
    await runtime.stop()

    again = await world.boot()
    await world.beat(again)

    assert_complete(again)
    assert raised(again, "waiting") == []
    assert again.control.ledger.events("actions_archived_late")


async def test_a_stop_with_records_waiting_leaves_them_to_the_next_start(world, faults):
    runtime = await running(world)
    faults.failures = 10**6
    await world.beat(runtime)
    assert runtime.control.action_archive.waiting
    await runtime.stop()
    faults.failures = 0

    again = await world.boot()
    await world.beat(again)

    assert_complete(again)
    assert alerts(again) == {}
