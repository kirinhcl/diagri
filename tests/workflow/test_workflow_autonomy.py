"""The autonomy switch of a project: only its owner, only for some days, and "no" when in doubt."""

import shutil
import sqlite3

import pytest
from access_support import People
from dispatch_helpers import make_task

from growbridge.archive.db import is_busy
from growbridge.config import Settings
from growbridge.ports import Actor, Denied
from growbridge.runtime import build_runtime
from growbridge.sim.clock import FakeClock
from growbridge.workflow.autonomy import (
    CLOCK_TOLERANCE_SECONDS,
    DAY,
    MAX_DAYS,
    NAMESPACE,
    STEPS,
    ProjectAutonomy,
)
from growbridge.workflow.states import TaskState


@pytest.fixture
def people(world):
    people = People(world)
    people.design()  # alice's project
    return people


@pytest.fixture
def disabled():
    """The names of the disabled accounts."""
    return set()


@pytest.fixture
def make(world, people, disabled):
    """A new service over the same database, as a restart builds it."""
    return lambda: ProjectAutonomy(
        world.db,
        world.clock,
        people.access,
        lambda name: name not in disabled,
        lambda: world.control.recovery_number(),
    )


@pytest.fixture
def autonomy(world, make):
    world.svc.autonomy = make()
    return world.svc.autonomy


@pytest.fixture
def switched(world, people, autonomy):
    """Alice's project with the switch on for 14 days."""
    autonomy.switch(world.project_id, people.alice, 14)
    return autonomy


def events(world) -> list[dict]:
    return [dict(row) for row in world.db.query("SELECT * FROM autonomy_switches ORDER BY id")]


# --- on and off ----------------------------------------------------------------------------------


def test_a_project_starts_off_and_an_unknown_one_is_off(world, autonomy):
    assert not autonomy.is_on(world.project_id) and not autonomy.is_on("project-none")
    assert autonomy.status(world.project_id).state == "off"
    assert events(world) == []


def test_the_owner_switches_on_until_a_date_from_the_servers_clock(world, people, autonomy):
    now = world.clock.now()

    status = autonomy.switch(world.project_id, people.alice, 14)

    assert autonomy.is_on(world.project_id) and world.svc.autonomy_on(world.project_id)
    assert (status.state, status.switched_by, status.switched_at) == ("on", "alice", now)
    assert status.until == now + 14 * DAY and status.ended_at is None


def test_switching_off_keeps_who_had_it_on_and_who_ended_it(world, people, switched):
    world.clock.advance(100)

    status = switched.switch(world.project_id, people.alice, None)

    assert not switched.is_on(world.project_id)
    assert (status.state, status.switched_by, status.ended_by) == ("off", "alice", "alice")
    assert (status.end_reason, status.ended_at) == ("switched_off", world.clock.now())
    assert [row["action"] for row in events(world)] == ["on", "end"]


def test_switching_off_twice_adds_nothing(world, people, switched):
    switched.switch(world.project_id, people.alice, None)
    before = events(world)

    switched.switch(world.project_id, people.alice, None)

    assert events(world) == before


def test_switching_on_again_sets_a_new_date_and_keeps_the_old_row(world, people, switched):
    first = events(world)
    world.clock.advance(DAY)

    status = switched.switch(world.project_id, people.alice, 1)

    assert status.until == world.clock.now() + DAY
    assert events(world)[: len(first)] == first and len(events(world)) == 2
    world.clock.advance(DAY)
    assert not switched.is_on(world.project_id)  # not the longer date of the first row


@pytest.mark.parametrize("days", [0, -1, MAX_DAYS + 1])
def test_a_time_outside_the_limits_is_never_stored(world, people, autonomy, days):
    with pytest.raises(ValueError, match="days"):
        autonomy.switch(world.project_id, people.alice, days)
    assert events(world) == []


# --- who -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("days", [14, None])
def test_only_the_owner_may_switch(world, people, switched, days):
    before = events(world)
    model = Actor(kind="model", id="planner")
    refused = [(people.bob, "record_not_found"), (people.root, "not_owner")]
    for actor, reason in [*refused, (model, "model_no_controls")]:
        with pytest.raises(Denied) as caught:
            switched.switch(world.project_id, actor, days)
        assert caught.value.reason == reason
    assert events(world) == before


