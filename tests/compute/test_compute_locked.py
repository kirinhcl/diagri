"""The compute service while another program holds the compute database's write lock: nothing waits
on the event loop, what the backend answered is recorded once after the lock, and nothing remote is
submitted twice or deleted before its result is recorded."""

import asyncio
import sqlite3

import pytest
from compute_support import GOOD_PARAMS, INPUTS

from growbridge.archive.db import Database, is_busy
from growbridge.ports import Denied

WAIT = 10.0  # fails instead of hanging
CALLS = ("submit", "find_by_name", "status", "fetch", "cancel", "cleanup_by_name")


class Connection:
    """The database's connection, noting how long each statement that met a lock was to wait."""

    def __init__(self, real):
        self._real, self.waits = real, []

    def execute(self, sql, params=()):
        try:
            return self._real.execute(sql, params)
        except sqlite3.OperationalError as error:
            if is_busy(error):
                self.waits.append(self._real.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture(autouse=True)
def waits(env):
    """The database as the started runtime sets it up; no statement may wait for a lock."""
    env.db.never_wait(env.clock.monotonic)
    env.db.connection = Connection(env.db.connection)
    yield env.db.connection.waits
    assert set(env.db.connection.waits) <= {0}


@pytest.fixture
def lock(env):
    """``lock()`` takes the write lock as another program would; ``lock.free()`` releases it."""
    held = []

    def take():
        if not held:
            held.append(sqlite3.connect(env.db.path, isolation_level=None))
            held[0].execute("BEGIN IMMEDIATE")

    def free():
        for connection in held:
            connection.close()  # rolls back
        held.clear()

    take.free = free
    yield take
    free()


class Calls(list):
    """Which backend calls were made, in order. ``then[name]`` runs once, right after the backend
    answered the next call of that name, whether it accepted or raised."""

    def __init__(self):
        super().__init__()
        self.then = {}


@pytest.fixture
def calls(env, monkeypatch):
    made = Calls()

    def noted(name, real):
        async def call(*args, **kwargs):
            made.append(name)
            try:
                return await real(*args, **kwargs)
            finally:
                made.then.pop(name, lambda: None)()

        return call

    for name in CALLS:
        monkeypatch.setattr(env.backend, name, noted(name, getattr(env.backend, name)))
    return made


def submitting(env, service=None):
    return (service or env.service).submit_compute_job(
        "t1", "alice", "segment", GOOD_PARAMS, INPUTS
    )


def fetching(env, attempt):
    return env.service.fetch_compute_artifacts(attempt.id, "alice", env.tmp / attempt.id)


def rows(env):
    return [dict(row) for row in env.db.query("SELECT * FROM compute_attempts ORDER BY rowid")]


async def met(env, work):
    """``work`` as a task that has met the lock and lets the event loop run on."""
    task = asyncio.create_task(work)
    async with asyncio.timeout(WAIT):
        while env.db.locked_since is None:
            assert not task.done(), task
            await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()
    return task


async def after(lock, task):
    lock.free()
    return await asyncio.wait_for(task, WAIT)


async def finished(env, ok=True):
    attempt = await submitting(env)
    env.backend.set_usage(cpu=2.0, storage=1.0)
    env.backend.finish(attempt.remote_job_id, ok=ok)
    await env.service.get_compute_job(attempt.id, "alice")
    return attempt


# -- submit -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "phase", "code", "reserved", "jobs"),
    [
        (None, "queued", "", 10.0, 1),
        ("fail_submit", "failed", "submit_rejected", 0.0, 0),
        ("lose_receipt", "reconcile", "submit_failed", 10.0, 1),
    ],
)
async def test_the_answer_to_a_submit_is_recorded_once_after_the_lock(
    env, lock, calls, answer, phase, code, reserved, jobs
):
    if answer is not None:
        setattr(env.backend, answer, True)
    calls.then["submit"] = lock

    task = await met(env, submitting(env))
    env.clock.advance(600)  # old enough for the recovery tick, which leaves it alone
    await env.service.tick()
    assert rows(env)[0]["phase"] == "prepared" and calls == ["submit"]
    attempt = await after(lock, task)

    [row] = rows(env)
    assert (attempt.id, attempt.phase) == (row["id"], phase)
    assert (row["error_code"], row["reserved_cpu"], row["used_cpu"]) == (code, reserved, 0.0)
    assert calls == ["submit"] and len(env.backend.jobs) == jobs


async def test_nothing_is_submitted_when_the_reservation_meets_the_lock(env, lock, calls):
    before = env.service.overview()
    lock()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await submitting(env)

    assert calls == [] and rows(env) == [] and env.service.overview() == before
    lock.free()
    assert (await submitting(env)).phase == "queued"


