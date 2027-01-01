"""Runs a model role for one research task (architecture doc §5.1, §5.2).

Only a task that is in progress and owned by a model role is run, and each trigger event is run
once. A model that is unavailable, errors, refuses, is truncated or runs out of budget never
takes anything else down: the task goes to needs-attention with the reason and that is all.

A planner or researcher run counts as finished only when it delivered (a saved draft, a published
report); one that ends with only text has given up or is asking something, and the task goes to
needs-attention with that text. When a task the orchestrator delegated ends, the orchestrator gets
a follow-up task, so the round moves on without the orchestrator waiting inside its own run.

A role that reads web pages (the literature agent) never speaks to the orchestrator: the follow-up
of its task is a summary code writes from the archive, and its replies are left out of the
conversation the orchestrator is shown (design 2026-12-10, §6.5).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from growbridge import __version__
from growbridge.agents.context import task_language
from growbridge.agents.conversation import ConversationLog, clip_json
from growbridge.agents.handlers_common import bind_task
from growbridge.agents.harness import (
    AgentHarness,
    BuiltinToolLoopHarness,
    HarnessRequest,
    default_harness_registry,
)
from growbridge.agents.literature_summary import literature_summary
from growbridge.agents.llm import DEFAULT_PRICE, ModelClient, ModelReply, TokenPrice
from growbridge.agents.loop import AgentRun
from growbridge.agents.role_registry import (
    LITERATURE_DEADLINE_MARGIN as LITERATURE_DEADLINE_MARGIN,
)
from growbridge.agents.role_registry import (
    RoleRegistry,
    default_role_registry,
)
from growbridge.agents.roles import Handoff
from growbridge.agents.run_end import (
    DELIVERABLES,
    REPORT_TOOL,
    RunEnd,
    RunInterrupted,
    end_of_denied,
    end_of_error,
    end_of_run,
)
from growbridge.agents.run_ledger import RunLedger, bind_ledger
from growbridge.agents.team_specs import TeamSpec, load_team_spec
from growbridge.agents.time_limit import (
    RunDeadline,
    TimeLimitedToolset,
    deliverable_exemptions,
)
from growbridge.agents.tool_gateway import (
    AuditCallback,
    AutonomyTier,
    RunPermit,
    ToolGateway,
)
from growbridge.agents.tools import (
    PatientToolset,
    Tool,
    ToolOutcome,
    Toolset,
    WebIsolatingToolset,
    build_toolset,
)
from growbridge.agents.trace import PRE_RUN_SUFFIX, RunTrace, git_commit, sha256_json
from growbridge.archive.datacopy import copy_data_dir
from growbridge.archive.db import Database, is_busy, until_free, when_free, write_once
from growbridge.archive.ids import new_id
from growbridge.archive.models import Model, ResearchTask
from growbridge.archive.store import Archive
from growbridge.codes import checked
from growbridge.config import RoleModel
from growbridge.ports import Denied
from growbridge.research.notes import TEXT_LANGUAGE
from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import TaskBoard

log = logging.getLogger(__name__)

NAMESPACE = "dispatch"
STEPS = (
    "CREATE TABLE dispatch_claims("
    "trigger_event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, claimed_at REAL NOT NULL)",
)
INTRO = "Your task record (JSON). Do the work it describes with your tools:\n"
LEAD = default_role_registry().lead_role
HISTORY_KINDS = ("message", "reply")
HISTORY_ENTRIES = 12
HISTORY_CHARS = 1500
OUTCOME_CHARS = 6000  # the ended task's final text, handed to the follow-up in full
TOOL_INPUT_CHARS = 1500
TOOL_RESULT_CHARS = 2500
TASK_REF = "task:"
ContextOf = Callable[[ResearchTask], dict]
Prepare = Callable[[ResearchTask], Awaitable[ContextOf]]
ToolsetWrap = Callable[[Toolset], Toolset]
ChambersOf = Callable[[str], Sequence[str] | set[str] | frozenset[str] | None]
EventCallback = Callable[[str, dict[str, Any], str | None, bool], Any]
CHAMBER_REF = "chamber:"


def _unwrapped(toolset: Toolset) -> Toolset:
    return toolset


class _LastTurn:
    """The model client of one run, which keeps the last answer and the outcomes of its tools
    until the conversation takes them: a run that is stopped in between can still store them."""

    def __init__(self, client: ModelClient):
        self._client = client
        self.reply: ModelReply | None = None
        self.outcomes: list[ToolOutcome] = []

    async def create(self, **request: Any) -> ModelReply:
        reply = await self._client.create(**request)
        self.reply, self.outcomes = reply, []
        return reply

    def taken(self) -> None:
        self.reply, self.outcomes = None, []


@dataclass(frozen=True)
class TraceSettings:
    root: Path  # where trace files go (a private directory)
    data_dir: Path  # what a pre-run copy copies (absolute: relocation rewrites this prefix)
    pre_run_copies: bool = False  # only the dev workbench asks for copies; serve never does
    settings: Mapping[str, Any] | None = None  # the runtime's settings, the token left out


class ReplayedRun(Model):
    """What a replayed run was asked and how it ended."""

    user: str
    end: RunEnd


def role_price(config: RoleModel) -> TokenPrice:
    """What the cost budget is charged per token: the role's own price when it states one."""
    if config.input_per_mtok is None or config.output_per_mtok is None:
        return DEFAULT_PRICE  # only the default model and scripted provider may omit price
    return TokenPrice.from_stated(config.input_per_mtok, config.output_per_mtok)