def test_a_project_nobody_owns_cannot_be_switched_on(world, people, autonomy):
    project_id = world.svc.create_project("legacy", Actor(kind="workflow", id="workflow"))
    with pytest.raises(Denied):
        autonomy.switch(project_id, people.alice, 14)
    assert not autonomy.is_on(project_id)


def test_a_new_owner_does_not_inherit_the_switch(world, people, switched):
    store = world.svc.store
    args = ("root", "handed over", world.clock.now(), lambda: None)
    store.set_project_owner(world.project_id, "bob", *args)

    assert not switched.is_on(world.project_id)
    switched.record_ends()
    assert events(world)[-1]["reason"] == "owner_changed"

    store.set_project_owner(world.project_id, "alice", *args)
    assert not switched.is_on(world.project_id)  # it does not come back with the first owner


def test_a_project_handed_away_and_back_between_two_ticks_stays_off(world, people, switched):
    world.clock.jump(-CLOCK_TOLERANCE_SECONDS / 2)  # the times alone would not show the order
    for owner in ("bob", "alice"):
        args = ("root", "handed over", world.clock.now(), lambda: None)
        world.svc.store.set_project_owner(world.project_id, owner, *args)

    assert not switched.is_on(world.project_id)
    switched.record_ends()
    assert events(world)[-1]["reason"] == "owner_changed"

    switched.switch(world.project_id, people.alice, 1)
    assert switched.is_on(world.project_id)


def test_a_disabled_account_ends_all_its_switches_and_no_other(world, people, switched, disabled):
    second = world.svc.create_project("second", people.alice)
    others = world.svc.create_project("not alice's", people.bob)
    switched.switch(second, people.alice, 14)
    switched.switch(others, people.bob, 14)
    disabled.add("alice")

    switched.record_ends()

    ended = {row["project_id"] for row in events(world) if row["reason"] == "account_disabled"}
    assert ended == {world.project_id, second}
    assert switched.is_on(others)


def test_the_switch_ends_with_the_account_that_switched_it_on(world, switched, disabled):
    disabled.add("alice")

    assert not switched.is_on(world.project_id)
    status = switched.status(world.project_id)
    assert (status.state, status.end_reason, status.ended_by) == ("off", "account_disabled", None)

    switched.record_ends()
    disabled.clear()
    assert not switched.is_on(world.project_id)
    assert events(world)[-1]["reason"] == "account_disabled"


# --- time ----------------------------------------------------------------------------------------


def test_it_ends_by_itself_at_its_date(world, switched):
    until = switched.status(world.project_id).until
    world.clock.advance(14 * DAY - 1)
    assert switched.is_on(world.project_id)

    world.clock.advance(1)

    assert not switched.is_on(world.project_id)
    status = switched.status(world.project_id)  # before the end is recorded
    assert (status.state, status.end_reason, status.ended_at) == ("off", "expired", until)


def test_the_end_is_recorded_once_and_a_clock_set_back_does_not_undo_it(world, switched, make):
    world.clock.advance(14 * DAY)
    switched.record_ends()
    switched.record_ends()
    assert [(row["action"], row["reason"]) for row in events(world)] == [
        ("on", ""),
        ("end", "expired"),
    ]

    world.clock.jump(-10 * DAY)

    assert not switched.is_on(world.project_id)
    assert not make().is_on(world.project_id)


def test_a_clock_set_back_ends_the_switch_instead_of_making_it_longer(world, people, switched):
    world.clock.advance(10 * DAY)
    switched.record_ends()  # as every tick: the last time seen
    world.clock.jump(-5 * DAY)

    assert not switched.is_on(world.project_id)
    switched.record_ends()
    assert events(world)[-1]["reason"] == "clock_changed"
    world.clock.advance(6 * DAY)
    assert not switched.is_on(world.project_id)

    switched.switch(world.project_id, people.alice, 1)  # a person may switch it on again
    assert switched.is_on(world.project_id)


def test_a_person_can_switch_on_right_after_the_clock_was_set_back(world, people, autonomy):
    world.clock.advance(DAY)
    autonomy.record_ends()
    world.clock.jump(-DAY / 2)

    autonomy.switch(world.project_id, people.alice, 1)

    assert autonomy.is_on(world.project_id)


