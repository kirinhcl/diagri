"""What an attempt leaves on the cluster stays listed until it is known to be gone, also when a
settlement is cut off or a submit answers after its attempt has ended."""

import asyncio

import pytest
from compute_support import GOOD_PARAMS, INPUTS, MEMBERS, TEMPLATE

from growbridge.compute.backend import BackendError
from growbridge.compute.phases import (
    POLL_AFTER_SECONDS,
    STUCK_AFTER_SECONDS,
    TICK_EVERY_SECONDS,
)
from growbridge.compute.service import ComputeService
from growbridge.ports import Denied

WAIT = 5.0  # fails instead of hanging when a call never arrives
CHARGE = ("used_cpu", "used_storage", "reserved_cpu", "reserved_storage", "settled_at")


async def submit(env):
    return await env.service.submit_compute_job("t1", "alice", "segment", GOOD_PARAMS, INPUTS)


async def polled(env, ok=True):
    attempt = await submit(env)
    env.backend.finish(attempt.remote_job_id, ok=ok)
    await env.service.get_compute_job(attempt.id, "alice")
    return attempt


async def held(env, operation, call):
    env.backend.hold(operation)
    task = asyncio.create_task(call)
    await asyncio.wait_for(env.backend.entered[operation].wait(), WAIT)
    return task