def _watching(handler: Any, reviews: list[bool]) -> Any:
    """Wrap the report tool so this run learns whether the report needs a human review."""

    async def watched(args: Any) -> Any:
        result = handler(args)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, dict) and result.get("needs_review") is True:
            reviews.append(True)
        return result

    return watched


def delivered(role: str, outcome: ToolOutcome, *, registry: RoleRegistry | None = None) -> bool:
    """Whether a tool outcome is a deliverable of ``role``'s run."""
    wanted = registry.deliverables_for(role) if registry is not None else DELIVERABLES.get(role, {})
    if outcome.name not in wanted or outcome.is_error:
        return False
    field = wanted[outcome.name]
    if field is None:
        return True
    try:
        return json.loads(outcome.content).get(field) is True
    except (ValueError, AttributeError):
        return False


def task_message(
    task: ResearchTask,
    context: dict | None = None,
    history: Sequence[dict] = (),
    language: str = TEXT_LANGUAGE,
) -> str:
    handoff = Handoff(
        goal=task.question,
        budget=task.budget,
        trigger_event_id=task.trigger_event_id,
        correlation_id=task.correlation_id,
        constraints=task.constraints,
        evidence_refs=task.input_refs,
        expected_artifacts=task.expected_artifacts,
        parent_task_id=task.parent_task_id,
    )
    # The project id is stated: the tools ask for it, and a model left to dig it out of the
    # trigger id gets it wrong (seen with a local model on the simulator).
    record = {"task_id": task.id, "project_id": task.project_id, **handoff.model_dump(mode="json")}
    if context:  # the ids a draft must name (round, protocol version, device): never guessed
        record["context"] = context
    record["language"] = language  # the console language: the one to write for the operator
    if history:  # the conversation so far, oldest first; data, like everything in the record
        record["conversation"] = list(history)
    return INTRO + json.dumps(record, ensure_ascii=False, sort_keys=True)


def _context_from_message(user: str) -> dict[str, Any] | None:
    if not user.startswith(INTRO):
        return None
    try:
        payload = json.loads(user[len(INTRO) :])
    except ValueError:
        return None
    context = payload.get("context") if isinstance(payload, dict) else None
    return context if isinstance(context, dict) else None


def follow_up(
    task: ResearchTask, state: TaskState, outcome: str, *, lead_role: str = LEAD
) -> ResearchTask:
    """The orchestrator task that picks up after ``task`` ended in ``state``."""
    question = (
        f"The {task.owner_role} task {task.id} has ended: {state.value}. Its goal was: "
        f"{task.question}\nOutcome: {outcome}\nTell the user in a few sentences where the work "
        "stands and what they need to do next (a saved run sheet waits for their review and "
        "approval in the workbench). Read the task with get_task_status if you need its "
        "artifacts. Do not redo its work; delegate again only if something is clearly missing."
    )
    return ResearchTask(
        id=new_id("task"),
        project_id=task.project_id,
        question=question,
        owner_role=lead_role,
        budget=task.budget,
        trigger_event_id=f"followup:{task.id}",
        correlation_id=task.correlation_id,
        input_refs=(*task.input_refs, f"{TASK_REF}{task.id}"),
        language=task.language,
    )


def make_claims_table(db: Database) -> None:
    """Part of the start of the runtime: once the tick runs, a lock would refuse it."""
    db.migrate(NAMESPACE, STEPS)