def test_after_a_restart_a_time_before_the_switch_counts_as_a_changed_clock(world, switched, make):
    world.clock.jump(-DAY)

    again = make()

    assert not again.is_on(world.project_id)
    again.record_ends()
    world.clock.jump(2 * DAY)
    assert not again.is_on(world.project_id)


def test_a_small_correction_of_the_clock_changes_nothing(world, switched):
    world.clock.jump(-CLOCK_TOLERANCE_SECONDS / 2)
    switched.record_ends()

    assert switched.is_on(world.project_id) and len(events(world)) == 1


def test_an_unsynchronised_clock_means_no_and_records_no_end(world, switched):
    world.clock.synced = False
    world.clock.jump(20 * DAY)

    assert not switched.is_on(world.project_id)
    assert switched.status(world.project_id).state == "unsure"
    switched.record_ends()
    assert len(events(world)) == 1

    world.clock.jump(-20 * DAY)
    world.clock.synced = True
    assert switched.is_on(world.project_id)


def test_a_small_step_back_does_not_bring_back_a_switch_seen_past_its_date(world, people, switched):
    until = switched.status(world.project_id).until
    world.clock.advance(14 * DAY)
    assert not switched.is_on(world.project_id)  # read between two ticks: no end is stored yet

    world.clock.jump(-CLOCK_TOLERANCE_SECONDS / 2)

    assert not switched.is_on(world.project_id)
    switched.record_ends()
    status = switched.status(world.project_id)
    assert (status.end_reason, status.ended_at) == ("expired", until)
    switched.switch(world.project_id, people.alice, 1)  # and it can be switched on at once
    assert switched.is_on(world.project_id)


def test_a_small_step_back_while_an_end_cannot_be_stored_does_not_undo_it(world, switched):
    world.clock.advance(14 * DAY)
    held = sqlite3.connect(world.db.path, isolation_level=None)
    world.db.never_wait()
    held.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            switched.record_ends()
    finally:
        held.close()

    world.clock.jump(-CLOCK_TOLERANCE_SECONDS / 2)

    assert not switched.is_on(world.project_id)


# --- the recovery number -------------------------------------------------------------------------


def test_a_raised_recovery_number_ends_every_switch_at_once(world, people, switched, make):
    other = world.svc.create_project("another", people.alice)
    switched.switch(other, people.alice, 14)

    world.control.bump_recovery("restored from a backup")

    for service in (switched, make()):  # before any tick, also after a restart
        for project_id in (world.project_id, other):
            status = service.status(project_id)
            assert not service.is_on(project_id)
            assert (status.state, status.end_reason) == ("off", "recovery_changed")
            assert status.ended_by is None
    switched.record_ends()
    switched.record_ends()
    ends = [(row["project_id"], row["reason"]) for row in events(world) if row["action"] == "end"]
    assert sorted(ends) == sorted((p, "recovery_changed") for p in (world.project_id, other))


def test_after_a_raised_recovery_number_only_the_owner_brings_the_switch_back(
    world, people, switched
):
    world.control.bump_recovery("restored from a backup")

    switched.switch(world.project_id, people.alice, 1)

    assert switched.is_on(world.project_id)
    assert [row["reason"] for row in events(world)] == ["", "recovery_changed", ""]


def test_a_row_stored_before_the_numbers_were_kept_counts_as_off(world, people, make):
    world.db.migrate(NAMESPACE, STEPS[:2])  # the table of the first version
    now = world.clock.now()
    world.db.execute(
        "INSERT INTO autonomy_switches(project_id, action, actor, at, until)"
        " VALUES (?, 'on', 'alice', ?, ?)",
        (world.project_id, now, now + DAY),
    )

    service = make()

    assert not service.is_on(world.project_id)
    assert service.status(world.project_id).end_reason == "recovery_changed"


def test_an_unreadable_recovery_number_means_no_and_records_no_end(
    world, people, switched, monkeypatch, caplog
):
    def broken():
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(world.control, "recovery_number", broken)

    assert not switched.is_on(world.project_id)
    assert switched.status(world.project_id).state == "unsure"
    switched.record_ends()  # the tick's step does not fail
    switched.record_ends()
    assert len(events(world)) == 1
    assert caplog.text.count("recovery number cannot be read") == 1
    with pytest.raises(sqlite3.DatabaseError):  # nothing is stored without its number
        switched.switch(world.project_id, people.alice, 1)
    assert len(events(world)) == 1

    monkeypatch.undo()
    assert switched.is_on(world.project_id)


