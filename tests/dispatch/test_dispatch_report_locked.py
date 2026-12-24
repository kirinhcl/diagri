"""A report asked for while another program holds one of the databases it is written to: refused
before the one confirmatory read of the held-out data is spent, so the next try is as good."""

import sqlite3

import pytest
from test_dispatch_researcher import (
    PUBLISH_FIELDS,
    _deps_with_confirmatory_runs,
    _payload,
    _publish,
    _rounds,
    _to_analysis,
)
from vocab_support import TEST_CATALOG

from growbridge.archive import snapshot as snapshots
from growbridge.archive.db import Database
from growbridge.archive.store import Archive
from growbridge.research.holdout import HoldoutRegistry
from growbridge.workflow.states import RoundState

READ = {"holdout_id": "hold-1", "model_sha": "model-sha"}


@pytest.fixture
def files(env, tmp_path):
    """The three databases a report is written to, each in its own file as in the runtime."""
    archive, agents = (Database(tmp_path / f"{name}.db") for name in ("archive", "agents"))
    env.archive = Archive(archive, tmp_path / "archive", env.clock)
    env.deps = env.make_deps()
    found = {"workflow": env.db, "archive": archive, "agents": agents}
    for database in found.values():
        database.never_wait()  # also the archive, only to keep the test short
    yield found
    archive.close()
    agents.close()


@pytest.fixture
def registry(env, files):
    made = HoldoutRegistry(files["agents"], env.clock, catalog=TEST_CATALOG)
    made.register(
        env.project_id, "hold-1", ["batch-h"], ["canopy_area_growth"], ["d-1", "d-2", "d-3"]
    )
    made.register_model("hold-1", "model-sha", "features-sha", "prep-sha")
    return made


@pytest.fixture
def lock_after_the_long_read(monkeypatch):
    """``arm(database)``: another program takes its write lock while the report's samples are read
    in a thread, after the run's own look at the locks. Returns the release."""
    held = []

    def arm(database):
        in_thread = snapshots.in_thread

        async def then_locked(work):
            result = await in_thread(work)
            if not held:
                held.append(sqlite3.connect(database.path, isolation_level=None))
                held[-1].execute("BEGIN IMMEDIATE")
            return result

        monkeypatch.setattr(snapshots, "in_thread", then_locked)
        return lambda: held[-1].close()  # rolls back

    yield arm
    for connection in held:
        connection.close()


@pytest.mark.parametrize("name", ["workflow", "archive", "agents"])
async def test_a_lock_spends_no_confirmatory_read_and_publishes_nothing(
    env, files, registry, tmp_path, lock_after_the_long_read, name
):
    task = env.task("researcher")
    rounds = _rounds(env, holdout=registry)
    _to_analysis(env)
    deps = _deps_with_confirmatory_runs(env, rounds, tmp_path, holdout=registry)
    release = lock_after_the_long_read(files[name])

    refused = await _publish(env, task.id, rounds, deps, round_id=env.round_id, **READ)
    release()
    spent, stored = registry.reads("hold-1"), env.archive.artifacts(task.id)
    body = _payload(await _publish(env, task.id, rounds, deps, round_id=env.round_id, **READ))

    assert (body["label"], body["round_state"]) == ("confirmatory", "delivered")
    assert [read.label for read in registry.reads("hold-1")] == ["confirmatory"]
    assert len(env.archive.artifacts(task.id)) == 1
    assert refused.is_error and "another program holds" in refused.content
    assert spent == [] and stored == ()


@pytest.mark.parametrize("name", ["workflow", "archive"])
async def test_a_report_without_held_out_data_leaves_no_second_copy(
    env, files, lock_after_the_long_read, name
):
    task = env.task("researcher")
    rounds = _rounds(env)
    _to_analysis(env)
    release = lock_after_the_long_read(files[name])

    refused = await _publish(env, task.id, rounds, round_id=env.round_id)

    assert refused.is_error and env.archive.artifacts(task.id) == ()
    assert not (env.work_root / "reports").exists()
    assert env.workflow.round_state(env.round_id) is RoundState.ANALYSIS
    release()
    assert not (await _publish(env, task.id, rounds, round_id=env.round_id)).is_error
    assert len(env.archive.artifacts(task.id)) == 1


async def test_the_refusal_is_a_registered_one(env, files, lock_after_the_long_read):
    task = env.task("researcher")
    rounds = _rounds(env)
    lock_after_the_long_read(files["archive"])
    fields = {"task_id": task.id, "protocol_id": env.protocol.id, "snapshots": rounds}

    refused = await env.refusal("researcher", "publish_research_report", **fields, **PUBLISH_FIELDS)

    assert (refused.code, refused.reason) == ("unavailable", "database_locked")