def trigger_claimed(db: Database, trigger_event_id: str) -> bool:
    """Whether a run already claimed this trigger. Its task is never run here again, also when
    it is moved back to in progress. Readable without a dispatcher (the tick has none): on a
    database no dispatcher used yet, the claims table is made here, empty."""
    make_claims_table(db)
    return _has_claim(db, trigger_event_id)


def _has_claim(db: Database, trigger_event_id: str) -> bool:
    row = db.one("SELECT 1 FROM dispatch_claims WHERE trigger_event_id = ?", (trigger_event_id,))
    return row is not None


class Dispatcher:
    def __init__(
        self,
        client: ModelClient | None,
        roles: Mapping[str, RoleModel],
        tools: Mapping[str, Sequence[Tool]],
        tasks: TaskBoard,
        budget: Any,
        clock: Any,
        db: Database,
        context: ContextOf | None = None,
        conversation: ConversationLog | None = None,
        trace: TraceSettings | None = None,
        archive: Archive | None = None,  # what a literature task's follow-up is written from
        literature_available: bool = True,  # False: the orchestrator's prompt omits literature
        prepare: Prepare | None = None,  # a run's long reads, off the event loop
        tool_databases: Sequence[Database] = (),  # others the tools write to; see ``_ready``
        role_registry: RoleRegistry | None = None,
        harness: AgentHarness | str | None = None,
        team_spec: TeamSpec | str | None = None,
        chambers_for_project: ChambersOf | None = None,
        on_audit: AuditCallback | None = None,
        on_event: EventCallback | None = None,
    ):
        self.client = client
        self.roles = roles
        self.tools = tools
        self.tasks = tasks
        self.budget = budget
        self.clock = clock
        self.db = db
        self.context = context
        self.conversation = conversation
        self.trace = trace
        self.archive = archive
        self.literature_available = literature_available
        self.prepare = prepare
        self.tool_databases = tuple(tool_databases)
        resolved_spec: TeamSpec | None = None
        if isinstance(team_spec, str):
            resolved_spec = load_team_spec(team_spec)
        elif team_spec is not None:
            resolved_spec = team_spec
        self.team_spec: TeamSpec | None = resolved_spec
        if role_registry is not None:
            self.role_registry = role_registry
        elif resolved_spec is not None:
            self.role_registry = resolved_spec.to_role_registry()
        else:
            self.role_registry = default_role_registry()
        if isinstance(harness, str):
            self.harness: AgentHarness = default_harness_registry().create(harness)
        elif harness is not None:
            self.harness = harness
        else:
            self.harness = BuiltinToolLoopHarness()
        self.chambers_for_project = chambers_for_project
        self.on_audit = on_audit
        self.on_event = on_event
        self.last_permit: RunPermit | None = None
        self.last_gateway: ToolGateway | None = None
        make_claims_table(db)

    async def run_task(self, task_id: str) -> AgentRun | None:
        """Run a task that can be claimed. Its long reads (``prepare``) come before the claim:
        whatever changes meanwhile is judged after them, and nothing is awaited from the claim to
        the message the model gets, unless a lock that began right after the claim keeps the first
        call from being reserved. While another program holds the database of the claims or of the
        tasks nothing starts and None is returned: the task is offered again later."""
        context = self.context
        if self.prepare is not None:
            waiting = self._runnable(task_id)
            if waiting is None:
                return None
            if _has_claim(self.db, waiting.trigger_event_id):
                self._claim_if_free(task_id)  # never run again here: it must be able to expire
                return None
            context = await self.prepare(waiting)
        task = self._claim_if_free(task_id)
        if task is None:
            return None
        reviews: list[bool] = []
        deliveries: list[str] = []
        run: AgentRun | None = None
        trace: RunTrace | None = None
        started = self.clock.monotonic()
        try:
            user = self.message_for(task, context)
            trace = self._open_trace(task, user)
            client, wrap = (self.client, _unwrapped)
            if trace is not None:
                client = trace.client(self.client) if self.client is not None else None
                wrap = trace.toolset
            run = await self._run(
                task,
                user,
                reviews,
                deliveries,
                client=client,
                wrap=wrap,
                context_data=_context_from_message(user),
                run_trace=trace,
            )
        except Denied as exc:
            end = end_of_denied(exc)
        except Exception as exc:  # the model or its client failed; nothing else is affected
            log.exception("model run for task %s failed", task.id)
            end = end_of_error(exc)
        else:
            end = end_of_run(run, task.owner_role, reviews, deliveries, registry=self.role_registry)
        self._end_trace(trace, end, run, started)
        await self._finish(task, end)
        return run

    def _open_trace(self, task: ResearchTask, user: str) -> RunTrace | None:
        """Open the trace file and write its header; None when tracing is off or fails."""
        if self.trace is None:
            return None
        try:
            now = self.clock.now()
            trace = RunTrace.open(self.trace.root, task.id, self.clock, datetime.fromtimestamp(now))
            if trace is None:
                return None
            copy = self._pre_run_copy(trace)
            trace.begin(self._header(task, user, now, copy))
            return trace
        except Exception:
            log.exception("cannot start the model trace of task %s", task.id)
            return None

    def _pre_run_copy(self, trace: RunTrace) -> str | None:
        """Copy the data directory next to the trace when asked; the copy's name, else None."""
        if self.trace is None or not self.trace.pre_run_copies:
            return None
        target = trace.path.with_suffix(PRE_RUN_SUFFIX)
        try:
            copy_data_dir(self.trace.data_dir, target)
        except Exception:
            log.exception("cannot copy the data directory to %s", target)
            return None
        return target.name

    def _header(self, task: ResearchTask, user: str, now: float, copy: str | None) -> dict:
        role = task.owner_role
        config = self.roles.get(role)
        schemas = self.schemas_for(role)
        system = self.role_registry.system_for(role, literature=self.literature_available)
        seq = self.conversation.last_seq(task.project_id) if self.conversation else None
        return {
            "task_id": task.id,
            "project_id": task.project_id,
            "role": role,
            "role_config": config.model_dump(mode="json") if config is not None else None,
            "system": system,
            "system_sha256": sha256_json(system),
            "tools": [s["name"] for s in schemas] if schemas is not None else None,
            "tools_sha256": sha256_json(schemas) if schemas is not None else None,
            "user": user,
            "conversation_seq": seq,
            "clock_synced": getattr(self.clock, "synced", None),
            "data_dir": str(self.trace.data_dir) if self.trace else None,
            "settings": self.trace.settings if self.trace else None,
            "pre_run_copy": copy,
            "team_spec": self.team_spec.spec_id if self.team_spec is not None else "classic-5",
            "harness": self.harness.name,
            "growbridge_version": __version__,
            "git_commit": git_commit(),
            "at": now,
        }

    def _end_trace(
        self, trace: RunTrace | None, end: RunEnd, run: AgentRun | None, started: float
    ) -> None:
        if trace is None:
            return
        try:
            trace.end(
                {
                    "at": self.clock.now(),
                    "state": end.state.value,
                    "code": end.code,
                    "reason": end.reason,
                    "params": end.params,
                    "denied": end.denied,
                    "turns": run.turns if run else 0,
                    "stop_reason": run.stop_reason if run else None,
                    "input_tokens": run.input_tokens if run else 0,
                    "output_tokens": run.output_tokens if run else 0,
                    "cache_write_tokens": run.cache_write_tokens if run else 0,
                    "cache_read_tokens": run.cache_read_tokens if run else 0,
                    "cost": run.cost if run else 0.0,
                    "seconds": self.clock.monotonic() - started,
                }
            )
        except Exception:
            log.exception("cannot finish the model trace %s", trace.path)

    async def replay_run(
        self,
        task_id: str,
        client: ModelClient,
        wrap: ToolsetWrap,
        *,
        model_calls: int | None = None,
    ) -> ReplayedRun:
        """Run a task again with ``client`` and a wrapped toolset, in any state. The task is
        not claimed and not ended, but its tools really run and the run's turns are recorded,
        so this writes state: call it only on a copy of the data. A replay never reads the
        wall clock for a role's time cap: ``model_calls`` (a recorded cut by the cap) limits the
        model calls instead."""
        task = self.tasks.get(task_id)
        reviews: list[bool] = []
        deliveries: list[str] = []
        user = self.message_for(task)
        try:
            run = await self._run(
                task,
                user,
                reviews,
                deliveries,
                client=client,
                wrap=wrap,
                model_calls=model_calls,
                replaying=True,
                context_data=_context_from_message(user),
            )
        except RunInterrupted:
            raise
        except Denied as exc:
            return ReplayedRun(user=user, end=end_of_denied(exc))
        except Exception as exc:
            return ReplayedRun(user=user, end=end_of_error(exc))
        return ReplayedRun(
            user=user,
            end=end_of_run(run, task.owner_role, reviews, deliveries, registry=self.role_registry),
        )

    async def _finish(self, task: ResearchTask, end: RunEnd) -> None:
        await self._end(task, end.state, end.reason, end.said, code=end.code, params=end.params)

    def _runnable(self, task_id: str) -> ResearchTask | None:
        """The task while it is in progress and owned by a model role, else None."""
        try:
            task = self.tasks.get(task_id)
        except Denied:
            return None
        if task.state is not TaskState.IN_PROGRESS or task.owner_role not in self.role_registry:
            return None
        return task

    def _claim_if_free(self, task_id: str) -> ResearchTask | None:
        """``_claim``, or None with nothing changed while another program holds a database."""
        try:
            return self._claim(task_id)
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            log.info("task %s waits for a database another program holds", task_id)
            return None

    def _claim(self, task_id: str) -> ResearchTask | None:
        task = self._runnable(task_id)
        if task is None:
            return None
        # The board and the claims live in different databases. Both locks are taken before
        # either is written, so a lock of another program leaves neither a claim nor a deadline.
        # The board is committed first: a crash between the two leaves an early deadline, never
        # a claimed task without one.
        with self.db.transaction(wait=False), self.tasks.db.transaction(wait=False):
            task = self._start_deadline(task)
            claimed = self._claim_trigger(task)
        return task if claimed else None

    def _start_deadline(self, task: ResearchTask) -> ResearchTask:
        """A literature task's deadline starts when its run is claimed: past it,
        ``TaskBoard.expire`` hands the task to a person, so a run that died with the process
        never holds a dependent for good, while a task still queued never expires (the
        researcher's ruling, 2026-12-14). A task that has a deadline (a retry) keeps it; a task
        claimed by a version without deadlines gets one the next time it is offered."""
        config = self.roles.get(task.owner_role)
        spec = self.role_registry.find(task.owner_role)
        if spec is None or spec.deadline_margin is None or task.deadline is not None:
            return task
        if config is None or config.max_seconds is None:
            return task
        at = self.clock.now() + config.max_seconds + spec.deadline_margin
        return self.tasks.start_deadline(task.id, at)

    def claimed(self, task: ResearchTask) -> bool:
        """Whether a run already claimed this task's trigger (``trigger_claimed``)."""
        return trigger_claimed(self.db, task.trigger_event_id)

    def _claim_trigger(self, task: ResearchTask) -> bool:
        """Record the trigger before the model runs; a crash afterwards is never re-run here
        (``TaskBoard.expire`` hands the open task to the user at its deadline)."""
        with self.db.transaction():
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO dispatch_claims VALUES (?, ?, ?)",
                (task.trigger_event_id, task.id, self.clock.now()),
            )
            return cursor.rowcount == 1

    def _allowed_chambers_for(
        self,
        task: ResearchTask,
        context_data: Mapping[str, Any] | None,
    ) -> frozenset[str] | None:
        """Resolve authoritative chamber allowlist for ``RunPermit``.

        Model-authored ``chamber:`` refs in ``task.input_refs`` may ONLY narrow an already
        authoritative ``project_allowed`` set; they can never create or widen a chamber grant.
        """
        explicit_refs = frozenset(
            ref.removeprefix(CHAMBER_REF).strip()
            for ref in task.input_refs
            if ref.startswith(CHAMBER_REF) and ref.removeprefix(CHAMBER_REF).strip()
        )
        project_allowed: frozenset[str] | None = None
        if self.chambers_for_project is not None:
            resolved = self.chambers_for_project(task.project_id)
            if resolved is not None:
                project_allowed = frozenset(str(c) for c in resolved if str(c).strip())
        elif isinstance(context_data, Mapping):
            raw = context_data.get("allowed_chambers")
            if raw is None:
                raw = context_data.get("chambers")
            if isinstance(raw, Sequence) and not isinstance(raw, str):
                project_allowed = frozenset(str(c) for c in raw if str(c).strip())

        if project_allowed is None:
            return None
        if explicit_refs:
            return explicit_refs & project_allowed
        return project_allowed

    def _autonomy_tier_for(self, role: str) -> AutonomyTier:
        if self.team_spec is not None and role in self.team_spec.roles:
            return self.team_spec.role(role).autonomy_tier
        return AutonomyTier.L0

    def _issue_permit(
        self,
        task: ResearchTask,
        role: str,
        base: Toolset,
        *,
        context_data: Mapping[str, Any] | None,
    ) -> RunPermit:
        spec_label = self.team_spec.spec_id if self.team_spec is not None else "classic-5"
        return RunPermit.issue(
            project_id=task.project_id,
            task_id=task.id,
            role=role,
            tool_allowlist=base.names,
            allowed_chambers=self._allowed_chambers_for(task, context_data),
            autonomy_tier=self._autonomy_tier_for(role),
            reads_web=self.role_registry.is_web_reading(role),
            team_spec=spec_label,
            exempt_from_deadline=deliverable_exemptions(role, base, registry=self.role_registry),
        )

    async def _run(
        self,
        task: ResearchTask,
        user: str,
        reviews: list[bool],
        deliveries: list[str],
        *,
        client: ModelClient | None,
        wrap: ToolsetWrap,
        model_calls: int | None = None,
        replaying: bool = False,
        context_data: Mapping[str, Any] | None = None,
        run_trace: RunTrace | None = None,
    ) -> AgentRun:
        role = task.owner_role
        config = self.roles.get(role)
        if config is None:
            raise Denied(
                "model_role",
                f"no model configured for role {role!r}",
                reason="no_model",
                params={"role": role},
            )
        # one deadline for the check between turns and the gate inside a turn
        deadline = self._deadline(config, model_calls, replaying)
        base = self._toolset(role, config, reviews)
        limited = (
            TimeLimitedToolset(
                base,
                deadline,
                deliverable_exemptions(role, base, registry=self.role_registry),
            )
            if deadline is not None
            else base
        )
        last = _LastTurn(client) if client is not None else None
        ledger = RunLedger()  # what this run searched and read, learnt from its own results

        def on_tool_end(outcome: ToolOutcome) -> None:
            if last is not None:
                last.outcomes.append(outcome)
            # Track RunLedger and verified deliverables at the tool boundary so every harness
            # (built-in or external) gets server-enforced accounting without trusting self-reports.
            ledger.record_outcome(outcome)
            if delivered(role, outcome, registry=self.role_registry):
                deliveries.append(outcome.name)

        gateway: ToolGateway | None = None
        web_guard: WebIsolatingToolset | None = None
        permit = self._issue_permit(task, role, base, context_data=context_data)
        self.last_permit = permit
        if replaying:
            # Replay wraps a gateway over ``limited`` so gate refusals match live recordings.
            replay_gw = ToolGateway(limited, permit, clock=self.clock, budget=None)
            web_guard = WebIsolatingToolset(wrap(replay_gw))
            toolset: Any = PatientToolset(web_guard, self._ready, on_tool_end)
        else:

            def on_gateway_outcome(
                name: str,
                raw_input: Any,
                outcome: ToolOutcome,
                started_at: float,
                seconds: float,
            ) -> None:
                on_tool_end(outcome)
                if run_trace is not None:
                    run_trace.record_tool(
                        name,
                        raw_input,
                        outcome,
                        external=base.external(name),
                        at=started_at,
                        seconds=seconds,
                    )

            patient_inner = PatientToolset(limited, self._ready, lambda _outcome: None)
            gateway = ToolGateway(
                patient_inner,
                permit,
                clock=self.clock,
                budget=None,
                on_audit=self.on_audit,
                on_outcome=on_gateway_outcome,
                ledger=ledger,
            )
            self.last_gateway = gateway
            toolset = gateway

        async def observe(reply: ModelReply, outcomes: list[ToolOutcome]) -> None:
            if last is not None:
                last.taken()
            await self._record_turn(task, reply, outcomes)

        request = HarnessRequest(
            task=task,
            role=role,
            role_config=config,
            system=self.role_registry.system_for(role, literature=self.literature_available),
            user=user,
            toolset=toolset,
            budget=self.budget,
            project_id=task.project_id,
            client=last,
            context=context_data,
            price=role_price(config),
            max_turns=config.max_calls,
            deadline=deadline,
            out_of_time=self._out_of_time(model_calls, deadline),
            observe=observe,
            replaying=replaying,
        )
        # the tools learn their task and ledger here, never from model output
        with bind_task(task.id), bind_ledger(ledger):
            try:
                result = await self.harness.run(request)
            except asyncio.CancelledError:
                self._keep_last_turn(task, last)
                raise
            finally:
                if gateway is not None:
                    gateway.close()
        run = result.to_agent_run()
        restricted_latched = (
            gateway.web_restricted
            if gateway is not None
            else bool(web_guard and web_guard.restricted)
        )
        if restricted_latched and not run.web_restricted:
            run = run.model_copy(update={"web_restricted": True})
        return run

    async def _ready(self) -> None:
        """Before each tool call: until no other program holds a database that the tools or the
        records after them write to."""
        await until_free(self.db, self.tasks.db, *self.tool_databases)

    def _keep_last_turn(self, task: ResearchTask, last: _LastTurn | None) -> None:
        """A run is being stopped: the answer that no record holds yet gets one try."""
        if last is None:
            return
        reply, outcomes = last.reply, last.outcomes
        if reply is None or self.conversation is None:
            return
        if (asked := len(reply.tool_calls)) > len(outcomes):
            ended = len(outcomes)
            log.warning("task %s stopped after %d of %d tool calls", task.id, ended, asked)
        write_once(
            self.conversation.db,
            lambda: self._add_turn(task, reply, outcomes),
            f"the last answer of task {task.id} and the records of its {len(outcomes)} tool calls",
        )

    def _deadline(
        self, config: RoleModel, model_calls: int | None, replaying: bool
    ) -> RunDeadline | None:
        """The run's wall-clock deadline; none in a replay, which ends by the recorded count."""
        if model_calls is not None or replaying or config.max_seconds is None:
            return None
        return RunDeadline.start(self.clock, config.max_seconds)

    @staticmethod
    def _out_of_time(
        model_calls: int | None, deadline: RunDeadline | None
    ) -> Callable[[int], bool] | None:
        if model_calls is not None:
            return lambda turn: turn > model_calls
        if deadline is None:
            return None
        return lambda turn: deadline.passed()

    def schemas_for(self, role: str) -> list[dict] | None:
        """The tool definitions a run of ``role`` is offered; ``None`` when the role has no
        model configured or its tool list cannot be built. Calls no handler."""
        config = self.roles.get(role)
        if config is None:
            return None
        try:
            return self._toolset(role, config, []).schemas()
        except Denied:
            return None

    def message_for(self, task: ResearchTask, context_of: ContextOf | None = None) -> str:
        """The run's first message. ``context_of`` is what ``prepare`` gave; without it the
        dispatcher's own ``context`` reads everything at once, which only a replay may do."""
        context_of = context_of or self.context
        context = context_of(task) if context_of is not None else None
        history: list[dict] = []
        if self.conversation is not None and self.role_registry.is_lead(task.owner_role):
            entries = self.conversation.recent(
                task.project_id,
                HISTORY_KINDS,
                HISTORY_ENTRIES + 1,
                skip_roles=tuple(sorted(self.role_registry.web_reading_roles)),
            )
            history = [
                {"role": e.role, "text": e.text[:HISTORY_CHARS]}
                for e in entries
                if e.task_id != task.id
            ][-HISTORY_ENTRIES:]
        return task_message(task, context, history, task_language(task, self.tasks))

    async def _record(self, task: ResearchTask, add: Callable[[], None], what: str) -> None:
        """Store the conversation entries ``add`` writes, all in one transaction, once no other
        program holds the database."""
        if self.conversation is None:
            return
        try:
            await when_free(self.conversation.db, add, what)
        except Exception:  # the record is for reading; it never stops a run
            log.exception("conversation entries for task %s failed", task.id)

    def _add(self, task: ResearchTask, kind: Any, text: str, **detail: Any) -> None:
        self.conversation.add(task.project_id, task.owner_role, kind, text, task.id, detail)

    def _emit_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        project_id: str | None,
        *,
        needs_you: bool = False,
    ) -> None:
        """Notify an injected event sink (e.g. workbench SSE) without breaking the model run."""
        if self.on_event is None:
            return
        try:
            self.on_event(event_type, payload, project_id, needs_you)
        except Exception:
            log.exception("event callback for %s failed", event_type)

    async def _record_turn(
        self, task: ResearchTask, reply: ModelReply, outcomes: list[ToolOutcome]
    ) -> None:
        what = f"an answer of task {task.id} and the records of its {len(outcomes)} tool calls"
        await self._record(task, lambda: self._add_turn(task, reply, outcomes), what)
        if reply.text.strip() or outcomes:
            self._emit_event(
                "bot.state",
                {
                    "role": task.owner_role,
                    "task_id": task.id,
                    "state": task.state.value,
                    "final": not reply.tool_calls,
                    "has_reply": bool(reply.text.strip()),
                    "tool_count": len(outcomes),
                },
                task.project_id,
            )

    def _add_turn(
        self, task: ResearchTask, reply: ModelReply, outcomes: Sequence[ToolOutcome]
    ) -> None:
        if reply.text.strip():
            self._add(task, "reply", reply.text.strip(), final=not reply.tool_calls)
        for call, outcome in zip(reply.tool_calls, outcomes, strict=False):
            self._add(
                task,
                "tool",
                call.name,
                input=clip_json(call.input, TOOL_INPUT_CHARS),
                is_error=outcome.is_error,
                result=outcome.content[:TOOL_RESULT_CHARS],
            )

    def _toolset(self, role: str, config: RoleModel, reviews: list[bool]) -> Toolset:
        tools = [
            replace(tool, handler=_watching(tool.handler, reviews))
            if tool.name == REPORT_TOOL
            else tool
            for tool in self.tools.get(role, ())
        ]
        return build_toolset(role, tools, config.tools, registry=self.role_registry)

    async def _end(
        self,
        task: ResearchTask,
        state: TaskState,
        reason: str,
        said: str = "",
        *,
        code: str,
        params: Mapping[str, object] | None = None,
    ) -> None:
        """Move the task out of in progress, say so in the conversation (the English reason, and
        the code and params the console shows it by) and, for a task the orchestrator delegated,
        hand the next step back to it. The end and the follow-up are one transaction, which waits
        for a program that holds the task database: the trigger is claimed, so no later run could
        make up for them."""
        after: ResearchTask | None = None
        lead = None if self.role_registry.is_lead(task.owner_role) else self._delegating_lead(task)
        if lead is not None:
            after = follow_up(
                task,
                state,
                self._outcome(task, state, said, reason),
                lead_role=lead,
            )
        detail = checked("chat_end", code, params or {})

        def store() -> tuple[bool, str | None]:
            if not self._move(task, state, reason):
                return False, None
            return True, self._hand_back(task, after)

        def add(created: str | None) -> None:
            self._add(task, "status", state.value, reason=reason, code=code, params=detail)
            if created is not None:
                self._add(task, "status", "follow_up", task_id=created)

        what = f"the end of task {task.id} ({state.value}) and its follow-up"
        told = f"the conversation entries of the end of task {task.id}"
        try:
            moved, created = await when_free(self.tasks.db, store, what)
        except asyncio.CancelledError:  # the last try may have stored the end
            if self.conversation is not None and self._ended_as(task, state):
                stored = self._stored_id(after)
                write_once(self.conversation.db, lambda: add(stored), told)
            raise
        if moved:
            await self._record(task, lambda: add(created), told)
            self._emit_event(
                "bot.state",
                {
                    "role": task.owner_role,
                    "task_id": task.id,
                    "state": state.value,
                    "code": code,
                    "follow_up_task_id": created,
                },
                task.project_id,
                needs_you=state in (TaskState.NEEDS_ATTENTION, TaskState.NEEDS_REVIEW),
            )

    def _hand_back(self, task: ResearchTask, after: ResearchTask | None) -> str | None:
        """Create the follow-up task; its id, or None when there is none."""
        if after is None:
            return None
        try:
            return self.tasks.create(after).id
        except Denied:
            log.exception("no follow-up for task %s", task.id)
            return None

    def _ended_as(self, task: ResearchTask, state: TaskState) -> bool:
        try:
            return self.tasks.get(task.id).state is state
        except (Denied, sqlite3.Error):
            return False

    def _stored_id(self, after: ResearchTask | None) -> str | None:
        """The id of the follow-up if it is on the board."""
        if after is None:
            return None
        return after.id if self._ended_as(after, TaskState.IN_PROGRESS) else None

    def _outcome(self, task: ResearchTask, state: TaskState, said: str, reason: str) -> str:
        """What the follow-up says of the ended task: its last words (or why it stopped), but
        for a role that reads web pages a summary code wrote; its words and reason never. When
        the archive cannot be read, that summary names the state alone, so the follow-up is still
        written."""
        if not self.role_registry.is_web_reading(task.owner_role):
            return (said or reason)[:OUTCOME_CHARS]
        try:
            return literature_summary(self.archive, task, state)
        except Exception:
            log.exception("literature summary of task %s counted nothing", task.id)
            return literature_summary(None, task, state)

    def _delegating_lead(self, task: ResearchTask) -> str | None:
        if task.parent_task_id is None:
            return None
        try:
            parent_role = self.tasks.get(task.parent_task_id).owner_role
        except Denied:
            return None
        if self.role_registry.is_lead(parent_role) or self.role_registry.can_delegate(
            parent_role, task.owner_role
        ):
            return parent_role
        return None

    def _move(self, task: ResearchTask, state: TaskState, reason: str) -> bool:
        """Move the task from in progress; a task someone else already moved stays where it is."""
        try:
            if self.tasks.get(task.id).state is not TaskState.IN_PROGRESS:
                return False
            event = f"dispatch:{task.trigger_event_id}:{state.value}"
            self.tasks.transition(task.id, state, event, reason)
        except Denied:
            log.exception("task %s could not move to %s", task.id, state.value)
            return False
        return True
