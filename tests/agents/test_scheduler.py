"""Unit and concurrency tests for ``AgentScheduler`` (per-project lanes + DRR user fairness)."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar

import pytest

from growbridge.agents.scheduler import AgentScheduler, SchedulerConfig
from growbridge.archive.models import Budget, ResearchTask


def _task(
    task_id: str,
    project_id: str,
    role: str = "controller",
    trigger: str | None = None,
) -> ResearchTask:
    return ResearchTask(
        id=task_id,
        project_id=project_id,
        question=f"work for {task_id}",
        owner_role=role,
        budget=Budget(max_calls=5, max_cost=1.0),
        trigger_event_id=trigger or f"ev:{task_id}",
        correlation_id=f"corr:{project_id}",
    )


def test_scheduler_config_validation():
    with pytest.raises(ValueError, match="max_concurrent_global"):
        SchedulerConfig(max_concurrent_global=0)
    with pytest.raises(ValueError, match="reserved_orchestrator_slots"):
        SchedulerConfig(max_concurrent_global=2, reserved_orchestrator_slots=3)
    with pytest.raises(ValueError, match="reserved_orchestrator_slots"):
        SchedulerConfig(max_concurrent_global=2, reserved_orchestrator_slots=2)
    with pytest.raises(ValueError, match="user weight"):
        SchedulerConfig(user_weights={"alice": 0.0})
    with pytest.raises(ValueError, match="effective quantum"):
        SchedulerConfig(user_weights={"alice": 1e-18})
    with pytest.raises(ValueError, match="role_max_parallel"):
        SchedulerConfig(role_max_parallel={"controller": 0})


async def test_projects_run_concurrently_with_isolated_contextvars():
    """Each project runs in its own asyncio.Task so ContextVar state never leaks across lanes."""
    active_var: ContextVar[str | None] = ContextVar("test_project_lane", default=None)
    both_entered = asyncio.Event()
    entered: list[str] = []
    observed: dict[str, tuple[str | None, str | None]] = {}

    async def runner(task: ResearchTask) -> str:
        before = active_var.get()
        token = active_var.set(task.project_id)
        try:
            entered.append(task.project_id)
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2.0)
            # ContextVar must remain strictly bound to this project's lane across await
            observed[task.id] = (before, active_var.get())
            return f"done:{task.project_id}"
        finally:
            active_var.reset(token)

    scheduler = AgentScheduler(
        SchedulerConfig(max_concurrent_global=4, reserved_orchestrator_slots=1),
        owner_resolver=lambda pid: "alice" if pid == "proj-a" else "bob",
    )
    tasks = [_task("t-a", "proj-a", "controller"), _task("t-b", "proj-b", "controller")]
    results = await scheduler.run_batch(tasks, runner)

    assert results == {"t-a": "done:proj-a", "t-b": "done:proj-b"}
    assert observed == {"t-a": (None, "proj-a"), "t-b": (None, "proj-b")}
    stats = scheduler.stats()
    assert stats.peak_concurrent == 2
    assert stats.peak_projects_concurrent == 2


async def test_reserved_orchestrator_slot_prevents_starvation_by_workers():
    """When User B saturates all worker slots, User A's orchestrator chat runs immediately."""
    workers_started = asyncio.Event()
    release_workers = asyncio.Event()
    worker_count = 0
    orch_finished_while_workers_blocked = False

    async def runner(task: ResearchTask) -> str:
        nonlocal worker_count, orch_finished_while_workers_blocked
        if task.owner_role == "orchestrator":
            # Must run while both worker slots are still held by User B!
            orch_finished_while_workers_blocked = not release_workers.is_set()
            release_workers.set()
            return "chat-replied"
        worker_count += 1
        if worker_count == 2:
            workers_started.set()
        await asyncio.wait_for(release_workers.wait(), timeout=2.0)
        return f"worker:{task.id}"

    scheduler = AgentScheduler(
        SchedulerConfig(max_concurrent_global=3, reserved_orchestrator_slots=1),
        owner_resolver=lambda pid: "alice" if pid.startswith("a-") else "bob",
    )
    # Bob submits 2 long-running workers (saturating max_worker_slots_global = 3 - 1 = 2)
    f_b1 = scheduler.submit(_task("b1", "b-p1", "controller"), runner)
    f_b2 = scheduler.submit(_task("b2", "b-p2", "controller"), runner)
    await asyncio.wait_for(workers_started.wait(), timeout=2.0)

    # Bob also queues a 3rd worker (must wait because worker slots are saturated)
    f_b3 = scheduler.submit(_task("b3", "b-p3", "controller"), runner)
    assert scheduler.stats().active_worker == 2

    # Alice sends an interactive orchestrator goal; it immediately takes the reserved slot
    f_chat = scheduler.submit(
        _task("a-chat", "a-p1", "orchestrator", trigger="goal:user-a-hi"),
        runner,
    )
    assert await asyncio.wait_for(f_chat, timeout=2.0) == "chat-replied"
    assert orch_finished_while_workers_blocked is True

    await asyncio.gather(f_b1, f_b2, f_b3)
    stats = scheduler.stats()
    assert stats.orchestrator_reserved_used >= 1
    assert stats.peak_concurrent <= 3


