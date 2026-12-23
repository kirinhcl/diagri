"""A directory a finished attempt left on the cluster is shown and can be cleaned up again."""

import pytest
from compute_support import GOOD_PARAMS, INPUTS
from fake_firecrest import FakeFirecrest
from test_compute_firecrest_service import ENV

from growbridge.compute.backend import BackendError
from growbridge.compute.firecrest import FirecrestBackend
from growbridge.ports import Denied

NAME = "gb-att_1"
WORKDIR = ENV["FIRECREST_WORKDIR"]
KEPT = ("phase", "used_cpu", "used_storage", "reserved_cpu", "checksums", "settled_at")


async def submit(env):
    return await env.service.submit_compute_job("t1", "alice", "segment", GOOD_PARAMS, INPUTS)


async def done_with_leftovers(env):
    attempt = await submit(env)
    env.backend.set_usage(cpu=2.0, storage=1.0)
    env.backend.finish(attempt.remote_job_id)
    await env.service.get_compute_job(attempt.id, "alice")
    env.backend.fail_cleanup = True
    await env.service.fetch_compute_artifacts(attempt.id, "alice", env.tmp / "out")
    return attempt


async def settled_with_leftovers(env):
    attempt = await submit(env)
    env.backend.fail_cleanup = True
    await env.service.settle_attempt(attempt.id, "carol", "gone")
    return attempt


def row(env, attempt_id):
    return dict(env.db.one("SELECT * FROM compute_attempts WHERE id = ?", (attempt_id,)))


@pytest.mark.parametrize("leave", [done_with_leftovers, settled_with_leftovers])
async def test_a_leftover_directory_is_listed_until_a_second_cleanup_works(env, leave):
    attempt = await leave(env)
    before = row(env, attempt.id)
    (stuck,) = env.service.overview()["stuck"]
    assert (stuck["attempt_id"], stuck["phase"]) == (attempt.id, before["phase"])
    assert (stuck["reason_code"], stuck["error_code"]) == ("error", "cleanup_failed")

    await env.service.settle_attempt(attempt.id, "dave", "try again")  # fails once more
    assert len(env.service.overview()["stuck"]) == 1

    env.backend.fail_cleanup = False
    env.backend.cancelled.clear()
    after = await env.service.settle_attempt(attempt.id, "dave", "and again")

    assert env.service.overview()["stuck"] == []
    assert after.error_code == "settled_by_operator"
    assert env.backend.cleaned_names == [attempt.job_name] and env.backend.cancelled == []
    assert {k: row(env, attempt.id)[k] for k in KEPT} == {k: before[k] for k in KEPT}


async def test_the_first_operator_and_reason_are_kept_and_later_reasons_are_added(env):
    done, settled = await done_with_leftovers(env), await settled_with_leftovers(env)
    for attempt in (done, settled):
        await env.service.settle_attempt(attempt.id, "dave", "try again")

    first = row(env, done.id)  # nobody had settled it: the person who cleans up is recorded
    assert (first["settled_by"], first["settle_reason"]) == ("dave", "try again")
    second = row(env, settled.id)
    assert (second["settled_by"], second["settle_reason"]) == ("carol", "gone")
    assert "try again" in second["error"]


async def test_a_failed_cancel_is_tried_again_with_the_cleanup(env):
    attempt = await submit(env)
    original = env.backend.cancel

    async def broken(job_id):
        raise BackendError("scheduler unreachable")

    env.backend.cancel = broken
    await env.service.settle_attempt(attempt.id, "carol", "gone")
    assert row(env, attempt.id)["error_code"] == "cancel_failed"
    assert len(env.service.overview()["stuck"]) == 1

    env.backend.cancel = original
    await env.service.settle_attempt(attempt.id, "carol", "try again")

    assert env.backend.cancelled == [attempt.remote_job_id]
    assert env.service.overview()["stuck"] == []


async def test_a_finished_attempt_without_leftovers_is_still_final(env):
    attempt = await done_with_leftovers(env)
    env.backend.fail_cleanup = False
    await env.service.settle_attempt(attempt.id, "carol", "clean up")

    with pytest.raises(Denied) as info:
        await env.service.settle_attempt(attempt.id, "carol", "once more")
    assert info.value.reason == "attempt_already_final"


async def test_an_operator_who_cleans_up_during_the_fetchs_own_cleanup_has_the_last_word(env):
    attempt = await submit(env)
    env.backend.finish(attempt.remote_job_id)
    await env.service.get_compute_job(attempt.id, "alice")
    original = env.backend.cleanup_by_name

    async def slow_and_failing(job_name):
        env.backend.cleanup_by_name = original
        await env.service.settle_attempt(attempt.id, "carol", "clean up")
        raise BackendError("no such directory")

    env.backend.cleanup_by_name = slow_and_failing
    await env.service.fetch_compute_artifacts(attempt.id, "alice", env.tmp / "out")

    stored = row(env, attempt.id)
    assert (stored["phase"], stored["error_code"]) == ("done", "settled_by_operator")


# --- FirecREST: a directory that is already gone ------------------------------------------------


@pytest.fixture
def client():
    fake = FakeFirecrest()
    fake.fail["rm"] = RuntimeError("rm: no such file")
    return fake


@pytest.fixture
def backend(client):
    return FirecrestBackend(client=client, environ=ENV)


@pytest.mark.parametrize("listing", [[], [{"name": "gb-att_10", "type": "d"}]])
async def test_a_failed_rm_of_a_directory_that_is_not_there_is_a_finished_cleanup(
    backend, client, listing
):
    client.listing_override = listing
    await backend.cleanup_by_name(NAME)
    assert [c["path"] for c in client.called("list_files")] == [WORKDIR]


@pytest.mark.parametrize(
    "listing",
    [
        [{"name": NAME, "type": "d"}],
        [{"name": f"{WORKDIR}/{NAME}", "type": "d"}],  # not a plain name: it cannot be compared
        [{"type": "d"}],
        ["other"],
        {"output": []},
    ],
    ids=["still-there", "paths", "no-name", "not-a-record", "not-a-list"],
)
async def test_a_failed_rm_is_an_error_unless_the_listing_clearly_lacks_the_directory(
    backend, client, listing
):
    client.listing_override = listing
    with pytest.raises(BackendError, match="rm failed"):
        await backend.cleanup_by_name(NAME)


async def test_a_failed_rm_is_reported_when_the_listing_fails_too(backend, client):
    client.fail["list_files"] = RuntimeError("unreachable")
    with pytest.raises(BackendError, match="rm failed"):
        await backend.cleanup_by_name(NAME)