@pytest.mark.parametrize("free_in_time", [True, False])
async def test_a_stop_while_the_answer_waits_neither_loses_nor_repeats_the_job(
    env, lock, calls, caplog, free_in_time
):
    calls.then["submit"] = lock
    task = await met(env, submitting(env))
    [row] = rows(env)
    if free_in_time:
        lock.free()

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    lock.free()
    if free_in_time:  # stored by the last try
        assert rows(env)[0]["phase"] == "queued" and "is lost" not in caplog.text
        return
    assert row["id"] in caplog.text and "is lost" in caplog.text
    restarted = await env.build()
    with pytest.raises(Denied) as info:  # the job may exist: the same work is not sent again
        await submitting(env, restarted)
    assert info.value.reason == "attempt_unresolved"
    env.clock.advance(600)
    await restarted.tick()

    [row] = rows(env)
    [job] = env.backend.jobs.values()
    assert (row["phase"], row["remote_job_id"], row["reserved_cpu"]) == ("queued", job.job_id, 10.0)
    assert calls.count("submit") == 1


@pytest.mark.parametrize("last", ["submit", "cancel"])
@pytest.mark.parametrize("ended_by", ["submitter", "operator"])
async def test_a_submit_that_answers_after_its_attempt_ended_is_cleared_up_after_the_lock(
    env, lock, calls, ended_by, last
):
    env.backend.hold("submit")
    task = asyncio.create_task(submitting(env))
    await asyncio.wait_for(env.backend.entered["submit"].wait(), WAIT)
    [row] = rows(env)
    if ended_by == "submitter":
        await env.service.cancel(row["id"], "alice")
    else:
        await env.service.settle_attempt(row["id"], "carol", "not needed")
    assert len(env.service.overview()["stuck"]) == 1
    charged = rows(env)[0]["used_cpu"]
    calls.then[last] = lock

    env.backend.release("submit")
    async with asyncio.timeout(WAIT):
        while env.db.locked_since is None:
            await asyncio.sleep(0)
    assert not task.done() and len(env.service.overview()["stuck"]) == 1
    await after(lock, task)

    [row] = rows(env)
    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    assert row["used_cpu"] == charged and row["remote_job_id"] == "job-1"
    expected = ("cancelled", "late_cancelled")
    if ended_by == "operator":
        expected = ("failed", "settled_by_operator")
    assert (row["phase"], row["error_code"]) == expected
    assert env.service.overview()["stuck"] == []


# -- query and the recovery tick ----------------------------------------------------------------


@pytest.mark.parametrize("ask", ["get_compute_job", "cancel"])
async def test_the_look_before_a_remote_step_never_waits_by_itself(env, lock, calls, ask):
    """Also on a connection that waits for locks, as every one does until the start is over."""
    attempt = await submitting(env)
    waiting = Database(env.db.path)
    assert waiting.one("PRAGMA busy_timeout")[0] > 0
    waiting.connection = Connection(waiting.connection)
    env.service.db = waiting
    lock()

    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await getattr(env.service, ask)(attempt.id, "alice")
    finally:
        env.service.db = env.db
        waiting.close()

    assert waiting.connection.waits == [0] and calls == ["submit"]


async def test_a_query_does_not_reach_the_backend_during_the_lock(env, lock, calls):
    attempt = await submitting(env)
    lock()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await env.service.get_compute_job(attempt.id, "alice")

    assert calls == ["submit"]
    lock.free()
    assert (await env.service.get_compute_job(attempt.id, "alice")).phase == "queued"


async def test_the_recovery_tick_waits_for_the_lock_without_a_failure(env, lock, calls):
    attempt = await submitting(env)
    env.backend.finish(attempt.remote_job_id)
    env.clock.advance(120)
    lock()

    for _ in range(3):
        await env.service.tick()
        env.clock.advance(1)
    assert calls == ["submit"] and env.db.locked_since is not None

    lock.free()
    await env.service.tick()  # the next one, not a minute later
    assert calls == ["submit", "status"] and rows(env)[0]["phase"] == "fetching"


@pytest.mark.parametrize("listed", [True, False])
async def test_a_lock_in_the_middle_of_the_recovery_tick_stops_it(env, lock, calls, listed):
    for _ in range(2):
        attempt = await submitting(env)
        env.backend.finish(attempt.remote_job_id)
    if not listed:
        env.backend.forget_jobs()
    env.clock.advance(120)
    before = rows(env)
    calls.clear()
    calls.then["status"] = lock

    await env.service.tick()

    assert calls == ["status"] and rows(env) == before
    lock.free()
    env.clock.advance(1)
    await env.service.tick()
    assert calls == ["status"] * 3
    for row in rows(env):
        found = (row["phase"], row["error_code"])
        assert found == (("fetching", "") if listed else ("queued", "outcome_unknown"))


async def test_with_nothing_due_the_tick_does_not_ask_for_the_lock(env, lock):
    lock()
    await env.service.tick()
    assert env.db.locked_since is None


# -- fetch --------------------------------------------------------------------------------------


async def test_the_files_on_the_cluster_stay_until_the_result_is_recorded(env, lock, calls):
    attempt = await finished(env)
    calls.then["fetch"] = lock

    task = await met(env, fetching(env, attempt))
    assert env.backend.cleaned_names == [] and rows(env)[0]["phase"] == "fetching"
    with pytest.raises(Denied) as info:
        await fetching(env, attempt)
    assert info.value.reason == "attempt_fetch_running"
    files = await after(lock, task)

    [row] = rows(env)
    assert (row["phase"], row["error"], row["used_cpu"]) == ("done", "", 2.0)
    assert list(files) == ["result.csv"] and env.backend.cleaned_names == [attempt.job_name]
    assert calls.count("fetch") == 1


