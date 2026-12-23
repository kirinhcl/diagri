"""A job the cluster does not list is not a failed job: its attempt stays open, its reservation
stays held and its files stay where they are until a listing or an operator decides."""

import asyncio

import pytest
from compute_support import GOOD_PARAMS, INPUTS

from growbridge.compute.backend import BackendError
from growbridge.compute.phases import (
    POLL_AFTER_SECONDS,
    RECONCILE_AFTER_SECONDS,
    TICK_BATCH,
    TICK_EVERY_SECONDS,
)
from growbridge.ports import Denied


async def submit(env, params=None):
    return await env.service.submit_compute_job(
        "t1", "alice", "segment", params or GOOD_PARAMS, INPUTS
    )


async def lost(env, params=None):
    """An attempt whose submit receipt was lost and whose job no listing shows."""
    env.backend.lose_receipt = True
    attempt = await submit(env, params)
    env.backend.lose_receipt = False
    env.backend.forget_jobs()
    return attempt


def row(env, attempt_id):
    return dict(env.db.one("SELECT * FROM compute_attempts WHERE id = ?", (attempt_id,)))


def assert_still_open(env, attempt_id, phase, code):
    stored = row(env, attempt_id)
    assert (stored["phase"], stored["error_code"]) == (phase, code)
    assert (stored["reserved_cpu"], stored["reserved_storage"]) == (10.0, 5.0)
    assert (stored["used_cpu"], stored["used_storage"]) == (0.0, 0.0)
    assert stored["settled_at"] is None
    assert env.backend.cleaned_names == []


async def tick(env):
    env.clock.advance(RECONCILE_AFTER_SECONDS + TICK_EVERY_SECONDS)
    await env.service.tick()


# --- not listed: nothing is settled and nothing is deleted --------------------------------------


async def test_a_lost_receipt_that_is_not_listed_stays_open_and_keeps_its_files(env):
    attempt = await lost(env)
    await tick(env)
    assert_still_open(env, attempt.id, "reconcile", "outcome_unknown")


async def test_a_submit_a_crash_cut_off_stays_open_and_keeps_its_files(env):
    crashed = env.service._reserve(  # reserved, then the process died before it had an answer
        "t1", "alice", "csc_alice", env.service.templates["segment"], {"epochs": 3}, {}
    )
    await tick(env)
    assert_still_open(env, crashed.id, "reconcile", "outcome_unknown")


async def test_a_job_that_is_listed_later_is_taken_up_without_a_second_submit(env):
    attempt = await lost(env)
    await tick(env)
    other = await submit(env, {"epochs": 4})  # any listed job, copied as the lost one below
    env.backend.jobs["late"] = env.backend.jobs[other.remote_job_id].model_copy(
        update={"job_id": "late", "name": attempt.job_name}
    )
    await tick(env)

    stored = row(env, attempt.id)
    assert (stored["phase"], stored["remote_job_id"]) == ("queued", "late")
    assert (stored["error"], stored["error_code"]) == ("", "")
    assert env.backend.submit_calls.count(attempt.job_name) == 1


@pytest.mark.parametrize("phase", ["queued", "running"])
async def test_a_live_job_that_drops_out_of_the_listing_stays_in_its_phase(env, phase):
    attempt = await submit(env)
    if phase == "running":
        job = env.backend.jobs[attempt.remote_job_id]
        env.backend.jobs[job.job_id] = job.model_copy(update={"state": "running"})
        await env.service.get_compute_job(attempt.id, "alice")
    env.backend.forget_jobs()
    await tick(env)
    assert_still_open(env, attempt.id, phase, "outcome_unknown")


async def test_a_look_up_that_fails_is_a_backend_error_not_an_unlisted_job(env):
    attempt = await submit(env)

    async def broken(job_id):
        raise BackendError("scheduler unreachable")

    env.backend.status = broken
    env.clock.advance(POLL_AFTER_SECONDS + 1)
    await env.service.tick()
    assert_still_open(env, attempt.id, "queued", "backend_error")


# --- it is shown, from the moment it is known ---------------------------------------------------


async def test_an_unlisted_attempt_stays_in_the_stuck_list_since_its_submit(env):
    attempt = await lost(env)
    await env.service.reconcile(attempt.id)
    (stuck,) = env.service.overview()["stuck"]  # at once, however young
    assert (stuck["reason_code"], stuck["error_code"]) == ("error", "outcome_unknown")

    for _ in range(3):
        await tick(env)
        (stuck,) = env.service.overview()["stuck"]
        assert (stuck["attempt_id"], stuck["since"]) == (attempt.id, attempt.created_at)


async def test_looking_again_does_not_reset_how_long_a_submit_has_waited(env):
    attempt = await lost(env)

    async def broken(name):
        raise BackendError("scheduler unreachable")

    env.backend.find_by_name = broken
    await tick(env)
    (stuck,) = env.service.overview()["stuck"]
    assert stuck["reason_code"] == "reconcile_wait" and stuck["since"] == attempt.created_at
    assert stuck["reason_params"] == {"age_seconds": RECONCILE_AFTER_SECONDS + TICK_EVERY_SECONDS}


async def test_many_unlisted_attempts_do_not_starve_the_ones_behind_them(env):
    env.service = await env.build(1000.0, 1000.0, 1000.0, 1000.0)
    unlisted = [await lost(env, {"epochs": n + 1}) for n in range(TICK_BATCH + 1)]
    env.clock.advance(1)
    behind = await submit(env, {"epochs": 50})
    env.backend.finish(behind.remote_job_id)

    await tick(env)
    await tick(env)

    assert row(env, behind.id)["phase"] == "fetching"
    assert {row(env, a.id)["error_code"] for a in unlisted} == {"outcome_unknown"}


