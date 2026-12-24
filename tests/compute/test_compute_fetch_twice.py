"""Two fetches of one attempt would write to the same folder: only one runs at a time."""

import asyncio
import json

import pytest
from compute_support import GOOD_PARAMS, INPUTS, MEMBERS, TEMPLATE

from growbridge.compute.backend import BackendError
from growbridge.compute.service import ArtifactMismatch, ComputeService
from growbridge.ports import Denied

WAIT = 5.0  # fails instead of hanging when a call never arrives


async def finished(env, ok=True):
    attempt = await env.service.submit_compute_job("t1", "alice", "segment", GOOD_PARAMS, INPUTS)
    env.backend.finish(attempt.remote_job_id, ok=ok)
    await env.service.get_compute_job(attempt.id, "alice")
    return attempt


async def fetch(env, attempt, service=None):
    return await (service or env.service).fetch_compute_artifacts(
        attempt.id, "alice", env.tmp / attempt.id
    )


async def held(env, attempt, operation="fetch"):
    env.backend.hold(operation)
    task = asyncio.create_task(fetch(env, attempt))
    await asyncio.wait_for(env.backend.entered[operation].wait(), WAIT)
    return task


def row(env, attempt_id):
    return dict(env.db.one("SELECT * FROM compute_attempts WHERE id = ?", (attempt_id,)))


async def assert_refused(env, attempt):
    with pytest.raises(Denied) as info:
        await fetch(env, attempt)
    assert (info.value.code, info.value.reason) == ("state", "attempt_fetch_running")
    assert info.value.params == {"attempt_id": attempt.id}


async def test_a_second_fetch_is_refused_and_the_first_result_stays_whole(env):
    attempt = await finished(env)
    first = await held(env, attempt)
    before = row(env, attempt.id)
    env.clock.advance(10)

    await assert_refused(env, attempt)
    assert row(env, attempt.id) == before  # the refusal writes nothing

    env.backend.release("fetch")
    files = await first
    assert (env.tmp / attempt.id / "result.csv").read_bytes() == b"a,b\n1,2\n"
    stored = row(env, attempt.id)
    assert stored["phase"] == "done" and json.loads(stored["checksums"]) == files
    assert len(env.backend.fetch_limits) == 1


@pytest.mark.parametrize("ok", [True, False])
async def test_a_fetch_is_running_until_its_cleanup_is_over(env, ok):
    attempt = await finished(env, ok=ok)
    first = await held(env, attempt, "cleanup_by_name")
    await assert_refused(env, attempt)
    env.backend.release("cleanup_by_name")
    await first
    assert row(env, attempt.id)["error_code"] == ""


async def test_another_attempt_can_be_fetched_meanwhile(env):
    one, other = await finished(env), await finished(env)
    first = await held(env, one)
    assert set(await fetch(env, other)) == {"result.csv"}
    env.backend.release("fetch")
    await first


async def test_after_a_failed_fetch_the_next_one_may_run(env):
    attempt = await finished(env)
    original = env.backend.fetch

    async def broken(job_name, out_dir, max_bytes):
        raise BackendError("download failed")

    env.backend.fetch = broken
    with pytest.raises(BackendError):
        await fetch(env, attempt)
    env.backend.fetch, env.backend.wrong_checksums = original, True
    with pytest.raises(ArtifactMismatch):
        await fetch(env, attempt)
    env.backend.wrong_checksums = False
    assert set(await fetch(env, attempt)) == {"result.csv"}


async def test_after_a_cancelled_fetch_the_next_one_may_run(env):
    attempt = await finished(env)
    first = await held(env, attempt)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert set(await fetch(env, attempt)) == {"result.csv"}


async def test_a_refused_fetch_does_not_end_the_running_ones_turn(env):
    attempt = await finished(env)
    first = await held(env, attempt)
    await assert_refused(env, attempt)
    await assert_refused(env, attempt)
    env.backend.release("fetch")
    await first


async def test_after_a_restart_during_a_fetch_the_attempt_can_be_fetched(env):
    attempt = await finished(env)
    lost = await held(env, attempt)  # this process dies here: nothing of it is in the database
    restarted = ComputeService(env.db, env.clock, env.backend, [TEMPLATE], MEMBERS, 100.0, 100.0)

    assert set(await fetch(env, attempt, restarted)) == {"result.csv"}

    lost.cancel()
    await asyncio.gather(lost, return_exceptions=True)