async def cut_off(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def in_flight(env):
    """A submit the cluster has not answered yet, and the id of its attempt."""
    task = await held(env, "submit", submit(env))
    return task, env.db.one("SELECT id FROM compute_attempts")["id"]


async def answer(env, task):
    env.backend.release("submit")
    await task


async def refused(*_):
    raise BackendError("scheduler unreachable")


def settle(env, attempt_id, reason="gone"):
    return env.service.settle_attempt(attempt_id, "carol", reason)


def row(env, attempt_id):
    return dict(env.db.one("SELECT * FROM compute_attempts WHERE id = ?", (attempt_id,)))


def stuck(env):
    return {s["attempt_id"]: s for s in env.service.overview()["stuck"]}


# --- a settlement that is cut off half way ------------------------------------------------------


@pytest.mark.parametrize("operation", ["cancel", "cleanup_by_name"])
async def test_a_settlement_cut_off_half_way_stays_listed_and_can_be_finished(env, operation):
    attempt = await submit(env)
    await cut_off(await held(env, operation, settle(env, attempt.id)))

    before = row(env, attempt.id)
    assert (before["phase"], before["error_code"]) == ("failed", "cancel_failed")
    assert before["used_cpu"] == 10.0 and before["settled_by"] == "carol"
    assert stuck(env)[attempt.id]["error_code"] == "cancel_failed"

    env.service = ComputeService(env.db, env.clock, env.backend, [TEMPLATE], MEMBERS, 100.0, 100.0)
    env.clock.advance(60)
    after = await settle(env, attempt.id, "finish it")

    assert after.error_code == "settled_by_operator" and stuck(env) == {}
    assert env.backend.jobs[attempt.remote_job_id].state == "cancelled"
    assert env.backend.cleaned_names == [attempt.job_name]
    assert {k: row(env, attempt.id)[k] for k in CHARGE} == {k: before[k] for k in CHARGE}


async def test_a_settled_fetch_whose_cleanup_is_cut_off_stays_listed(env):
    attempt = await polled(env)
    await cut_off(await held(env, "cleanup_by_name", settle(env, attempt.id)))
    assert stuck(env)[attempt.id]["error_code"] == "cleanup_failed"

    await settle(env, attempt.id, "finish it")
    assert stuck(env) == {} and env.backend.cancelled == []  # the job had ended


async def test_a_second_cleanup_that_is_cut_off_stays_listed(env):
    attempt = await submit(env)
    env.backend.fail_cleanup = True
    await settle(env, attempt.id)
    env.backend.fail_cleanup = False
    await cut_off(await held(env, "cleanup_by_name", settle(env, attempt.id, "again")))
    assert stuck(env)[attempt.id]["error_code"] == "cleanup_failed"


# --- a submit that answers after its attempt has ended ------------------------------------------


async def test_settling_during_a_submit_stops_the_late_job_and_removes_its_directory(env):
    task, attempt_id = await in_flight(env)
    await settle(env, attempt_id)
    listed = stuck(env)[attempt_id]  # until the submit has answered, something may still arrive
    assert listed["error_code"] == "cancel_failed" and "may still run" in listed["reason"]

    env.backend.cleaned_names.clear()
    await answer(env, task)

    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    assert env.backend.cleaned_names == [f"gb-{attempt_id}"]
    stored = row(env, attempt_id)
    assert (stored["phase"], stored["error_code"]) == ("failed", "settled_by_operator")
    assert stored["used_cpu"] == 10.0 and stuck(env) == {}


async def test_a_late_job_does_not_hide_a_directory_that_was_not_removed(env):
    task, attempt_id = await in_flight(env)
    env.backend.fail_cleanup = True
    await settle(env, attempt_id)
    await answer(env, task)
    assert stuck(env)[attempt_id]["error_code"] == "cleanup_failed"

    env.backend.fail_cleanup = False
    await settle(env, attempt_id, "again")
    assert stuck(env) == {}


async def test_a_late_job_that_cannot_be_stopped_is_cancelled_by_the_next_cleanup(env):
    task, attempt_id = await in_flight(env)
    await settle(env, attempt_id)
    original, env.backend.cancel = env.backend.cancel, refused
    await answer(env, task)
    assert stuck(env)[attempt_id]["error_code"] == "cancel_failed"

    env.backend.cancel = original
    await settle(env, attempt_id, "again")
    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    assert stuck(env) == {}


@pytest.mark.parametrize("end", ["settle", "cancel"])
async def test_a_late_submit_whose_job_is_not_listed_leaves_a_note(env, end):
    task, attempt_id = await in_flight(env)
    await (settle(env, attempt_id) if end == "settle" else env.service.cancel(attempt_id, "alice"))
    env.backend.lose_receipt = True
    original = env.backend.find_by_name

    async def unlisted(job_name):
        return None

    env.backend.find_by_name = unlisted
    env.backend.cleaned_names.clear()
    await answer(env, task)

    listed = stuck(env)[attempt_id]
    assert listed["phase"] == "failed" and "may still run" in listed["reason"]
    assert listed["error_code"] == ("cancel_failed" if end == "settle" else "cancel_unknown")
    assert env.backend.cleaned_names == []  # nothing is deleted under a job that may run

    env.backend.find_by_name = original  # listed after all: the operator's clean-up stops it
    await settle(env, attempt_id, "again")
    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    assert env.backend.cleaned_names == [f"gb-{attempt_id}"] and stuck(env) == {}
    assert row(env, attempt_id)["used_cpu"] == 10.0


async def test_cancelling_during_a_submit_is_listed_until_the_submit_answers(env):
    task, attempt_id = await in_flight(env)
    await env.service.cancel(attempt_id, "alice")
    assert stuck(env)[attempt_id]["error_code"] == "cancel_unknown"  # kept if the process dies

    await answer(env, task)
    stored = row(env, attempt_id)
    assert (stored["phase"], stored["error_code"]) == ("cancelled", "late_cancelled")
    assert env.backend.cleaned_names == []  # only an operator deletes what nobody fetched


async def test_a_job_the_submitters_cancel_could_not_stop_is_listed(env):
    task, attempt_id = await in_flight(env)
    await env.service.cancel(attempt_id, "alice")
    original, env.backend.cancel = env.backend.cancel, refused
    await answer(env, task)
    assert stuck(env)[attempt_id]["error_code"] == "orphan_not_cancelled"

    env.backend.cancel = original
    await settle(env, attempt_id)
    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    assert stuck(env) == {}


async def end_a_visible_job_during_its_submit(env, end):
    """The job is already listed when its attempt ends, and stopped then; only its receipt is
    still on the way. A second cancel of it is refused."""
    original_submit, reached, go = env.backend.submit, asyncio.Event(), asyncio.Event()

    async def slow_receipt(*args):
        job_id = await original_submit(*args)
        reached.set()
        await go.wait()
        return job_id

    env.backend.submit = slow_receipt
    task = asyncio.create_task(submit(env))
    await asyncio.wait_for(reached.wait(), WAIT)
    attempt_id = env.db.one("SELECT id FROM compute_attempts")["id"]
    await (settle(env, attempt_id) if end == "settle" else env.service.cancel(attempt_id, "alice"))
    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    env.backend.cancel = refused
    return attempt_id, task, go


@pytest.mark.parametrize("end", ["settle", "cancel"])
async def test_a_second_cancel_refused_for_a_stopped_job_is_not_a_failure(env, end):
    attempt_id, task, go = await end_a_visible_job_during_its_submit(env, end)
    go.set()
    await task
    assert row(env, attempt_id)["phase"] == ("failed" if end == "settle" else "cancelled")
    assert stuck(env) == {}


async def test_a_stopped_job_that_has_left_the_listing_is_not_a_failure(env):
    attempt_id, task, go = await end_a_visible_job_during_its_submit(env, "cancel")
    env.backend.forget_jobs()
    go.set()
    await task
    assert row(env, attempt_id)["phase"] == "cancelled" and stuck(env) == {}


async def test_a_late_job_whose_cancel_fails_and_that_is_not_listed_may_still_run(env):
    task, attempt_id = await in_flight(env)
    await env.service.cancel(attempt_id, "alice")

    async def refused_and_unlisted(job_id):
        env.backend.forget_jobs()
        raise BackendError("scheduler unreachable")

    env.backend.cancel = refused_and_unlisted
    await answer(env, task)
    listed = stuck(env)[attempt_id]
    assert listed["error_code"] == "cancel_unknown"
    assert "may still run" in listed["reason"] and "scheduler unreachable" in listed["reason"]


@pytest.mark.parametrize("end", ["settle", "cancel"])
async def test_a_submit_refused_after_its_attempt_ended_leaves_nothing_to_stop(env, end):
    task, attempt_id = await in_flight(env)
    await (settle(env, attempt_id) if end == "settle" else env.service.cancel(attempt_id, "alice"))
    env.backend.fail_submit = True
    await answer(env, task)

    stored = row(env, attempt_id)
    expected = {
        "settle": ("failed", "settled_by_operator"),
        "cancel": ("cancelled", "cancelled_no_job"),
    }
    assert (stored["phase"], stored["error_code"]) == expected[end]
    assert stuck(env) == {}


async def cancel_that_looks_too_early(env, task, attempt_id):
    """The submit is answered while the cancel looks for its job, which it does not find."""
    env.backend.hold("find_by_name")
    original = env.backend.find_by_name

    async def looked_too_early(job_name):
        await original(job_name)
        return None

    env.backend.find_by_name = looked_too_early
    cancel = asyncio.create_task(env.service.cancel(attempt_id, "alice"))
    await asyncio.wait_for(env.backend.entered["find_by_name"].wait(), WAIT)
    await answer(env, task)
    env.backend.release("find_by_name")
    await cancel


async def test_a_job_adopted_while_the_cancel_looks_it_up_is_cancelled(env):
    task, attempt_id = await in_flight(env)
    await cancel_that_looks_too_early(env, task, attempt_id)
    assert [job.state for job in env.backend.jobs.values()] == ["cancelled"]
    assert row(env, attempt_id)["phase"] == "cancelled"


async def test_a_receipt_lost_while_the_cancel_looks_for_the_job_leaves_a_note(env):
    task, attempt_id = await in_flight(env)
    env.backend.lose_receipt = True
    await cancel_that_looks_too_early(env, task, attempt_id)
    listed = stuck(env)[attempt_id]
    assert listed["error_code"] == "cancel_unknown" and "may still run" in listed["reason"]


async def test_a_cancelled_job_whose_state_is_unknown_can_be_cleaned_up_by_the_operator(env):
    attempt = await submit(env)
    env.backend.forget_jobs()
    await env.service.cancel(attempt.id, "alice")
    assert stuck(env)[attempt.id]["error_code"] == "cancel_unknown"

    await settle(env, attempt.id)
    assert env.backend.cleaned_names == [attempt.job_name] and stuck(env) == {}


# --- the error text -----------------------------------------------------------------------------


async def test_the_cancels_own_error_is_kept_when_the_job_is_not_listed(env):
    attempt = await submit(env)
    env.backend.forget_jobs()
    env.backend.cancel = refused
    settled = await settle(env, attempt.id)
    assert settled.error_code == "settled_by_operator"
    assert "scheduler unreachable" in settled.error and "not listed" in settled.error


async def test_after_a_cleanup_that_worked_the_text_no_longer_says_it_failed(env):
    attempt = await submit(env)
    env.backend.fail_cleanup = True
    failed = await settle(env, attempt.id, "gone")
    assert "cleanup failed" in failed.error

    env.backend.fail_cleanup = False
    after = await settle(env, attempt.id, "try again")

    assert "fail" not in after.error and "not confirmed" not in after.error
    assert "gone" in after.error and "try again" in after.error


async def test_the_text_does_not_grow_with_every_attempt_to_clean_up(env):
    attempt = await submit(env)
    env.backend.fail_cleanup = True
    lengths = [len((await settle(env, attempt.id, "x" * 500)).error) for _ in range(12)]
    assert lengths[1:] == [lengths[1]] * 11 and lengths[1] < 2500


# --- since when a job has been missing ----------------------------------------------------------


async def test_a_missing_job_is_listed_since_it_was_first_not_found(env):
    attempt = await submit(env)
    env.clock.advance(3 * STUCK_AFTER_SECONDS)
    await env.service.tick()  # still listed
    env.backend.forget_jobs()
    env.clock.advance(POLL_AFTER_SECONDS + TICK_EVERY_SECONDS)
    await env.service.tick()
    missing_since = env.clock.now()

    for _ in range(3):
        listed = stuck(env)[attempt.id]
        assert (listed["error_code"], listed["error_params"]) == ("outcome_unknown", {})
        assert listed["since"] == missing_since
        env.clock.advance(POLL_AFTER_SECONDS + TICK_EVERY_SECONDS)
        await env.service.tick()


async def test_a_job_that_goes_missing_again_is_counted_from_then(env):
    attempt = await submit(env)
    jobs = dict(env.backend.jobs)
    for present in (False, True, False):
        env.backend.jobs = dict(jobs) if present else {}
        env.clock.advance(POLL_AFTER_SECONDS + TICK_EVERY_SECONDS)
        await env.service.tick()
    assert stuck(env)[attempt.id]["since"] == env.clock.now()


async def test_a_failed_poll_in_between_does_not_reset_since_when_a_job_is_missing(env):
    attempt = await submit(env)
    env.backend.forget_jobs()
    env.clock.advance(POLL_AFTER_SECONDS + TICK_EVERY_SECONDS)
    await env.service.tick()
    missing_since, original = env.clock.now(), env.backend.status

    for status, code in ((refused, "backend_error"), (original, "outcome_unknown")):
        env.backend.status = status
        env.clock.advance(POLL_AFTER_SECONDS + TICK_EVERY_SECONDS)
        await env.service.tick()
        listed = stuck(env)[attempt.id]
        assert (listed["error_code"], listed["error_params"]) == (code, {})
        assert listed["since"] == missing_since


# --- a failed job whose files nobody fetches ----------------------------------------------------


async def test_an_old_cancel_with_an_unknown_result_is_cancelled_before_its_files_go(env):
    attempt = await submit(env)
    env.service._update(  # as a version before error codes wrote it
        attempt.id,
        phase="failed",
        error="cancel requested; the remote state is unknown (BackendError: gone)",
        settled_at=env.clock.now(),
    )
    await settle(env, attempt.id)
    assert env.backend.cancelled == [attempt.remote_job_id]
    assert env.backend.cleaned_names == [attempt.job_name]


async def test_the_directory_of_a_failed_job_nobody_fetches_is_listed_after_an_hour(env):
    env.backend.set_usage(cpu=2.0, storage=1.0)
    attempt = await polled(env, ok=False)
    env.clock.advance(STUCK_AFTER_SECONDS)
    assert stuck(env) == {}
    env.clock.advance(1)
    listed = stuck(env)[attempt.id]
    assert (listed["phase"], listed["reason_code"]) == ("failed", "not_fetched")

    after = await settle(env, attempt.id, "not needed")

    assert (after.phase, after.error_code) == ("failed", "settled_by_operator")
    assert after.used_cpu == 2.0  # already charged: not again
    assert env.backend.cleaned_names == [attempt.job_name] and env.backend.cancelled == []
    assert stuck(env) == {}


async def test_a_failed_job_whose_files_were_fetched_or_that_never_ran_is_not_listed(env):
    fetched = await polled(env, ok=False)
    await env.service.fetch_compute_artifacts(fetched.id, "alice", env.tmp / "out")
    env.backend.fail_submit = True
    rejected = await submit(env)
    env.clock.advance(STUCK_AFTER_SECONDS + 1)

    assert stuck(env) == {}
    for attempt in (fetched, rejected):
        with pytest.raises(Denied) as info:
            await settle(env, attempt.id)
        assert info.value.reason == "attempt_already_final"
