"""Per-project concurrent agent lanes with per-user Deficit Round-Robin fair scheduling.

Aligned with PR #246 §5.5:
- Breaks the platform-wide single-queue serial agent bottleneck by running each project in its
  own isolated ``asyncio.Task`` lane so ``ContextVar`` bindings (``bind_task``, ``bind_ledger``,
  ``agent_write_scope``) remain strictly isolated across concurrent runs.
- Enforces a global concurrency cap with dedicated reserved slots for lead/orchestrator user
  conversation tasks so background worker traffic from one user can never starve another user's
  interactive orchestrator responses.
- Applies weighted Deficit Round-Robin (DRR) across users, and round-robin across each user's
  projects, ensuring balanced progress between users with unequal chamber/project counts
  (e.g., User A with 2 chambers vs. User B with 4 chambers).
- Pure in-memory async scheduling: never holds any database transaction across an ``await``.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from growbridge.archive.models import ResearchTask

log = logging.getLogger(__name__)

T = TypeVar("T")
LaneKind = Literal["orchestrator", "worker"]

DEFAULT_LEAD_ROLES: frozenset[str] = frozenset({"orchestrator", "chief"})
DEFAULT_CHAT_TRIGGER_PREFIXES: tuple[str, ...] = ("goal:", "chat:", "followup:")


@dataclass(frozen=True)
class SchedulerConfig:
    """Concurrency caps, orchestrator slot reservation, and DRR fairness parameters."""

    max_concurrent_global: int = 6
    reserved_orchestrator_slots: int = 2
    max_parallel_per_project: int = 2
    max_orchestrator_per_project: int = 1
    max_worker_per_project: int = 1
    base_quantum: float = 1.0
    task_cost: float = 1.0
    user_weights: Mapping[str, float] = field(default_factory=dict)
    role_max_parallel: Mapping[str, int] = field(default_factory=dict)
    lead_roles: frozenset[str] = DEFAULT_LEAD_ROLES
    chat_trigger_prefixes: tuple[str, ...] = DEFAULT_CHAT_TRIGGER_PREFIXES

    def __post_init__(self) -> None:
        if self.max_concurrent_global < 1:
            raise ValueError("max_concurrent_global must be >= 1")
        if self.reserved_orchestrator_slots < 0:
            raise ValueError("reserved_orchestrator_slots must be >= 0")
        if self.reserved_orchestrator_slots >= self.max_concurrent_global:
            raise ValueError(
                "reserved_orchestrator_slots must be strictly less than max_concurrent_global "
                "so at least one worker slot remains available"
            )
        if self.max_parallel_per_project < 1:
            raise ValueError("max_parallel_per_project must be >= 1")
        if self.max_orchestrator_per_project < 1:
            raise ValueError("max_orchestrator_per_project must be >= 1")
        if self.max_worker_per_project < 1:
            raise ValueError("max_worker_per_project must be >= 1")
        if not math.isfinite(self.base_quantum) or self.base_quantum <= 0.0:
            raise ValueError("base_quantum must be a positive finite number")
        if not math.isfinite(self.task_cost) or self.task_cost <= 0.0:
            raise ValueError("task_cost must be a positive finite number")
        if self.base_quantum < self.task_cost * 1e-6:
            raise ValueError("base_quantum must be at least 1e-6 * task_cost")
        for user, weight in self.user_weights.items():
            if not math.isfinite(weight) or weight <= 0.0:
                raise ValueError(f"user weight for {user!r} must be positive finite, got {weight}")
            if self.base_quantum * weight < self.task_cost * 1e-6:
                raise ValueError(
                    f"effective quantum for {user!r} must be at least 1e-6 * task_cost"
                )
        for role, cap in self.role_max_parallel.items():
            if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
                raise ValueError(
                    f"role_max_parallel for {role!r} must be a positive integer, got {cap!r}"
                )

    @property
    def max_worker_slots_global(self) -> int:
        """Maximum concurrent worker tasks; guarantees ``reserved_orchestrator_slots`` remain."""
        return self.max_concurrent_global - self.reserved_orchestrator_slots

    def weight_for(self, user_id: str) -> float:
        return float(self.user_weights.get(user_id, 1.0))


@dataclass(frozen=True)
class LaneSnapshot:
    """Point-in-time state of one project's execution lanes."""

    project_id: str
    owner_user_id: str
    active_orchestrator: int
    active_worker: int
    queued_orchestrator: int
    queued_worker: int