async def test_deficit_round_robin_fairness_between_2_chamber_and_4_chamber_users():
    """Equal-weight DRR gives balanced turns to User A (2 projects) vs User B (4 projects)."""
    scheduler = AgentScheduler(
        SchedulerConfig(
            max_concurrent_global=2,
            reserved_orchestrator_slots=0,
            max_worker_per_project=1,
            user_weights={"alice": 1.0, "bob": 1.0},
        ),
        owner_resolver=lambda pid: "alice" if pid.startswith("alice-") else "bob",
    )

    async def fast_runner(task: ResearchTask) -> str:
        await asyncio.sleep(0)
        return task.id

    # Bob submits 8 tasks across 4 projects FIRST; Alice submits 4 tasks across 2 projects
    bob_tasks = [_task(f"b-{i}", f"bob-p{(i % 4) + 1}", "controller") for i in range(8)]
    alice_tasks = [_task(f"a-{i}", f"alice-p{(i % 2) + 1}", "controller") for i in range(4)]

    results = await scheduler.run_batch([*bob_tasks, *alice_tasks], fast_runner)
    assert len(results) == 12
    order = scheduler.stats().dispatch_order

    # Within the first 8 dispatches, Alice must have received all 4 of her tasks (no starvation!)
    first_8 = order[:8]
    alice_in_first_8 = sum(1 for tid in first_8 if tid.startswith("a-"))
    bob_in_first_8 = sum(1 for tid in first_8 if tid.startswith("b-"))
    assert alice_in_first_8 == 4
    assert bob_in_first_8 == 4


async def test_weighted_drr_and_fractional_weights():
    """Weighted DRR grants proportional turns (2:1) and handles fractional weights cleanly."""
    scheduler = AgentScheduler(
        SchedulerConfig(
            max_concurrent_global=1,
            reserved_orchestrator_slots=0,
            user_weights={"alice": 2.0, "bob": 1.0},
        ),
        owner_resolver=lambda pid: "alice" if pid.startswith("a-") else "bob",
    )

    async def runner(task: ResearchTask) -> str:
        await asyncio.sleep(0)
        return task.id

    tasks = [
        *[_task(f"a-{i}", f"a-p{i}", "controller") for i in range(6)],
        *[_task(f"b-{i}", f"b-p{i}", "controller") for i in range(6)],
    ]
    await scheduler.run_batch(tasks, runner)
    first_9 = scheduler.stats().dispatch_order[:9]
    assert sum(1 for t in first_9 if t.startswith("a-")) == 6
    assert sum(1 for t in first_9 if t.startswith("b-")) == 3

    # Fractional weights (< 1.0) must still admit tasks without stalling
    frac = AgentScheduler(
        SchedulerConfig(
            max_concurrent_global=2,
            reserved_orchestrator_slots=0,
            user_weights={"alice": 0.5, "bob": 0.5},
        ),
        owner_resolver=lambda pid: "alice" if pid.startswith("a-") else "bob",
    )
    res = await frac.run_batch([_task("a-1", "a-p1"), _task("b-1", "b-p1")], runner)
    assert set(res) == {"a-1", "b-1"}