async def test_a_stop_before_the_result_is_recorded_leaves_it_to_be_fetched_again(env, lock, calls):
    attempt = await finished(env)
    calls.then["fetch"] = lock
    task = await met(env, fetching(env, attempt))

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    lock.free()

    assert task.cancelled() and env.backend.cleaned_names == []
    await fetching(env, attempt)
    assert rows(env)[0]["phase"] == "done"


async def test_no_fetch_starts_during_the_lock(env, lock, calls):
    attempt = await finished(env)
    lock()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await fetching(env, attempt)

    assert "fetch" not in calls
    lock.free()
    await fetching(env, attempt)
    assert rows(env)[0]["phase"] == "done"


async def test_a_cleanup_that_worked_is_recorded_after_the_lock(env, lock, calls):
    attempt = await finished(env)
    calls.then["cleanup_by_name"] = lock

    task = await met(env, fetching(env, attempt))
    assert rows(env)[0]["error_code"] == "cleanup_failed"  # listed, should the process end here
    await after(lock, task)

    assert (rows(env)[0]["phase"], rows(env)[0]["error_code"]) == ("done", "")
    assert env.backend.cleaned_names == [attempt.job_name]


async def test_outputs_that_are_refused_are_recorded_after_the_lock(env, lock, calls):
    attempt = await finished(env)
    env.backend.wrong_checksums = True
    calls.then["fetch"] = lock

    task = await met(env, fetching(env, attempt))
    lock.free()
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        await asyncio.wait_for(task, WAIT)

    assert (rows(env)[0]["phase"], env.backend.cleaned_names) == ("needs_review", [])


# -- cancel and the operator's settlement -------------------------------------------------------


async def test_nothing_is_cancelled_when_the_lock_is_there_first(env, lock, calls):
    attempt = await submitting(env)
    lock()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await env.service.cancel(attempt.id, "alice")

    assert calls == ["submit"] and rows(env)[0]["phase"] == "queued"


@pytest.mark.parametrize("listed", [True, False])
async def test_a_cancel_is_settled_once_after_the_lock(env, lock, calls, listed):
    attempt = await submitting(env)
    calls.then["status"] = lock
    if not listed:
        env.backend.forget_jobs()

    task = await met(env, env.service.cancel(attempt.id, "alice"))
    assert rows(env)[0]["reserved_cpu"] == 10.0
    await after(lock, task)

    [row] = rows(env)
    expected = ("cancelled", 0.0, "") if listed else ("failed", 10.0, "cancel_unknown")
    assert (row["phase"], row["used_cpu"], row["error_code"]) == expected
    assert row["reserved_cpu"] == 0.0 and calls.count("cancel") == 1


async def test_a_cancel_that_found_no_job_does_not_wait_with_an_old_answer(env, lock, calls):
    """Waiting here could overwrite a submit that was answered meanwhile."""
    env.backend.hold("submit")
    task = asyncio.create_task(submitting(env))
    await asyncio.wait_for(env.backend.entered["submit"].wait(), WAIT)
    [row] = rows(env)
    calls.then["find_by_name"] = lock

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await env.service.cancel(row["id"], "alice")

    lock.free()
    env.backend.release("submit")
    assert (await asyncio.wait_for(task, WAIT)).phase == "queued"


async def test_a_settlement_begins_only_when_it_can_be_recorded(env, lock, calls):
    attempt = await submitting(env)
    before = rows(env)
    lock()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        await env.service.settle_attempt(attempt.id, "carol", "gone")

    assert calls == ["submit"] and rows(env) == before


async def test_a_settlement_whose_end_is_not_recorded_stays_listed_and_is_repeated(
    env, lock, calls
):
    attempt = await submitting(env)
    calls.then["cleanup_by_name"] = lock

    first = await env.service.settle_attempt(attempt.id, "carol", "gone")

    assert (first.phase, first.used_cpu, first.settled_by) == ("failed", 10.0, "carol")
    assert first.error_code == "cancel_failed" and "not confirmed" in first.error
    [stuck] = env.service.overview()["stuck"]
    assert stuck["attempt_id"] == attempt.id
    lock.free()
    calls.then["cleanup_by_name"] = lock  # the second one too
    again = await env.service.settle_attempt(attempt.id, "carol", "once more")
    assert again.error_code == "cancel_failed" and again.used_cpu == 10.0
    lock.free()

    last = await env.service.settle_attempt(attempt.id, "carol", "at last")

    assert (last.error_code, last.used_cpu) == ("settled_by_operator", 10.0)
    assert env.service.overview()["stuck"] == []


async def test_a_budget_and_a_balance_fail_at_once(env, lock):
    before = env.service.overview()
    lock()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        env.service.set_task_budget("t1", 1.0, 1.0)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        env.service.record_balance(5.0, "carol")
    assert env.service.overview() == before
