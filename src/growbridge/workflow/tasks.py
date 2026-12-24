"""Durable research-task board (architecture doc §5 and Appendix B, research-task table).

Only the transitions of the table are allowed; every other one is ``Denied("state")``.
An event ID advances a task once: replaying it returns the task as it is now.
"""

import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import ResearchTask
from growbridge.ports import Denied
from growbridge.workflow.states import TASK_TERMINAL, TaskState

S = TaskState

# A task that depends on another runs once that one is in any of these states: the end of a
# dependency releases the dependent task, whatever the outcome (design 2026-12-10, §6.1).
ENDED_STATES = frozenset({S.NEEDS_ATTENTION, S.NEEDS_REVIEW, S.DONE, S.ENDED})


@dataclass(frozen=True)
class Waiting:
    """A dependency a task still waits for: ids, enums and a time only, never text a model wrote.
    ``owner_role`` and ``state`` are None for an id the board has no task for."""

    task_id: str
    owner_role: str | None
    state: str | None
    deadline: float | None


NAMESPACE = "task_board"
STEPS = (
    "CREATE TABLE task_board("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, "
    "project_id TEXT NOT NULL, trigger_event_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, "
    "deadline REAL, revisions INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL)",
    "CREATE INDEX task_board_project ON task_board(project_id, state)",
    "CREATE TABLE task_events("
    "event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, state TEXT NOT NULL, "
    "reason TEXT NOT NULL, at REAL NOT NULL)",
)

# Remote job cycle: in progress -> queued -> computing -> fetching -> in progress.
_ALLOWED: dict[TaskState, frozenset[TaskState]] = {
    S.IN_PROGRESS: frozenset({S.REMOTE_QUEUED, S.NEEDS_REVIEW, S.DONE, S.NEEDS_ATTENTION}),
    S.REMOTE_QUEUED: frozenset({S.COMPUTING, S.RECONCILE, S.NEEDS_ATTENTION}),
    S.COMPUTING: frozenset({S.FETCHING, S.RECONCILE, S.NEEDS_ATTENTION}),
    S.FETCHING: frozenset({S.IN_PROGRESS, S.NEEDS_ATTENTION}),
    # Uncertain submission: the user rechecks and resubmits, or abandons with a reason.
    S.RECONCILE: frozenset({S.IN_PROGRESS, S.ENDED, S.NEEDS_ATTENTION}),
    # Limit reached: the user widens the scope, or ends it keeping partial results.
    S.NEEDS_ATTENTION: frozenset({S.IN_PROGRESS, S.ENDED}),
    # Confirmatory claim with open questions: publish as is, or downgrade to exploratory.
    S.NEEDS_REVIEW: frozenset({S.DONE, S.NEEDS_ATTENTION}),
}
_REASON_REQUIRED = frozenset({(S.RECONCILE, S.ENDED), (S.NEEDS_ATTENTION, S.ENDED)})
_EXPIRABLE = (S.IN_PROGRESS, S.REMOTE_QUEUED, S.COMPUTING, S.FETCHING)
# A retried task that had a deadline gets this long again. Audits (a day,
# runtime_agents.AUDIT_DEADLINE_SECONDS) and literature tasks (their run cap plus a queue
# allowance) have one; the old deadline may be why it stopped.
RETRY_DEADLINE_SECONDS = 86400.0
RETRY_MARK = ":retry:"
_NOT_COPIED = frozenset({"id", "trigger_event_id", "state", "deadline"})  # by a retry


def retry_trigger(task: ResearchTask) -> str:
    """The trigger of the task that asks ``task``'s question again: the first trigger of the chain
    (its kind prefix, ``goal:`` or ``audit:STAGE:``, is what the language lookup and the audit
    schedule read) and the task it replaces, which no run has claimed."""
    first = task.trigger_event_id.split(RETRY_MARK, 1)[0]
    return f"{first}{RETRY_MARK}{task.id}"