def test_switching_off_works_without_the_recovery_number(world, people, switched, monkeypatch):
    def broken():
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(world.control, "recovery_number", broken)

    status = switched.switch(world.project_id, people.alice, None)

    assert (status.state, status.end_reason) == ("off", "switched_off")


# --- in doubt ------------------------------------------------------------------------------------


def test_a_project_is_off_where_the_setting_is_off(world, people):
    assert world.svc.autonomy is None and not world.svc.autonomy_on(world.project_id)
    with pytest.raises(Denied) as caught:
        world.svc.require_autonomy(world.project_id)
    assert (caught.value.code, caught.value.reason) == ("state", "autonomy_off")
    assert caught.value.params == {"project_id": world.project_id}


def test_require_autonomy_passes_only_while_it_is_on(world, switched):
    world.svc.require_autonomy(world.project_id)
    world.clock.advance(14 * DAY)
    with pytest.raises(Denied):
        world.svc.require_autonomy(world.project_id)


def test_a_record_that_cannot_be_read_means_no(world, switched, monkeypatch, caplog):
    def broken(*_args):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(world.db, "one", broken)

    assert switched.is_on(world.project_id) is False
    assert "autonomy" in caplog.text


def test_a_stored_time_longer_than_the_limit_means_no(world, switched):
    far = world.clock.now() + 400 * DAY
    world.db.execute("UPDATE autonomy_switches SET until = ?", (far,))

    assert not switched.is_on(world.project_id)


def test_an_end_this_version_does_not_know_counts_as_unsure(world, people, switched):
    switched.switch(world.project_id, people.alice, None)
    world.db.execute("UPDATE autonomy_switches SET reason = 'from_later' WHERE action = 'end'")

    assert switched.status(world.project_id).state == "unsure"
    assert not switched.is_on(world.project_id)


def test_one_unreadable_row_does_not_keep_the_other_ends_from_being_recorded(
    world, people, switched, caplog
):
    broken = world.project_id
    world.db.execute("UPDATE autonomy_switches SET until = 'soon'")
    other = world.svc.create_project("another", people.alice)
    switched.switch(other, people.alice, 1)
    world.clock.advance(DAY)

    switched.record_ends()
    switched.record_ends()
    assert switched.status(broken).state == "unsure" and not switched.is_on(broken)

    assert (events(world)[-1]["project_id"], events(world)[-1]["action"]) == (other, "end")
    warned = [r.getMessage() for r in caplog.records if r.name == "growbridge.workflow.autonomy"]
    assert len(warned) == 1 and broken in warned[0]  # once, not on every tick


def test_nothing_is_switched_while_the_database_is_locked(world, people, switched):
    world.db.never_wait()
    held = sqlite3.connect(world.db.path, isolation_level=None)
    held.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError) as caught:
            switched.switch(world.project_id, people.alice, None)
        assert is_busy(caught.value)
        assert switched.is_on(world.project_id)  # reading goes on
    finally:
        held.close()
    switched.switch(world.project_id, people.alice, None)
    assert not switched.is_on(world.project_id)


# --- assembly ------------------------------------------------------------------------------------


def runtime_with(tmp_path, clock, **fields):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        auto_research=True,
        **fields,
    )
    return build_runtime(settings, lambda _: None, clock, channels={})


async def test_the_runtime_builds_the_switch_only_with_the_setting_on(tmp_path):
    clock = FakeClock()
    off = runtime_with(tmp_path / "off", clock, multi_user=True)
    on = runtime_with(tmp_path / "on", clock, multi_user=True, autonomy_enabled=True)
    try:
        assert off.workflow.autonomy is None
        tables = "SELECT name FROM sqlite_master WHERE name = 'autonomy_switches'"
        assert off.workflow.db.one(tables) is None  # the database stays as it was
        assert on.workflow.db.one(tables) is not None
        assert on.workflow.autonomy.notifies is False  # no channel is configured
    finally:
        await off.stop()
        await on.stop()


