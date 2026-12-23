"""Results are fetched by the job's name, stored first and only then deleted on the cluster."""

import asyncio
import json

import pytest
import test_compute_firecrest_service as firecrest
from compute_support import GOOD_PARAMS, INPUTS, MEMBERS, TEMPLATE

from growbridge.compute.phases import POLL_AFTER_SECONDS, STUCK_AFTER_SECONDS
from growbridge.compute.service import ComputeService
from growbridge.ports import Denied

stack = firecrest.stack  # the service over FirecrestBackend over the fake client


async def finished(env, ok=True):
    attempt = await env.service.submit_compute_job("t1", "alice", "segment", GOOD_PARAMS, INPUTS)
    env.backend.finish(attempt.remote_job_id, ok=ok)
    await env.service.get_compute_job(attempt.id, "alice")
    return attempt


async def fetch(env, attempt, service=None):
    return await (service or env.service).fetch_compute_artifacts(
        attempt.id, "alice", env.tmp / "out"
    )


def row(env, attempt_id):
    return dict(env.db.one("SELECT * FROM compute_attempts WHERE id = ?", (attempt_id,)))


# --- the listing is not needed any more ---------------------------------------------------------


async def test_a_finished_job_is_fetched_and_cleaned_after_it_left_the_listing(stack):
    service, client, tmp_path = stack
    attempt = await firecrest.submit(service)
    client.set_state("1001", "COMPLETED")
    client.put_output("1001", "result.csv", b"a,b\n1,2\n")
    await service.get_compute_job(attempt.id, "researcher")
    client.jobs.clear()
    asked = len(client.called("job_info"))

    files = await service.fetch_compute_artifacts(attempt.id, "researcher", tmp_path / "out")

    assert set(files) == {"result.csv"}
    assert (tmp_path / "out" / "result.csv").read_bytes() == b"a,b\n1,2\n"
    assert service._load(attempt.id).phase == "done"
    assert len(client.called("job_info")) == asked
    assert [c["path"].rsplit("/", 1)[1] for c in client.called("rm")] == [attempt.job_name]


async def test_a_job_never_seen_to_complete_cannot_be_fetched(env):
    attempt = await env.service.submit_compute_job("t1", "alice", "segment", GOOD_PARAMS, INPUTS)
    env.backend.forget_jobs()
    env.clock.advance(POLL_AFTER_SECONDS + 1)
    await env.service.tick()

    with pytest.raises(Denied) as info:
        await fetch(env, attempt)

    assert info.value.reason == "attempt_nothing_to_fetch"
    assert env.backend.fetch_limits == [] and env.backend.cleaned_names == []


async def test_a_cancelled_job_in_an_unknown_state_cannot_be_fetched(env):
    """It may still be writing: half of its output could pass for the result, then be deleted."""
    attempt = await env.service.submit_compute_job("t1", "alice", "segment", GOOD_PARAMS, INPUTS)
    env.backend.forget_jobs()
    await env.service.cancel(attempt.id, "alice")
    assert row(env, attempt.id)["phase"] == "failed"

    with pytest.raises(Denied) as info:
        await fetch(env, attempt)

    assert info.value.reason == "attempt_nothing_to_fetch"
    assert env.backend.fetch_limits == [] and env.backend.cleaned_names == []


# --- a fetch nobody makes -----------------------------------------------------------------------


async def test_results_nobody_fetches_are_shown_after_an_hour(env):
    attempt = await finished(env)
    env.clock.advance(STUCK_AFTER_SECONDS)
    assert env.service.overview()["stuck"] == []
    env.clock.advance(1)

    (stuck,) = env.service.overview()["stuck"]
    assert (stuck["attempt_id"], stuck["phase"]) == (attempt.id, "fetching")
    assert stuck["reason_code"] == "not_fetched"
    assert stuck["reason_params"] == {"age_seconds": STUCK_AFTER_SECONDS + 1}


async def test_starting_a_fetch_starts_the_hour_again(env):
    attempt = await finished(env)
    env.clock.advance(STUCK_AFTER_SECONDS + 1)
    original, seen = env.backend.fetch, []

    async def looking(job_name, out_dir, max_bytes):
        seen.append(env.service.overview()["stuck"])
        return await original(job_name, out_dir, max_bytes)

    env.backend.fetch = looking
    await fetch(env, attempt)
    assert seen == [[]]


async def test_after_a_restart_the_fetch_starts_over_and_replaces_a_partial_file(env):
    attempt = await finished(env)
    out = env.tmp / "out"
    out.mkdir()
    (out / "result.csv").write_bytes(b"a,")
    restarted = ComputeService(env.db, env.clock, env.backend, [TEMPLATE], MEMBERS, 100.0, 100.0)

    await fetch(env, attempt, restarted)

    assert (out / "result.csv").read_bytes() == b"a,b\n1,2\n"
    assert row(env, attempt.id)["phase"] == "done"


# --- stored first, deleted afterwards -----------------------------------------------------------


async def test_the_result_is_stored_before_the_directory_is_deleted(env):
    attempt = await finished(env)
    during = []

    async def looking(job_name):
        during.append(row(env, attempt.id))

    env.backend.cleanup_by_name = looking
    files = await fetch(env, attempt)

    (stored,) = during
    assert stored["phase"] == "done" and json.loads(stored["checksums"]) == files
    assert stored["error_code"] == "cleanup_failed"  # until the cleanup is known to have worked
    assert row(env, attempt.id)["error_code"] == ""


async def test_a_cleanup_that_fails_does_not_undo_the_fetch(env):
    attempt = await finished(env)
    env.backend.fail_cleanup = True

    files = await fetch(env, attempt)

    stored = row(env, attempt.id)
    assert set(files) == {"result.csv"} and json.loads(stored["checksums"]) == files
    assert (stored["phase"], stored["error_code"]) == ("done", "cleanup_failed")


async def test_a_cleanup_that_is_cut_off_leaves_the_note(env):
    attempt = await finished(env)
    arrived = asyncio.Event()

    async def hanging(job_name):
        arrived.set()
        await asyncio.Event().wait()

    env.backend.cleanup_by_name = hanging
    task = asyncio.create_task(fetch(env, attempt))
    await asyncio.wait_for(arrived.wait(), 5.0)  # fails instead of hanging if it is never called
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    stored = row(env, attempt.id)
    assert (stored["phase"], stored["error_code"]) == ("done", "cleanup_failed")
    assert stored["checksums"] != "{}"


async def test_a_fetch_that_was_not_recorded_deletes_nothing(env):
    attempt = await finished(env)
    original = env.backend.fetch

    async def beaten(job_name, out_dir, max_bytes):
        env.db.execute("UPDATE compute_attempts SET phase = 'done' WHERE id = ?", (attempt.id,))
        return await original(job_name, out_dir, max_bytes)

    env.backend.fetch = beaten
    assert set(await fetch(env, attempt)) == {"result.csv"}
    assert env.backend.cleaned_names == []


async def test_a_directory_that_may_be_half_deleted_is_not_fetched_over_a_stored_result(env):
    attempt = await finished(env, ok=False)  # the files of a failed job may be fetched too
    env.backend.artifacts["model.bin"] = b"\x00"
    env.backend.fail_cleanup = True
    await fetch(env, attempt)
    stored = row(env, attempt.id)
    del env.backend.artifacts["model.bin"]  # what a cleanup that was cut off can leave

    with pytest.raises(Denied) as info:
        await fetch(env, attempt)

    assert info.value.reason == "attempt_nothing_to_fetch"
    assert row(env, attempt.id) == stored and stored["error_code"] == "cleanup_failed"