# --- the same work is not computed twice --------------------------------------------------------


async def test_the_same_work_is_refused_while_its_outcome_is_unknown(env):
    attempt = await lost(env)
    await env.service.reconcile(attempt.id)

    with pytest.raises(Denied) as retried:
        await env.service.retry(attempt.id, {})
    assert retried.value.reason == "attempt_not_retryable"

    with pytest.raises(Denied) as again:
        await submit(env)
    assert (again.value.code, again.value.reason) == ("state", "attempt_unresolved")
    assert again.value.params == {"attempt_id": attempt.id}
    assert len(env.db.query("SELECT id FROM compute_attempts")) == 1  # nothing new is reserved

    other = await submit(env, {"epochs": 4})  # different work is not held up
    assert other.phase == "queued"


async def test_a_retry_is_refused_while_the_same_work_is_unresolved(env):
    first = await submit(env)
    env.backend.finish(first.remote_job_id, ok=False)
    await env.service.get_compute_job(first.id, "alice")
    unresolved = await lost(env)

    with pytest.raises(Denied) as info:
        await env.service.retry(first.id, {})
    assert info.value.reason == "attempt_unresolved"
    assert info.value.params == {"attempt_id": unresolved.id}


async def test_the_same_work_may_be_queued_twice_when_nothing_is_unknown(env):
    await submit(env)
    assert (await submit(env)).phase == "queued"


async def test_after_an_operator_settles_it_the_work_can_be_retried(env):
    attempt = await lost(env)
    await env.service.reconcile(attempt.id)
    await env.service.settle_attempt(attempt.id, "carol", "not on the cluster")
    retried, _ = await env.service.retry(attempt.id, {})
    assert retried.phase == "queued"


# --- the operator settles it --------------------------------------------------------------------


async def test_an_operator_settles_an_unlisted_attempt_and_its_directory_goes(env):
    attempt = await lost(env)
    await env.service.reconcile(attempt.id)

    settled = await env.service.settle_attempt(attempt.id, "carol", "not on the cluster")

    assert (settled.phase, settled.error_code) == ("failed", "settled_by_operator")
    assert (settled.used_cpu, settled.used_storage) == (10.0, 5.0)
    assert env.backend.cleaned_names == [attempt.job_name] and env.backend.cancelled == []
    assert env.service.overview()["stuck"] == []


async def test_settling_first_cancels_a_job_that_is_found_by_name_after_all(env):
    env.backend.lose_receipt = True
    attempt = await submit(env)  # the job runs, but nobody knows its id
    (job_id,) = env.backend.jobs

    await env.service.settle_attempt(attempt.id, "carol", "no longer needed")

    assert env.backend.cancelled == [job_id]
    assert env.backend.cleaned_names == [attempt.job_name]


async def test_settling_does_not_cancel_a_job_that_has_already_ended(env):
    env.backend.lose_receipt = True
    attempt = await submit(env)
    (job_id,) = env.backend.jobs
    env.backend.finish(job_id)

    await env.service.settle_attempt(attempt.id, "carol", "no longer needed")

    assert env.backend.cancelled == []


async def test_a_look_up_that_fails_while_settling_says_cancel_failed(env):
    attempt = await lost(env)

    async def broken(name):
        raise BackendError("scheduler unreachable")

    env.backend.find_by_name = broken
    settled = await env.service.settle_attempt(attempt.id, "carol", "no longer needed")

    assert (settled.phase, settled.error_code) == ("failed", "cancel_failed")
    assert env.backend.cleaned_names == [attempt.job_name]  # the other step is still done


async def test_a_cancel_refused_for_a_job_that_is_gone_is_not_a_failed_cancel(env):
    attempt = await submit(env)
    env.backend.forget_jobs()

    async def refused(job_id):
        raise BackendError("invalid job id")

    env.backend.cancel = refused
    settled = await env.service.settle_attempt(attempt.id, "carol", "gone")

    assert settled.error_code == "settled_by_operator"
    assert env.service.overview()["stuck"] == []


async def test_a_look_up_that_answers_after_the_operator_settled_changes_nothing(env):
    attempt = await lost(env)
    arrived, answer = asyncio.Event(), asyncio.Event()

    async def slow(name):
        arrived.set()
        await answer.wait()

    original, env.backend.find_by_name = env.backend.find_by_name, slow
    late = asyncio.create_task(env.service.reconcile(attempt.id))
    await arrived.wait()
    env.backend.find_by_name = original
    await env.service.settle_attempt(attempt.id, "carol", "gone")
    settled = row(env, attempt.id)
    answer.set()
    await late

    assert row(env, attempt.id) == settled


@pytest.mark.parametrize("ending", ["fails", "is not listed"])
async def test_a_poll_that_ends_after_the_operator_settled_keeps_the_cleanup_note(env, ending):
    attempt = await submit(env)
    env.backend.fail_cleanup = True
    original = env.backend.status

    async def settled_meanwhile(job_id):
        await env.service.settle_attempt(attempt.id, "carol", "gone")
        env.backend.forget_jobs()
        if ending == "fails":
            raise BackendError("scheduler unreachable")
        return await original(job_id)

    env.backend.status = settled_meanwhile
    env.clock.advance(POLL_AFTER_SECONDS + 1)
    await env.service.tick()

    assert row(env, attempt.id)["error_code"] == "cleanup_failed"