async def test_role_max_parallel_and_failure_isolation():
    """Same-project controller tasks serialize under max_parallel=1; one crash spares siblings."""
    in_flight_same_project = 0
    max_same_project = 0

    async def runner(task: ResearchTask) -> str:
        nonlocal in_flight_same_project, max_same_project
        if task.id == "boom":
            raise RuntimeError("transient model failure")
        if task.project_id == "p1":
            in_flight_same_project += 1
            max_same_project = max(max_same_project, in_flight_same_project)
            try:
                await asyncio.sleep(0)
                return "ok"
            finally:
                in_flight_same_project -= 1
        await asyncio.sleep(0)
        return "sibling-ok"

    scheduler = AgentScheduler(
        SchedulerConfig(
            max_concurrent_global=4,
            reserved_orchestrator_slots=0,
            max_parallel_per_project=2,
            max_worker_per_project=2,
            role_max_parallel={"controller": 1},
        )
    )
    tasks = [
        _task("p1-c1", "p1", "controller"),
        _task("p1-c2", "p1", "controller"),
        _task("boom", "p2", "controller"),
        _task("p3-ok", "p3", "controller"),
    ]
    results = await scheduler.run_batch(tasks, runner)
    assert max_same_project == 1
    assert results["p1-c1"] == "ok"
    assert results["p1-c2"] == "ok"
    assert isinstance(results["boom"], RuntimeError)
    assert results["p3-ok"] == "sibling-ok"


async def test_run_batch_cancellation_spares_sibling_caller_on_shared_scheduler():
    """Cancelling one run_batch() must NOT cancel or wipe another concurrent caller's tasks."""
    scheduler = AgentScheduler(
        SchedulerConfig(max_concurrent_global=3, reserved_orchestrator_slots=1),
        owner_resolver=lambda pid: "alice" if pid.startswith("a-") else "bob",
    )
    both_started = asyncio.Event()
    release_bob = asyncio.Event()
    started: set[str] = set()

    async def runner(task: ResearchTask) -> str:
        started.add(task.id)
        if len(started) == 2:
            both_started.set()
        if task.id.startswith("a-"):
            await asyncio.Future()  # wait until cancelled
        await asyncio.wait_for(release_bob.wait(), timeout=2.0)
        return f"done:{task.id}"

    batch_a = asyncio.create_task(
        scheduler.run_batch(
            [_task("a-1", "a-p1", "controller"), _task("a-2", "a-p1", "controller")],
            runner,
        )
    )
    batch_b = asyncio.create_task(
        scheduler.run_batch(
            [_task("b-1", "b-p1", "controller"), _task("b-2", "b-p2", "controller")],
            runner,
        )
    )
    await asyncio.wait_for(both_started.wait(), timeout=2.0)

    # Cancel batch A while batch B is still active and has a queued task b-2
    batch_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await batch_a

    # Batch B's running task b-1 and queued task b-2 must complete cleanly!
    release_bob.set()
    res_b = await asyncio.wait_for(batch_b, timeout=2.0)
    assert res_b == {"b-1": "done:b-1", "b-2": "done:b-2"}
    assert scheduler.queued_total == 0
    assert scheduler.active_total == 0


async def test_cancelled_submit_future_is_purged_without_queue_leak():
    """Cancelling a queued Future from submit() purges it so queued_total never leaks."""
    scheduler = AgentScheduler(
        SchedulerConfig(max_concurrent_global=2, reserved_orchestrator_slots=1),
    )
    release = asyncio.Event()

    async def runner(task: ResearchTask) -> str:
        if task.id == "t1":
            await asyncio.wait_for(release.wait(), timeout=2.0)
        return task.id

    f1 = scheduler.submit(_task("t1", "p1", "controller"), runner)
    f2 = scheduler.submit(_task("t2", "p2", "controller"), runner)
    assert scheduler.queued_total == 1

    # Cancel queued f2 before t1 finishes
    f2.cancel()
    assert scheduler.queued_total == 0

    release.set()
    assert await f1 == "t1"
    assert scheduler.queued_total == 0
    assert scheduler.active_total == 0