class TaskBoard:
    def __init__(self, db: Database, clock: Clock):
        self.db = db
        self.clock = clock
        db.migrate(NAMESPACE, STEPS)

    def create(self, task: ResearchTask) -> ResearchTask:
        """Store a new task (always in progress); one task per trigger event."""
        with self.db.transaction():
            existing = self.db.one(
                "SELECT * FROM task_board WHERE trigger_event_id = ?", (task.trigger_event_id,)
            )
            if existing is not None and existing["project_id"] != task.project_id:
                # say nothing about another project's task, not even that it is one
                raise Denied(
                    "state", "this trigger_event_id is already used", reason="trigger_id_in_use"
                )
            if existing is not None:
                return self._load(existing)
            if self.db.one("SELECT 1 FROM task_board WHERE id = ?", (task.id,)) is not None:
                raise Denied(
                    "state",
                    f"task id {task.id} already exists",
                    reason="task_board_conflict",
                    params={"task_id": task.id, "parent_task_id": task.parent_task_id},
                )
            self._check_depth(task)
            stored = task.model_copy(update={"state": S.IN_PROGRESS})
            self.db.execute(
                "INSERT INTO task_board(id, project_id, trigger_event_id, state, deadline, data) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    stored.id,
                    stored.project_id,
                    stored.trigger_event_id,
                    stored.state.value,
                    stored.deadline,
                    stored.model_dump_json(),
                ),
            )
            return stored

    def transition(
        self, task_id: str, to: TaskState, event_id: str, reason: str = ""
    ) -> ResearchTask:
        with self.db.transaction():
            task, _ = self._advance(task_id, to, event_id, reason)
            return task

    def get(self, task_id: str) -> ResearchTask:
        row = self.db.one("SELECT * FROM task_board WHERE id = ?", (task_id,))
        if row is None:
            raise Denied(
                "state",
                f"unknown task {task_id}",
                reason="record_not_found",
                params={"record_kind": "task", "record_id": task_id},
            )
        return self._load(row)

    def list(self, project_id: str, state: TaskState | None = None) -> tuple[ResearchTask, ...]:
        sql = "SELECT * FROM task_board WHERE project_id = ?"
        params: list[object] = [project_id]
        if state is not None:
            sql += " AND state = ?"
            params.append(state.value)
        rows = self.db.query(sql + " ORDER BY seq", params)
        return tuple(self._load(row) for row in rows)

    @staticmethod
    def _in_states_sql(
        states: Collection[TaskState], only_owner: str | None
    ) -> tuple[str, tuple[object, ...]]:  # (``list`` is a method name in this class)
        """FROM/WHERE of the tasks in ``states``; with ``only_owner`` only that owner's projects
        (the join exists only then: a board on its own database has no project table)."""
        wanted = tuple(state.value for state in states)
        marks = ",".join("?" for _ in wanted)
        if only_owner is None:
            return f" FROM task_board t WHERE t.state IN ({marks})", wanted
        joined = " FROM task_board t JOIN wf_projects p ON p.id = t.project_id"
        return f"{joined} WHERE t.state IN ({marks}) AND p.owner = ?", (*wanted, only_owner)

    def in_states(
        self, states: Collection[TaskState], limit: int = 100, *, only_owner: str | None = None
    ) -> tuple[ResearchTask, ...]:
        """Tasks in one of ``states``, oldest first; of one owner's projects when given."""
        if not states:
            return ()
        sql, params = self._in_states_sql(states, only_owner)
        rows = self.db.query(f"SELECT t.*{sql} ORDER BY t.seq LIMIT ?", (*params, limit))
        return tuple(self._load(row) for row in rows)

    def count_in_states(
        self, states: Collection[TaskState], *, only_owner: str | None = None
    ) -> int:
        """How many tasks are in one of ``states``; of one owner's projects when given."""
        if not states:
            return 0
        sql, params = self._in_states_sql(states, only_owner)
        row = self.db.one(f"SELECT COUNT(*) AS n{sql}", params)
        return row["n"] if row else 0

    def state_since(self, task_ids: Collection[str]) -> dict[str, float]:
        """When each task last changed state (its latest event); tasks without one are absent."""
        ids = list(task_ids)
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.db.query(
            f"SELECT task_id, MAX(at) AS at FROM task_events WHERE task_id IN ({marks})"
            " GROUP BY task_id",
            ids,
        )
        return {row["task_id"]: row["at"] for row in rows}

    def open_tasks(self, roles: Collection[str]) -> tuple[ResearchTask, ...]:
        """In-progress tasks owned by one of ``roles``, oldest first."""
        rows = self.db.query(
            "SELECT * FROM task_board WHERE state = ? ORDER BY seq", (S.IN_PROGRESS.value,)
        )
        wanted = set(roles)
        loaded = (self._load(row) for row in rows)
        return tuple(task for task in loaded if task.owner_role in wanted)

    def ready_tasks(self, roles: Collection[str]) -> tuple[ResearchTask, ...]:
        """``open_tasks`` without the tasks that still wait for a dependency to end. A dependency
        that does not exist keeps its dependent waiting."""
        open_ = self.open_tasks(roles)
        waiting = self.waiting_for(open_)
        return tuple(task for task in open_ if not waiting[task.id])

    def waiting_for(self, tasks: Sequence[ResearchTask]) -> dict[str, tuple[Waiting, ...]]:
        """For each task, the dependencies it still waits for, in ``depends_on`` order: those not
        in ``ENDED_STATES``, an id the board has no task for included. Only an in-progress task
        waits; any other gets an empty tuple. One query for every dependency of ``tasks``."""
        waiting_tasks = [task for task in tasks if task.state is S.IN_PROGRESS]
        wanted = sorted({dep for task in waiting_tasks for dep in task.depends_on})
        deps: dict[str, ResearchTask] = {}
        if wanted:
            marks = ",".join("?" for _ in wanted)
            rows = self.db.query(f"SELECT * FROM task_board WHERE id IN ({marks})", wanted)
            deps = {row["id"]: self._load(row) for row in rows}

        def wait_on(dep_id: str) -> Waiting | None:
            dep = deps.get(dep_id)
            if dep is None:
                return Waiting(dep_id, None, None, None)
            if dep.state in ENDED_STATES:
                return None
            return Waiting(dep.id, dep.owner_role, dep.state.value, dep.deadline)

        out: dict[str, tuple[Waiting, ...]] = {task.id: () for task in tasks}
        for task in waiting_tasks:
            out[task.id] = tuple(w for w in map(wait_on, task.depends_on) if w is not None)
        return out

    def start_deadline(self, task_id: str, deadline: float) -> ResearchTask:
        """Give a task without a deadline this one; a task that has one (an audit, a retry)
        keeps it. A literature task's deadline starts when its run is claimed."""
        with self.db.transaction():
            task = self.get(task_id)
            if task.deadline is not None:
                return task
            dated = task.model_copy(update={"deadline": deadline})
            self.db.execute(
                "UPDATE task_board SET deadline = ?, data = ? WHERE id = ? AND deadline IS NULL",
                (deadline, dated.model_dump_json(), task_id),
            )
            return dated

    def expire(self, now: float) -> tuple[ResearchTask, ...]:
        """Move active tasks past their deadline to needs-attention, once per deadline. The tick
        asks every second, so it takes the write lock only when a task is due."""
        if not self._due(now):
            return ()
        expired: list[ResearchTask] = []
        with self.db.transaction():
            for row in self._due(now):  # again, in one step with the change
                event_id = f"expire:{row['id']}:{row['deadline']}"
                task, applied = self._advance(row["id"], S.NEEDS_ATTENTION, event_id, "deadline")
                if applied:
                    expired.append(task)
        return tuple(expired)

    def _due(self, now: float) -> Sequence[sqlite3.Row]:
        marks = ",".join("?" for _ in _EXPIRABLE)
        return self.db.query(
            "SELECT * FROM task_board WHERE deadline IS NOT NULL AND deadline < ? "
            f"AND state IN ({marks}) ORDER BY seq",
            [now, *(state.value for state in _EXPIRABLE)],
        )

    def end(self, task_id: str, event_id: str, reason: str) -> ResearchTask:
        """A person ends a task that needs attention, saying why. Replaying ``event_id`` returns
        the task as it is now."""
        with self.db.transaction():
            if self._seen(task_id, event_id):
                return self.get(task_id)
            self._require_attention(self.get(task_id))
            task, _ = self._advance(task_id, S.ENDED, event_id, reason)
            return task

    def retry(self, task_id: str, event_id: str) -> tuple[ResearchTask, ResearchTask]:
        """A person runs a task that needs attention again; returns (the ended task, the new one).

        The task ends (``event_id``) and a new task asks its question under ``retry_trigger``: a
        dispatcher runs each trigger once, so the old task could never run again. Both happen or
        neither; a repeat returns the same two tasks."""
        with self.db.transaction():
            old = self.get(task_id)
            trigger = retry_trigger(old)
            row = self.db.one("SELECT * FROM task_board WHERE trigger_event_id = ?", (trigger,))
            if row is not None:
                return old, self._retried_as(old, self._load(row))
            self._require_attention(old)
            deadline = None if old.deadline is None else self.clock.now() + RETRY_DEADLINE_SECONDS
            fresh = {"id": new_id("task"), "trigger_event_id": trigger, "deadline": deadline}
            new = old.model_copy(update={**fresh, "state": S.IN_PROGRESS})
            ended, _ = self._advance(old.id, S.ENDED, event_id, f"retried as {new.id}")
            return ended, self.create(new)

    @staticmethod
    def _retried_as(old: ResearchTask, found: ResearchTask) -> ResearchTask:
        """``found`` holds the retry trigger of ``old``: the task an earlier retry made, or one
        that took the trigger first (a model names its own triggers), which is refused."""
        copied = found.model_dump(exclude=_NOT_COPIED) == old.model_dump(exclude=_NOT_COPIED)
        if old.state is S.ENDED and copied:
            return found
        # says nothing about the task that holds it: it may be another project's
        raise Denied("state", "this trigger_event_id is already used", reason="trigger_id_in_use")

    @staticmethod
    def _require_attention(task: ResearchTask) -> None:
        """Only a task that needs attention waits on a person to end or retry it: one in
        ``reconcile`` waits on its compute attempt, one in ``needs_review`` on a review."""
        if task.state is not S.NEEDS_ATTENTION:
            raise Denied(
                "state",
                f"task {task.id} is {task.state.value}, not needs_attention",
                reason="task_not_needing_attention",
                params={"task_id": task.id, "state": task.state.value},
            )

    def record_revision(self, task_id: str) -> int:
        """Count one automatic revision; beyond ``max_revisions`` the task goes to the user."""
        with self.db.transaction():
            row = self.db.one("SELECT * FROM task_board WHERE id = ?", (task_id,))
            if row is None:
                raise Denied(
                    "state",
                    f"unknown task {task_id}",
                    reason="record_not_found",
                    params={"record_kind": "task", "record_id": task_id},
                )
            count = row["revisions"] + 1
            max_revisions = self._load(row).budget.max_revisions
            if count > max_revisions:
                raise Denied(
                    "budget",
                    f"revision limit reached for task {task_id}",
                    reason="budget_revision_limit",
                    params={"task_id": task_id, "max_revisions": max_revisions},
                )
            self.db.execute("UPDATE task_board SET revisions = ? WHERE id = ?", (count, task_id))
            return count

    def _advance(
        self, task_id: str, to: TaskState, event_id: str, reason: str
    ) -> tuple[ResearchTask, bool]:
        """Apply one event inside the caller's transaction; return (task, applied)."""
        if self._seen(task_id, event_id):
            return self.get(task_id), False
        task = self.get(task_id)
        self._check_transition(task, to, reason)
        moved = task.model_copy(update={"state": to})
        self.db.execute(
            "UPDATE task_board SET state = ?, data = ? WHERE id = ?",
            (to.value, moved.model_dump_json(), task_id),
        )
        self.db.execute(
            "INSERT INTO task_events VALUES (?, ?, ?, ?, ?)",
            (event_id, task_id, to.value, reason, self.clock.now()),
        )
        return moved, True

    def _seen(self, task_id: str, event_id: str) -> bool:
        """Whether ``event_id`` already advanced this task; one that advanced another is refused."""
        seen = self.db.one("SELECT task_id FROM task_events WHERE event_id = ?", (event_id,))
        if seen is None:
            return False
        if seen["task_id"] != task_id:
            raise Denied(
                "state",
                f"event {event_id} belongs to another task",
                reason="task_board_conflict",
                params={"task_id": task_id, "parent_task_id": None},
            )
        return True

    @staticmethod
    def _check_transition(task: ResearchTask, to: TaskState, reason: str) -> None:
        if task.state in TASK_TERMINAL or to not in _ALLOWED.get(task.state, frozenset()):
            raise Denied(
                "state",
                f"task {task.id}: {task.state.value} -> {to.value} not allowed",
                reason="task_transition_not_allowed",
                params={
                    "task_id": task.id,
                    "from_status": task.state.value,
                    "to_status": to.value,
                },
            )
        if (task.state, to) in _REASON_REQUIRED and not reason.strip():
            raise Denied(
                "state",
                f"task {task.id}: ending from {task.state.value} needs a reason",
                reason="task_end_needs_reason",
                params={"task_id": task.id},
            )

    def _check_depth(self, task: ResearchTask) -> None:
        if task.parent_task_id is None:
            return
        parent = self.get(task.parent_task_id)
        if parent.project_id != task.project_id:
            raise Denied(
                "state",
                "parent task belongs to another project",
                reason="task_board_conflict",
                params={"task_id": task.id, "parent_task_id": task.parent_task_id},
            )
        depth, cursor = 1, parent
        while cursor.parent_task_id is not None:
            depth += 1
            cursor = self.get(cursor.parent_task_id)
        if depth > parent.budget.max_delegation_depth:
            raise Denied(
                "budget",
                f"delegation depth {depth} exceeds the limit",
                reason="budget_depth_limit",
                params={
                    "depth": depth,
                    "max_depth": parent.budget.max_delegation_depth,
                },
            )

    @staticmethod
    def _load(row: sqlite3.Row) -> ResearchTask:
        task = ResearchTask.model_validate_json(row["data"])
        return task.model_copy(update={"state": TaskState(row["state"])})