@dataclass(frozen=True)
class SchedulerStats:
    """Observable scheduling telemetry for fairness verification and status cards."""

    max_concurrent_global: int
    reserved_orchestrator_slots: int
    active_total: int
    active_orchestrator: int
    active_worker: int
    queued_total: int
    peak_concurrent: int
    peak_projects_concurrent: int
    dispatched_by_user: Mapping[str, int]
    completed_by_user: Mapping[str, int]
    dispatched_by_project: Mapping[str, int]
    orchestrator_reserved_used: int
    dispatch_order: tuple[str, ...]


@dataclass
class _QueuedItem:
    task: ResearchTask
    user_id: str
    lane: LaneKind
    runner: Callable[[ResearchTask], Awaitable[Any]]
    future: asyncio.Future[Any]


class AgentScheduler:
    """Fair multi-project, multi-user async scheduler with isolated per-project task lanes.

    Each admitted ``ResearchTask`` runs inside its own ``asyncio.Task`` so ``ContextVar`` values
    (such as ``bind_task`` and ``bind_ledger``) never leak across projects or sibling lanes.
    """

    def __init__(
        self,
        config: SchedulerConfig | None = None,
        *,
        owner_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        self.config = config if config is not None else SchedulerConfig()
        self._owner_resolver = owner_resolver

        # Per-user DRR state: user_id -> deque of project_ids with queued tasks
        self._user_ring: deque[str] = deque()
        self._user_in_ring: set[str] = set()
        self._user_deficit: dict[str, float] = {}
        self._user_projects: dict[str, deque[str]] = {}
        self._project_in_user_ring: dict[str, set[str]] = {}

        # Per-project lane queues
        self._project_orch_queues: dict[str, deque[_QueuedItem]] = {}
        self._project_worker_queues: dict[str, deque[_QueuedItem]] = {}
        self._project_owners: dict[str, str] = {}

        # Active slot accounting
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._task_by_future: dict[asyncio.Future[Any], asyncio.Task[None]] = {}
        self._active_orchestrator: int = 0
        self._active_worker: int = 0
        self._active_by_project_orch: dict[str, int] = {}
        self._active_by_project_worker: dict[str, int] = {}
        self._active_by_project_role: dict[tuple[str, str], int] = {}

        # Telemetry
        self._peak_concurrent: int = 0
        self._peak_projects_concurrent: int = 0
        self._dispatched_by_user: dict[str, int] = {}
        self._completed_by_user: dict[str, int] = {}
        self._dispatched_by_project: dict[str, int] = {}
        self._orchestrator_reserved_used: int = 0
        self._dispatch_order: list[str] = []

    def is_orchestrator_task(self, task: ResearchTask) -> bool:
        """Whether ``task`` belongs to the reserved orchestrator/conversation lane."""
        if task.owner_role in self.config.lead_roles:
            return True
        return task.trigger_event_id.startswith(self.config.chat_trigger_prefixes)

    def owner_of(self, project_id: str) -> str:
        """Resolve ``project_id`` to its owning user ID for per-user DRR accounting."""
        if self._owner_resolver is not None:
            resolved = self._owner_resolver(project_id)
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
        return project_id

    @property
    def active_total(self) -> int:
        return self._active_orchestrator + self._active_worker

    @staticmethod
    def _purge_cancelled(queue: deque[_QueuedItem] | None) -> None:
        if not queue:
            return
        if any(item.future.cancelled() for item in queue):
            kept = [item for item in queue if not item.future.cancelled()]
            queue.clear()
            queue.extend(kept)

    @property
    def queued_total(self) -> int:
        for q in self._project_orch_queues.values():
            self._purge_cancelled(q)
        for q in self._project_worker_queues.values():
            self._purge_cancelled(q)
        return sum(len(q) for q in self._project_orch_queues.values()) + sum(
            len(q) for q in self._project_worker_queues.values()
        )

    def stats(self) -> SchedulerStats:
        return SchedulerStats(
            max_concurrent_global=self.config.max_concurrent_global,
            reserved_orchestrator_slots=self.config.reserved_orchestrator_slots,
            active_total=self.active_total,
            active_orchestrator=self._active_orchestrator,
            active_worker=self._active_worker,
            queued_total=self.queued_total,
            peak_concurrent=self._peak_concurrent,
            peak_projects_concurrent=self._peak_projects_concurrent,
            dispatched_by_user=dict(self._dispatched_by_user),
            completed_by_user=dict(self._completed_by_user),
            dispatched_by_project=dict(self._dispatched_by_project),
            orchestrator_reserved_used=self._orchestrator_reserved_used,
            dispatch_order=tuple(self._dispatch_order),
        )

    def lane_snapshots(self) -> tuple[LaneSnapshot, ...]:
        projects = sorted(
            set(self._project_owners)
            | set(self._active_by_project_orch)
            | set(self._active_by_project_worker)
            | set(self._project_orch_queues)
            | set(self._project_worker_queues)
        )
        return tuple(
            LaneSnapshot(
                project_id=pid,
                owner_user_id=self._project_owners.get(pid, self.owner_of(pid)),
                active_orchestrator=self._active_by_project_orch.get(pid, 0),
                active_worker=self._active_by_project_worker.get(pid, 0),
                queued_orchestrator=len(self._project_orch_queues.get(pid, ())),
                queued_worker=len(self._project_worker_queues.get(pid, ())),
            )
            for pid in projects
        )

    # --- queueing & admission -----------------------------------------------------------------

    def _enqueue(
        self,
        task: ResearchTask,
        runner: Callable[[ResearchTask], Awaitable[T]],
    ) -> asyncio.Future[T]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[T] = loop.create_future()
        user_id = self.owner_of(task.project_id)
        lane: LaneKind = "orchestrator" if self.is_orchestrator_task(task) else "worker"
        item = _QueuedItem(task=task, user_id=user_id, lane=lane, runner=runner, future=fut)

        self._project_owners[task.project_id] = user_id
        if lane == "orchestrator":
            self._project_orch_queues.setdefault(task.project_id, deque()).append(item)
        else:
            self._project_worker_queues.setdefault(task.project_id, deque()).append(item)

        if user_id not in self._user_in_ring:
            self._user_ring.append(user_id)
            self._user_in_ring.add(user_id)
            self._user_deficit.setdefault(user_id, 0.0)
        proj_ring = self._user_projects.setdefault(user_id, deque())
        proj_set = self._project_in_user_ring.setdefault(user_id, set())
        if task.project_id not in proj_set:
            proj_ring.append(task.project_id)
            proj_set.add(task.project_id)
        return fut

    def submit(
        self,
        task: ResearchTask,
        runner: Callable[[ResearchTask], Awaitable[T]],
    ) -> asyncio.Future[T]:
        """Enqueue one task into its project lane and immediately admit if capacity allows."""
        fut = self._enqueue(task, runner)
        self._schedule_available()
        return fut

    async def run_batch(
        self,
        tasks: Sequence[ResearchTask],
        runner: Callable[[ResearchTask], Awaitable[T]],
    ) -> dict[str, T | Exception]:
        """Execute ``tasks`` concurrently across project lanes with DRR fairness until all settle.

        Enqueues the full batch before the first admission pass so DRR fairness applies from the
        very first slot. Exceptions raised by individual tasks are captured in the returned
        mapping so one failing project/task never aborts sibling projects.
        """
        if not tasks:
            return {}

        futures: dict[str, asyncio.Future[T]] = {}
        for task in tasks:
            futures[task.id] = self._enqueue(task, runner)
        self._schedule_available()

        try:
            await asyncio.gather(*futures.values(), return_exceptions=True)
        except asyncio.CancelledError:
            batch_futures = set(futures.values())
            self._cancel_batch(batch_futures)
            batch_running = [
                running
                for fut in batch_futures
                if (running := self._task_by_future.get(fut)) is not None and not running.done()
            ]
            for running in batch_running:
                running.cancel()
            if batch_running:
                await asyncio.gather(*batch_running, return_exceptions=True)
            self._schedule_available()
            raise

        results: dict[str, T | Exception] = {}
        for task_id, fut in futures.items():
            if fut.cancelled():
                results[task_id] = asyncio.CancelledError()
            else:
                exc = fut.exception()
                results[task_id] = exc if exc is not None else fut.result()
        return results

    async def wait_idle(self) -> None:
        """Wait until all currently submitted tasks have completed."""
        while self._active_tasks or self.queued_total > 0:
            if not self._active_tasks:
                self._schedule_available()
                if not self._active_tasks:
                    break
            await asyncio.wait(list(self._active_tasks), return_when=asyncio.FIRST_COMPLETED)

    def _cancel_batch(self, batch_futures: set[asyncio.Future[Any]]) -> None:
        """Cancel and purge ONLY the queued futures belonging to one cancelled batch."""
        for fut in batch_futures:
            if not fut.done():
                fut.cancel()
        for q in self._project_orch_queues.values():
            self._purge_cancelled(q)
        for q in self._project_worker_queues.values():
            self._purge_cancelled(q)
        for user_id in list(self._user_ring):
            if self._prune_empty_user(user_id):
                try:
                    self._user_ring.remove(user_id)
                except ValueError:
                    pass

    def _has_global_slot(self, lane: LaneKind) -> bool:
        if self.active_total >= self.config.max_concurrent_global:
            return False
        if lane == "worker":
            return self._active_worker < self.config.max_worker_slots_global
        return True

    def _project_can_run(self, project_id: str, lane: LaneKind, role: str) -> bool:
        active_orch = self._active_by_project_orch.get(project_id, 0)
        active_work = self._active_by_project_worker.get(project_id, 0)
        if active_orch + active_work >= self.config.max_parallel_per_project:
            return False
        if lane == "orchestrator" and active_orch >= self.config.max_orchestrator_per_project:
            return False
        if lane == "worker" and active_work >= self.config.max_worker_per_project:
            return False
        role_cap = self.config.role_max_parallel.get(role)
        if role_cap is not None and self._active_by_project_role.get((project_id, role), 0) >= (
            role_cap
        ):
            return False
        return True

    def _queue_for(self, project_id: str, lane: LaneKind) -> deque[_QueuedItem] | None:
        if lane == "orchestrator":
            return self._project_orch_queues.get(project_id)
        return self._project_worker_queues.get(project_id)

    def _project_has_queued(self, project_id: str) -> bool:
        orch_q = self._project_orch_queues.get(project_id)
        work_q = self._project_worker_queues.get(project_id)
        self._purge_cancelled(orch_q)
        self._purge_cancelled(work_q)
        return bool(orch_q) or bool(work_q)

    def _pop_eligible_for_user(self, user_id: str, lane: LaneKind) -> _QueuedItem | None:
        """Pick one eligible queued item of ``lane`` across ``user_id``'s projects (round-robin)."""
        proj_ring = self._user_projects.get(user_id)
        if not proj_ring:
            return None
        proj_set = self._project_in_user_ring[user_id]
        checked = 0
        count = len(proj_ring)
        while checked < count and proj_ring:
            checked += 1
            pid = proj_ring.popleft()
            if not self._project_has_queued(pid):
                proj_set.discard(pid)
                continue
            queue = self._queue_for(pid, lane)
            self._purge_cancelled(queue)
            picked: _QueuedItem | None = None
            if queue:
                # Find the earliest queued item in this project's lane whose role cap allows it
                for idx, candidate in enumerate(queue):
                    if self._project_can_run(pid, lane, candidate.task.owner_role):
                        if idx == 0:
                            picked = queue.popleft()
                        else:
                            del queue[idx]
                            picked = candidate
                        break
            if self._project_has_queued(pid):
                proj_ring.append(pid)
            else:
                proj_set.discard(pid)
            if picked is not None:
                return picked
        return None

    def _user_has_eligible(self, user_id: str, lane: LaneKind) -> bool:
        proj_ring = self._user_projects.get(user_id)
        if not proj_ring:
            return False
        for pid in proj_ring:
            queue = self._queue_for(pid, lane)
            self._purge_cancelled(queue)
            if not queue:
                continue
            for candidate in queue:
                if self._project_can_run(pid, lane, candidate.task.owner_role):
                    return True
        return False

    def _prune_empty_user(self, user_id: str) -> bool:
        """Remove ``user_id`` from the DRR ring if all projects are empty; True if removed."""
        proj_ring = self._user_projects.get(user_id)
        if proj_ring:
            # Drop any drained projects
            proj_set = self._project_in_user_ring[user_id]
            remaining = deque(pid for pid in proj_ring if self._project_has_queued(pid))
            self._user_projects[user_id] = remaining
            proj_set.intersection_update(remaining)
            if remaining:
                return False
        self._user_in_ring.discard(user_id)
        self._user_deficit[user_id] = 0.0
        return True

    def _admit_lane(self, lane: LaneKind) -> None:
        """Run weighted Deficit Round-Robin admission for ``lane`` while capacity and work exist."""
        cost = self.config.task_cost
        while self._has_global_slot(lane) and self._user_ring:
            admitted_in_pass = False
            deficit_grew_in_pass = False
            ring_len = len(self._user_ring)
            for _ in range(ring_len):
                if not self._has_global_slot(lane) or not self._user_ring:
                    break
                user_id = self._user_ring.popleft()
                if self._prune_empty_user(user_id):
                    continue
                if not self._user_has_eligible(user_id, lane):
                    self._user_ring.append(user_id)
                    continue

                quantum = self.config.base_quantum * self.config.weight_for(user_id)
                cap = max(cost, quantum) * 2.0
                current_deficit = self._user_deficit.get(user_id, 0.0)
                if current_deficit < cost - 1e-12:
                    updated_deficit = min(current_deficit + quantum, cap)
                    if updated_deficit > current_deficit:
                        deficit_grew_in_pass = True
                    else:
                        # Guard IEEE-754 underflow when quantum << task_cost: grant cost directly.
                        updated_deficit = cost
                        deficit_grew_in_pass = True
                    self._user_deficit[user_id] = updated_deficit
                paused_on_global_slot = False
                while self._user_deficit[user_id] >= cost - 1e-12:
                    if not self._has_global_slot(lane):
                        paused_on_global_slot = True
                        break
                    item = self._pop_eligible_for_user(user_id, lane)
                    if item is None:
                        break
                    self._user_deficit[user_id] = max(0.0, self._user_deficit[user_id] - cost)
                    self._launch(item)
                    admitted_in_pass = True

                if not self._prune_empty_user(user_id):
                    if paused_on_global_slot and self._user_deficit[user_id] >= cost - 1e-12:
                        # Keep user at the front to finish their remaining quantum next slot.
                        self._user_ring.appendleft(user_id)
                    else:
                        self._user_ring.append(user_id)
            if not admitted_in_pass and not deficit_grew_in_pass:
                break

    def _schedule_available(self) -> None:
        # Orchestrator/chat tasks get first look at slots (including their reserved slots).
        self._admit_lane("orchestrator")
        self._admit_lane("worker")

    def _launch(self, item: _QueuedItem) -> None:
        task = item.task
        pid = task.project_id
        role = task.owner_role

        if item.lane == "orchestrator":
            if (
                self.config.reserved_orchestrator_slots > 0
                and self._active_worker >= self.config.max_worker_slots_global
            ):
                self._orchestrator_reserved_used += 1
            self._active_orchestrator += 1
            self._active_by_project_orch[pid] = self._active_by_project_orch.get(pid, 0) + 1
        else:
            self._active_worker += 1
            self._active_by_project_worker[pid] = self._active_by_project_worker.get(pid, 0) + 1
        self._active_by_project_role[(pid, role)] = (
            self._active_by_project_role.get((pid, role), 0) + 1
        )

        self._dispatched_by_user[item.user_id] = self._dispatched_by_user.get(item.user_id, 0) + 1
        self._dispatched_by_project[pid] = self._dispatched_by_project.get(pid, 0) + 1
        self._dispatch_order.append(task.id)

        if self.active_total > self._peak_concurrent:
            self._peak_concurrent = self.active_total
        active_projects = len(
            {p for p, c in self._active_by_project_orch.items() if c > 0}
            | {p for p, c in self._active_by_project_worker.items() if c > 0}
        )
        if active_projects > self._peak_projects_concurrent:
            self._peak_projects_concurrent = active_projects

        async def _run_isolated() -> None:
            try:
                result = await item.runner(task)
            except asyncio.CancelledError:
                if not item.future.done():
                    item.future.cancel()
                raise
            except Exception as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
            else:
                if not item.future.done():
                    item.future.set_result(result)
            finally:
                self._on_lane_complete(item)

        bg = asyncio.create_task(_run_isolated(), name=f"agent-lane:{pid}:{task.id}")
        self._active_tasks.add(bg)
        self._task_by_future[item.future] = bg

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            self._active_tasks.discard(done_task)
            self._task_by_future.pop(item.future, None)

        bg.add_done_callback(_cleanup)

    def _on_lane_complete(self, item: _QueuedItem) -> None:
        pid = item.task.project_id
        role = item.task.owner_role
        if item.lane == "orchestrator":
            self._active_orchestrator = max(0, self._active_orchestrator - 1)
            remaining = max(0, self._active_by_project_orch.get(pid, 0) - 1)
            if remaining == 0:
                self._active_by_project_orch.pop(pid, None)
            else:
                self._active_by_project_orch[pid] = remaining
        else:
            self._active_worker = max(0, self._active_worker - 1)
            remaining = max(0, self._active_by_project_worker.get(pid, 0) - 1)
            if remaining == 0:
                self._active_by_project_worker.pop(pid, None)
            else:
                self._active_by_project_worker[pid] = remaining
        role_rem = max(0, self._active_by_project_role.get((pid, role), 0) - 1)
        if role_rem == 0:
            self._active_by_project_role.pop((pid, role), None)
        else:
            self._active_by_project_role[(pid, role)] = role_rem

        self._completed_by_user[item.user_id] = self._completed_by_user.get(item.user_id, 0) + 1
        self._schedule_available()