async def test_the_runtime_records_an_end_and_waits_for_a_locked_database(tmp_path):
    clock = FakeClock()
    runtime = runtime_with(tmp_path, clock, multi_user=True, autonomy_enabled=True)
    flow = runtime.workflow
    alice = Actor(kind="operator", id="alice", role="user", reauth_at=clock.now())
    runtime.operators.add("alice", "correct horse battery staple", "user")  # obviously fake
    project_id = flow.create_project("light series", alice)
    flow.autonomy.switch(project_id, alice, 1)
    assert flow.autonomy_on(project_id)
    clock.advance(DAY)
    held = sqlite3.connect(flow.db.path, isolation_level=None)
    held.execute("BEGIN IMMEDIATE")
    count = "SELECT COUNT(*) AS n FROM autonomy_switches"
    try:
        runtime._expire()  # the tick's step does not fail for the lock
        assert not flow.autonomy_on(project_id) and flow.db.one(count)["n"] == 1
        held.close()
        runtime._expire()
        assert flow.db.one(count)["n"] == 2
    finally:
        held.close()
        await runtime.stop()


async def test_a_restored_backup_that_lacks_the_end_does_not_switch_on_again(tmp_path):
    clock = FakeClock()
    alice = Actor(kind="operator", id="alice", role="user", reauth_at=clock.now())
    data, backup = tmp_path / "data", tmp_path / "backup"

    def build():
        return runtime_with(tmp_path, clock, multi_user=True, autonomy_enabled=True)

    runtime = build()
    runtime.operators.add("alice", "correct horse battery staple", "user")  # obviously fake
    project_id = runtime.workflow.create_project("light series", alice)
    runtime.workflow.autonomy.switch(project_id, alice, 14)
    await runtime.stop()
    shutil.copytree(data, backup)
    runtime = build()
    runtime.workflow.autonomy.switch(project_id, alice, None)
    await runtime.stop()
    shutil.rmtree(data)
    shutil.copytree(backup, data)

    runtime = build()  # as ``growbridge recovery bump`` does
    await runtime.bump_recovery("restored from a backup")
    await runtime.stop()

    runtime = build()
    try:  # no tick has run
        status = runtime.workflow.autonomy.status(project_id)
        assert not runtime.workflow.autonomy_on(project_id)
        assert (status.state, status.end_reason) == ("off", "recovery_changed")
        runtime.workflow.autonomy.switch(project_id, alice, 1)
        assert runtime.workflow.autonomy_on(project_id)
    finally:
        await runtime.stop()


async def test_an_error_in_the_task_deadlines_does_not_hold_up_the_ends(tmp_path, monkeypatch):
    clock = FakeClock()
    runtime = runtime_with(tmp_path, clock, multi_user=True, autonomy_enabled=True)
    flow = runtime.workflow
    alice = Actor(kind="operator", id="alice", role="user", reauth_at=clock.now())
    runtime.operators.add("alice", "correct horse battery staple", "user")  # obviously fake
    project_id = flow.create_project("light series", alice)
    flow.autonomy.switch(project_id, alice, 1)
    clock.advance(DAY)

    def broken(_runtime):
        raise RuntimeError("the task board failed")

    monkeypatch.setattr("growbridge.runtime.expire_tasks", broken)
    try:
        with pytest.raises(RuntimeError):  # the tick reports it as a failing step
            runtime._expire()
        last = flow.db.one("SELECT * FROM autonomy_switches ORDER BY id DESC LIMIT 1")
        assert (last["action"], last["reason"]) == ("end", "expired")
    finally:
        await runtime.stop()


async def test_an_error_in_the_switch_does_not_hold_up_the_task_deadlines(tmp_path, monkeypatch):
    clock = FakeClock()
    runtime = runtime_with(tmp_path, clock, multi_user=True, autonomy_enabled=True)

    def broken():
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(runtime.workflow.autonomy, "record_ends", broken)
    task = runtime.tasks.create(make_task("auditor", deadline=clock.now() + 60))
    clock.advance(61)
    try:
        with pytest.raises(sqlite3.DatabaseError):  # the tick reports it as a failing step
            runtime._expire()
        assert runtime.tasks.get(task.id).state is TaskState.NEEDS_ATTENTION
    finally:
        await runtime.stop()
