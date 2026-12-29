"""Unified ``ToolGateway`` (in-process + ephemeral loopback MCP) with immutable ``RunPermit``.

Every model harness—built-in or external—invokes DiAGRI tools through the same 7-step enforcement
pipeline:
  1. Permit validity, revocation, and monotonic deadline check.
  2. Tool allowlist and ``CONTROL_TOOLS`` blacklist denial.
  3. Chamber, project, and task scope validation.
  4. Web-read isolation latch and input validation.
  5. Budget and tool-call quota check.
  6. Underlying tool execution (with server-side task binding).
  7. Full audit recording (timing, clipped summaries, and outcome status).

For out-of-process or SDK-based harnesses, ``LoopbackMCPGatewayServer`` exposes this exact gateway
over a single-run ``127.0.0.1`` loopback HTTP JSON-RPC 2.0 MCP endpoint guarded by a one-time
high-entropy bearer token stored server-side only as its SHA-256 digest and verified in constant
time. Closing the server immediately aborts active clients, revokes the permit, and wipes the
token digest.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from growbridge.agents.handlers_common import bind_permit, bind_task, bound_task_id
from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.agents.run_ledger import bind_ledger, current_ledger
from growbridge.agents.tools import ToolOutcome
from growbridge.archive.ids import new_id
from growbridge.archive.models import Model
from growbridge.ports import Denied

log = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
MCP_PATH = "/mcp"
MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_MCP_BODY_BYTES = 1024 * 1024  # 1 MiB
SUMMARY_CHARS = 300
SERVER_CLOSE_TIMEOUT_S = 0.5

_CHAMBER_SINGLE_KEYS = frozenset({"chamber_id", "device_id"})
_CHAMBER_LIST_KEYS = frozenset({"chamber_ids", "chambers", "device_ids"})
# Orchestrator status queries legitimately inspect delegated child/predecessor task IDs
# (enforced by handlers_orchestrator._visible_task unless visible_task_ids is explicitly pinned).
_CHILD_TASK_QUERY_TOOLS = frozenset({"get_task_status"})
_SETPOINT_WRITE_TOOLS = frozenset({"propose_or_apply_sim_setpoint"})


class AutonomyTier(StrEnum):
    """Autonomy level granted to a run permit (PR #246 §5.6)."""

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class _SystemMonotonicClock:
    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()


_SYSTEM_CLOCK = _SystemMonotonicClock()


def _sha256_bytes(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _clip_summary(value: Any, limit: int = SUMMARY_CHARS) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            text = repr(value)
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _extract_chamber_ids(node: Any) -> set[str]:
    """Recursively collect chamber/device IDs referenced anywhere in tool arguments.

    Handles scalar string fields, sequences containing strings or nested objects, and mappings
    keyed by chamber IDs (e.g. ``{"chambers": {"CH-99": {...}}}`` or
    ``{"chambers": [{"chamber_id": "CH-99"}]}``).
    """
    found: set[str] = set()
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key in _CHAMBER_SINGLE_KEYS:
                if isinstance(value, str):
                    if value.strip():
                        found.add(value.strip())
                else:
                    found.update(_extract_chamber_ids(value))
            elif key in _CHAMBER_LIST_KEYS:
                if isinstance(value, str):
                    if value.strip():
                        found.add(value.strip())
                elif isinstance(value, Mapping):
                    for sub_key, sub_val in value.items():
                        if isinstance(sub_key, str) and sub_key.strip():
                            found.add(sub_key.strip())
                        found.update(_extract_chamber_ids(sub_val))
                elif isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
                    for item in value:
                        if isinstance(item, str):
                            if item.strip():
                                found.add(item.strip())
                        else:
                            found.update(_extract_chamber_ids(item))
                else:
                    found.update(_extract_chamber_ids(value))
            else:
                found.update(_extract_chamber_ids(value))
    elif isinstance(node, list | tuple | set | frozenset):
        for item in node:
            found.update(_extract_chamber_ids(item))
    return found


@dataclass(frozen=True)
class RunPermit:
    """Immutable per-run authorization permit issued to a ``ToolGateway``."""

    run_id: str
    project_id: str
    task_id: str
    role: str
    tool_allowlist: frozenset[str]
    allowed_chambers: frozenset[str] | None = None
    autonomy_tier: AutonomyTier | str = AutonomyTier.L0
    budget_usd_cap: float | None = None
    max_tool_calls: int | None = None
    deadline_monotonic: float | None = None
    reads_web: bool = False
    team_spec: str = "classic-5"
    exempt_from_deadline: frozenset[str] = frozenset()
    visible_task_ids: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(self.role, str) or not self.role.strip():
            raise ValueError("role must be a non-empty string")
        tier = (
            self.autonomy_tier
            if isinstance(self.autonomy_tier, AutonomyTier)
            else AutonomyTier(str(self.autonomy_tier))
        )
        object.__setattr__(self, "autonomy_tier", tier)
        allowlist = frozenset(str(name) for name in self.tool_allowlist)
        object.__setattr__(self, "tool_allowlist", allowlist)
        if self.allowed_chambers is not None:
            object.__setattr__(
                self,
                "allowed_chambers",
                frozenset(str(cid) for cid in self.allowed_chambers),
            )
        object.__setattr__(
            self,
            "exempt_from_deadline",
            frozenset(str(name) for name in self.exempt_from_deadline),
        )
        if self.visible_task_ids is not None:
            object.__setattr__(
                self,
                "visible_task_ids",
                frozenset(str(tid) for tid in self.visible_task_ids),
            )
        if self.budget_usd_cap is not None:
            if (
                isinstance(self.budget_usd_cap, bool)
                or not isinstance(self.budget_usd_cap, int | float)
                or not math.isfinite(float(self.budget_usd_cap))
                or float(self.budget_usd_cap) < 0.0
            ):
                raise ValueError("budget_usd_cap must be a finite non-negative number")
            object.__setattr__(self, "budget_usd_cap", float(self.budget_usd_cap))
        if self.max_tool_calls is not None:
            if (
                isinstance(self.max_tool_calls, bool)
                or not isinstance(self.max_tool_calls, int)
                or self.max_tool_calls < 0
            ):
                raise ValueError("max_tool_calls must be a non-negative integer")
        if self.deadline_monotonic is not None:
            if (
                isinstance(self.deadline_monotonic, bool)
                or not isinstance(self.deadline_monotonic, int | float)
                or not math.isfinite(float(self.deadline_monotonic))
            ):
                raise ValueError("deadline_monotonic must be a finite float")
            object.__setattr__(self, "deadline_monotonic", float(self.deadline_monotonic))

    @classmethod
    def issue(
        cls,
        *,
        project_id: str,
        task_id: str,
        role: str,
        tool_allowlist: Sequence[str] | set[str] | frozenset[str],
        allowed_chambers: Sequence[str] | set[str] | frozenset[str] | None = None,
        autonomy_tier: AutonomyTier | str = AutonomyTier.L0,
        budget_usd_cap: float | None = None,
        max_tool_calls: int | None = None,
        deadline_monotonic: float | None = None,
        reads_web: bool = False,
        team_spec: str = "classic-5",
        exempt_from_deadline: Sequence[str] | set[str] | frozenset[str] = (),
        visible_task_ids: Sequence[str] | set[str] | frozenset[str] | None = None,
        run_id: str | None = None,
    ) -> RunPermit:
        """Issue a validated ``RunPermit``, refusing any ``CONTROL_TOOLS`` upfront."""
        allow_set = frozenset(str(name) for name in tool_allowlist)
        forbidden = allow_set & CONTROL_TOOLS
        if forbidden:
            first = sorted(forbidden)[0]
            raise Denied(
                "model_role",
                f"permit for role {role!r} may not include control tool {first!r}",
                reason="tool_not_allowed",
                params={"role": role},
            )
        chambers = (
            None if allowed_chambers is None else frozenset(str(cid) for cid in allowed_chambers)
        )
        visible = (
            None if visible_task_ids is None else frozenset(str(tid) for tid in visible_task_ids)
        )
        return cls(
            run_id=run_id or new_id("run"),
            project_id=project_id,
            task_id=task_id,
            role=role,
            tool_allowlist=allow_set,
            allowed_chambers=chambers,
            autonomy_tier=autonomy_tier,
            budget_usd_cap=budget_usd_cap,
            max_tool_calls=max_tool_calls,
            deadline_monotonic=deadline_monotonic,
            reads_web=reads_web,
            team_spec=team_spec,
            exempt_from_deadline=frozenset(str(name) for name in exempt_from_deadline),
            visible_task_ids=visible,
        )


class GatewayAuditEntry(Model):
    """Structured audit record written for every gateway call (allowed, error, or denied)."""

    seq: int
    run_id: str
    task_id: str
    project_id: str
    role: str
    team_spec: str
    tool_name: str
    status: Literal["ok", "tool_error", "denied"]
    denial_code: str | None = None
    step_failed: int | None = None
    duration_ms: float
    arguments_summary: str
    result_summary: str
    web_restricted_after: bool
    timestamp: float


AuditCallback = Callable[[GatewayAuditEntry], None]
OutcomeCallback = Callable[[str, Any, ToolOutcome, float, float], None]


def _refusal(name: str, code: str, message: str) -> ToolOutcome:
    return ToolOutcome(name=name, content=f"Error: denied ({code}): {message}", is_error=True)


class ToolGateway:
    """Unified 7-step tool enforcement gateway over a DiAGRI toolset.

    Serializes tool calls with an ``asyncio.Lock`` so concurrent MCP clients cannot race on the
    web-isolation latch, budget checks, or audit ordering.
    """

    def __init__(
        self,
        toolset: Any,
        permit: RunPermit,
        *,
        clock: Any = None,
        budget: Any = None,
        on_audit: AuditCallback | None = None,
        on_outcome: OutcomeCallback | None = None,
        ledger: Any = None,
    ) -> None:
        self._toolset = toolset
        self.permit = permit
        self._clock = clock if clock is not None else _SYSTEM_CLOCK
        self._budget = budget
        self._on_audit = on_audit
        self._on_outcome = on_outcome
        self._ledger = ledger
        self._call_lock = asyncio.Lock()
        self._revoked = False
        self._revoke_reason = ""
        self._closed = False
        self._web_restricted = False
        self._tool_calls_used = 0
        self._spent_usd = 0.0
        self._audit: list[GatewayAuditEntry] = []

    @property
    def role(self) -> str:
        return self.permit.role

    @property
    def revoked(self) -> bool:
        return self._revoked

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def active(self) -> bool:
        return not self._revoked and not self._closed

    @property
    def web_restricted(self) -> bool:
        return self._web_restricted

    @property
    def restricted(self) -> bool:
        """Alias matching ``WebIsolatingToolset.restricted``."""
        return self._web_restricted

    @property
    def tool_calls_used(self) -> int:
        return self._tool_calls_used

    @property
    def spent_usd(self) -> float:
        return self._spent_usd

    @property
    def audit_log(self) -> tuple[GatewayAuditEntry, ...]:
        return tuple(self._audit)

    def revoke(self, reason: str = "permit revoked") -> None:
        """Immediately revoke the run permit; all future calls are refused at Step 1."""
        self._revoked = True
        self._revoke_reason = reason

    def close(self) -> None:
        """Close the gateway and revoke its permit immediately."""
        self._closed = True
        self._revoked = True
        if not self._revoke_reason:
            self._revoke_reason = "gateway closed"

    def record_spend(self, cost_usd: float) -> None:
        """Record model/tool spend in USD so Step 5 enforces ``permit.budget_usd_cap``."""
        if cost_usd < 0 or not math.isfinite(cost_usd):
            raise ValueError("cost_usd must be a finite non-negative number")
        self._spent_usd += float(cost_usd)

    def _is_expired(self, name: str | None = None) -> bool:
        if self.permit.deadline_monotonic is None:
            return False
        if name is not None and name in self.permit.exempt_from_deadline:
            return False
        return float(self._clock.monotonic()) >= self.permit.deadline_monotonic

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in self._toolset.names
            if name in self.permit.tool_allowlist
            and name not in CONTROL_TOOLS
            and (self.permit.reads_web or not self._toolset.reads_web(name))
        )

    def schemas(self, restricted: bool = False) -> list[dict[str, Any]]:
        """Visible tool schemas permitted by this ``RunPermit`` and current web-isolation state."""
        if not self.active:
            return []
        effective_restricted = restricted or self._web_restricted
        allowed = set(self.names)
        return [
            schema
            for schema in self._toolset.schemas(restricted=effective_restricted)
            if schema["name"] in allowed
        ]

    def list_tools(self) -> list[dict[str, Any]]:
        """Alias for ``schemas()`` matching the gateway session protocol."""
        return self.schemas()

    def reads_web(self, name: str) -> bool:
        if name not in self.permit.tool_allowlist or name in CONTROL_TOOLS:
            return False
        return bool(self._toolset.reads_web(name))

    def external(self, name: str) -> bool:
        if name not in self.permit.tool_allowlist or name in CONTROL_TOOLS:
            return False
        return bool(self._toolset.external(name))

    def _check_budget(self) -> tuple[str, str] | None:
        if (
            self.permit.max_tool_calls is not None
            and self._tool_calls_used >= self.permit.max_tool_calls
        ):
            return (
                "tool_call_quota_exceeded",
                f"tool call quota ({self.permit.max_tool_calls}) exhausted",
            )
        if self.permit.budget_usd_cap is not None and self._spent_usd >= self.permit.budget_usd_cap:
            return (
                "budget_cap_exceeded",
                f"run budget cap (${self.permit.budget_usd_cap:.4f}) reached",
            )
        if self._budget is not None and self.permit.project_id:
            # Support both CallBudget directly and PatientBudget(CallBudget) wrappers
            inner_budget = getattr(self._budget, "budget", self._budget)
            usage_fn = getattr(inner_budget, "usage", None)
            if callable(usage_fn):
                usage = usage_fn(self.permit.project_id)
                if usage is not None and usage.used_cost >= usage.max_cost:
                    return (
                        "budget_cap_exceeded",
                        f"project cost budget exhausted for {self.permit.project_id}",
                    )
        return None

    def _task_id_allowed(self, tool_name: str, arg_task: str) -> bool:
        if arg_task == self.permit.task_id:
            return True
        if tool_name in _CHILD_TASK_QUERY_TOOLS:
            if self.permit.visible_task_ids is None:
                return True
            return arg_task in self.permit.visible_task_ids
        return False

    def _preflight(
        self, name: str, raw_input: Any, restricted: bool
    ) -> tuple[int, str, ToolOutcome] | None:
        """Execute Steps 1..5 without invoking the underlying tool handler.

        Returns ``(step_number, denial_code, ToolOutcome)`` on refusal, or ``None`` if admitted.
        """
        # Step 1: Permit validity / revocation / expiry
        if self._closed:
            return (
                1,
                "permit_closed",
                _refusal(name, "permit_closed", "run permit has been closed"),
            )
        if self._revoked:
            msg = self._revoke_reason or "run permit has been revoked"
            return 1, "permit_revoked", _refusal(name, "permit_revoked", msg)
        if self._is_expired(name):
            return (
                1,
                "permit_expired",
                _refusal(name, "permit_expired", "run permit deadline has passed"),
            )

        # Step 2: Tool allowlist, CONTROL_TOOLS denial, and permit autonomy_tier enforcement
        if name in CONTROL_TOOLS:
            return (
                2,
                "control_tool_forbidden",
                _refusal(name, "control_tool_forbidden", f"control tool {name!r} is forbidden"),
            )
        if name in _SETPOINT_WRITE_TOOLS:
            if self.permit.autonomy_tier is AutonomyTier.L0:
                return (
                    2,
                    "autonomy_tier_l0",
                    _refusal(
                        name,
                        "autonomy_tier_l0",
                        f"permit autonomy_tier is L0 (suggest-only): {name!r} is not permitted",
                    ),
                )
            if self.permit.autonomy_tier is AutonomyTier.L3:
                return (
                    2,
                    "autonomy_tier_l3_forbidden",
                    _refusal(
                        name,
                        "autonomy_tier_l3_forbidden",
                        "L3 stage autonomy is forbidden under D-sim-ai-setpoint-autonomy",
                    ),
                )
        if name not in self.permit.tool_allowlist:
            return (
                2,
                "tool_not_allowed",
                _refusal(
                    name,
                    "tool_not_allowed",
                    f"tool {name!r} is not in permit allowlist for role {self.permit.role!r}",
                ),
            )
        if name not in self._toolset.names:
            return (
                2,
                "tool_unavailable",
                _refusal(name, "tool_unavailable", f"tool {name!r} is not registered in toolset"),
            )

        # Step 3: Chamber, project, and task scope validation
        if isinstance(raw_input, Mapping):
            arg_project = raw_input.get("project_id")
            if (
                self.permit.project_id
                and isinstance(arg_project, str)
                and arg_project != self.permit.project_id
            ):
                return (
                    3,
                    "project_out_of_scope",
                    _refusal(
                        name,
                        "project_out_of_scope",
                        f"project {arg_project!r} is outside permit scope",
                    ),
                )
            arg_task = raw_input.get("task_id")
            if (
                self.permit.task_id
                and isinstance(arg_task, str)
                and not self._task_id_allowed(name, arg_task)
            ):
                return (
                    3,
                    "task_out_of_scope",
                    _refusal(
                        name,
                        "task_out_of_scope",
                        f"task {arg_task!r} is outside permit scope",
                    ),
                )
        if self.permit.allowed_chambers is not None:
            referenced = _extract_chamber_ids(raw_input)
            disallowed = sorted(referenced - self.permit.allowed_chambers)
            if disallowed:
                return (
                    3,
                    "chamber_out_of_scope",
                    _refusal(
                        name,
                        "chamber_out_of_scope",
                        f"chamber(s) {disallowed} are outside permit allowed_chambers",
                    ),
                )

        # Step 4: Web-read isolation latch & input validation
        if self._toolset.reads_web(name) and not self.permit.reads_web:
            return (
                4,
                "web_read_not_permitted",
                _refusal(
                    name,
                    "web_read_not_permitted",
                    f"tool {name!r} reads web content but permit.reads_web is False",
                ),
            )
        effective_restricted = restricted or self._web_restricted
        if effective_restricted:
            visible_restricted = {s["name"] for s in self._toolset.schemas(restricted=True)}
            if name not in visible_restricted:
                return (
                    4,
                    "web_isolation_restricted",
                    _refusal(
                        name,
                        "web_isolation_restricted",
                        f"tool {name!r} is not available "
                        "(blocked after web content was read in this run)",
                    ),
                )
        gate_error = self._toolset.gate(name, raw_input, restricted=effective_restricted)
        if gate_error is not None:
            return 4, "invalid_input", gate_error

        # Step 5: Budget / quota check
        budget_issue = self._check_budget()
        if budget_issue is not None:
            code, msg = budget_issue
            return 5, code, _refusal(name, code, msg)

        return None

    def gate(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome | None:
        """Dry-run Steps 1..5 without executing the tool or recording an audit entry."""
        denied = self._preflight(name, raw_input, restricted)
        return denied[2] if denied is not None else None

    def _record_audit(
        self,
        *,
        tool_name: str,
        status: Literal["ok", "tool_error", "denied"],
        denial_code: str | None,
        step_failed: int | None,
        started_mono: float,
        raw_input: Any,
        outcome: ToolOutcome,
    ) -> GatewayAuditEntry:
        duration_ms = round((time.perf_counter() - started_mono) * 1000.0, 3)
        entry = GatewayAuditEntry(
            seq=len(self._audit) + 1,
            run_id=self.permit.run_id,
            task_id=self.permit.task_id,
            project_id=self.permit.project_id,
            role=self.permit.role,
            team_spec=self.permit.team_spec,
            tool_name=tool_name,
            status=status,
            denial_code=denial_code,
            step_failed=step_failed,
            duration_ms=duration_ms,
            arguments_summary=_clip_summary(raw_input),
            result_summary=_clip_summary(outcome.content),
            web_restricted_after=self._web_restricted,
            timestamp=float(self._clock.now()),
        )
        self._audit.append(entry)
        if self._on_audit is not None:
            try:
                self._on_audit(entry)
            except Exception:
                log.exception("ToolGateway on_audit callback failed")
        return entry

    def _notify_outcome(
        self,
        name: str,
        raw_input: Any,
        outcome: ToolOutcome,
        started_at: float,
        started_mono: float,
    ) -> None:
        if self._on_outcome is None:
            return
        try:
            self._on_outcome(
                name,
                raw_input,
                outcome,
                started_at,
                max(0.0, time.perf_counter() - started_mono),
            )
        except Exception:
            log.exception("ToolGateway on_outcome callback failed")

    async def call(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome:
        """Execute one tool call through the serialized 7-step gateway pipeline."""
        async with self._call_lock:
            started_mono = time.perf_counter()
            started_at = float(self._clock.now())

            # Steps 1..5: preflight checks
            refused = self._preflight(name, raw_input, restricted)
            if refused is not None:
                step_failed, denial_code, outcome = refused
                self._record_audit(
                    tool_name=name,
                    status="denied",
                    denial_code=denial_code,
                    step_failed=step_failed,
                    started_mono=started_mono,
                    raw_input=raw_input,
                    outcome=outcome,
                )
                self._notify_outcome(name, raw_input, outcome, started_at, started_mono)
                return outcome

            # Step 6: Execute underlying tool with server-side task, permit, and ledger binding
            effective_restricted = restricted or self._web_restricted
            self._tool_calls_used += 1
            task_ctx = (
                bind_task(self.permit.task_id)
                if self.permit.task_id and bound_task_id() != self.permit.task_id
                else nullcontext()
            )
            ledger_ctx = (
                bind_ledger(self._ledger)
                if self._ledger is not None and current_ledger() is not self._ledger
                else nullcontext()
            )
            try:
                with task_ctx, bind_permit(self.permit), ledger_ctx:
                    outcome = await self._toolset.call(
                        name, raw_input, restricted=effective_restricted
                    )
            except Exception as exc:
                log.exception("ToolGateway tool %s raised unexpected exception", name)
                outcome = ToolOutcome(
                    name=name,
                    content=f"Error: {name} failed ({type(exc).__name__})",
                    is_error=True,
                )

            # Latch web isolation permanently if a web-reading tool succeeded
            if self._toolset.reads_web(name) and not outcome.is_error:
                self._web_restricted = True

            # Step 7: Full audit recording
            self._record_audit(
                tool_name=name,
                status="tool_error" if outcome.is_error else "ok",
                denial_code=None,
                step_failed=6 if outcome.is_error else None,
                started_mono=started_mono,
                raw_input=raw_input,
                outcome=outcome,
            )
            self._notify_outcome(name, raw_input, outcome, started_at, started_mono)
            return outcome


@dataclass(frozen=True)
class LoopbackMCPEndpoint:
    """Connection handle returned when starting a ``LoopbackMCPGatewayServer``.

    Redacts the bearer token in ``repr`` so it never leaks accidentally into logs or tracebacks.
    """

    url: str
    host: str
    port: int
    token: str
    run_id: str

    def __repr__(self) -> str:
        return (
            f"LoopbackMCPEndpoint(url={self.url!r}, host={self.host!r}, "
            f"port={self.port}, token='<redacted>', run_id={self.run_id!r})"
        )


def _http_response(
    status_code: int,
    reason: str,
    body: bytes,
    *,
    content_type: str = "application/json",
) -> bytes:
    headers = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return headers + body


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> bytes:
    payload = {"jsonrpc": "2.0", "id": req_id, "result": result}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _jsonrpc_error(req_id: Any, code: int, message: str) -> bytes:
    payload = {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class LoopbackMCPGatewayServer:
    """Single-run loopback-only HTTP JSON-RPC 2.0 MCP endpoint over a ``ToolGateway``.

    Security invariants:
    - Binds strictly to ``127.0.0.1`` (non-loopback hosts are rejected).
    - Generates a fresh 256-bit random token per run and stores ONLY its SHA-256 digest.
    - Verifies ``Authorization: Bearer <token>`` using constant-time ``hmac.compare_digest``.
    - Immediately aborts active client sockets, revokes the gateway, wipes the token digest,
      and closes the listener on ``close()`` without hanging.
    """

    def __init__(
        self,
        gateway: ToolGateway,
        *,
        host: str = LOOPBACK_HOST,
        port: int = 0,
    ) -> None:
        if host != LOOPBACK_HOST:
            raise ValueError(
                f"LoopbackMCPGatewayServer must bind exclusively to {LOOPBACK_HOST!r}, got {host!r}"
            )
        self._gateway = gateway
        self._host = host
        self._requested_port = port
        self._token_sha256: bytes | None = None
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None
        self._started = False
        self._closed = False
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._active_tasks: set[asyncio.Task[Any]] = set()

    @property
    def active(self) -> bool:
        return self._started and not self._closed and self._token_sha256 is not None

    @property
    def token_sha256_hex(self) -> str | None:
        """SHA-256 hex digest stored by the server (never the raw bearer token)."""
        return self._token_sha256.hex() if self._token_sha256 is not None else None

    @property
    def port(self) -> int | None:
        return self._bound_port

    async def start(self) -> LoopbackMCPEndpoint:
        """Start listening on ``127.0.0.1`` and return the one-time connection handle."""
        if self._started:
            raise RuntimeError("LoopbackMCPGatewayServer cannot be started more than once")
        if self._closed:
            raise RuntimeError("LoopbackMCPGatewayServer has already been closed")
        token = secrets.token_urlsafe(32)
        self._token_sha256 = _sha256_bytes(token)
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self._host,
            port=self._requested_port,
        )
        sockets = self._server.sockets or ()
        if not sockets:
            await self.close()
            raise RuntimeError("failed to bind loopback MCP server socket")
        bound_host, bound_port = sockets[0].getsockname()[:2]
        if bound_host != LOOPBACK_HOST:
            await self.close()
            raise RuntimeError(f"unexpected non-loopback bind address: {bound_host!r}")
        self._bound_port = int(bound_port)
        self._started = True
        return LoopbackMCPEndpoint(
            url=f"http://{self._host}:{self._bound_port}{MCP_PATH}",
            host=self._host,
            port=self._bound_port,
            token=token,
            run_id=self._gateway.permit.run_id,
        )

    async def close(self) -> None:
        """Immediately wipe token digest, revoke gateway, abort active clients, and stop server."""
        self._closed = True
        self._token_sha256 = None
        self._gateway.close()

        # Proactively terminate any open client sockets/tasks so wait_closed() never hangs
        for writer in list(self._active_writers):
            try:
                transport = getattr(writer, "transport", None)
                if transport is not None and hasattr(transport, "abort"):
                    transport.abort()
                else:
                    writer.close()
            except Exception:
                pass
        for task in list(self._active_tasks):
            if not task.done():
                task.cancel()

        server, self._server = self._server, None
        if server is not None:
            server.close()
            abort_clients = getattr(server, "abort_clients", None)
            if callable(abort_clients):
                try:
                    abort_clients()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=SERVER_CLOSE_TIMEOUT_S)
            except TimeoutError:
                log.warning("LoopbackMCPGatewayServer wait_closed timed out after forced abort")

        if self._active_tasks:
            await asyncio.gather(*list(self._active_tasks), return_exceptions=True)

    async def __aenter__(self) -> LoopbackMCPEndpoint:
        return await self.start()

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    def _verify_authorization(self, auth_header: str | None) -> bool:
        stored = self._token_sha256
        if not self.active or stored is None or not auth_header:
            return False
        scheme, sep, token = auth_header.partition(" ")
        if sep != " " or scheme.lower() != "bearer" or not token:
            return False
        return hmac.compare_digest(_sha256_bytes(token), stored)

    async def handle_http_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> tuple[int, str, bytes]:
        """Process one HTTP MCP request (also directly testable post-close for token reuse)."""
        lower_headers = {k.lower(): v for k, v in headers.items()}
        if not self._verify_authorization(lower_headers.get("authorization")):
            return (
                401,
                "Unauthorized",
                _jsonrpc_error(None, -32001, "invalid, missing, or revoked bearer token"),
            )
        if path != MCP_PATH:
            return 404, "Not Found", _jsonrpc_error(None, -32004, f"unknown path: {path}")
        if method.upper() != "POST":
            return (
                405,
                "Method Not Allowed",
                _jsonrpc_error(None, -32005, "only POST is allowed"),
            )
        if len(body) > MAX_MCP_BODY_BYTES:
            return (
                413,
                "Payload Too Large",
                _jsonrpc_error(None, -32013, "request body exceeds maximum allowed size"),
            )
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, "Bad Request", _jsonrpc_error(None, -32700, "invalid JSON payload")
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return 400, "Bad Request", _jsonrpc_error(None, -32600, "invalid JSON-RPC 2.0 request")

        req_id = payload.get("id")
        rpc_method = payload.get("method")
        if "params" not in payload or payload["params"] is None:
            params: Any = {}
        else:
            params = payload["params"]
        if not isinstance(rpc_method, str) or not isinstance(params, dict):
            return 400, "Bad Request", _jsonrpc_error(req_id, -32600, "invalid method or params")

        if rpc_method == "initialize":
            return (
                200,
                "OK",
                _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "diagri-tool-gateway", "version": "1.0"},
                    },
                ),
            )
        if rpc_method == "notifications/initialized":
            return 200, "OK", _jsonrpc_result(req_id, {})
        if rpc_method == "ping":
            return 200, "OK", _jsonrpc_result(req_id, {})
        if rpc_method == "tools/list":
            tools = [
                {
                    "name": s["name"],
                    "description": s["description"],
                    "inputSchema": s["input_schema"],
                }
                for s in self._gateway.schemas()
            ]
            return 200, "OK", _jsonrpc_result(req_id, {"tools": tools})
        if rpc_method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return (
                    400,
                    "Bad Request",
                    _jsonrpc_error(req_id, -32602, "tools/call requires string name and dict args"),
                )
            outcome = await self._gateway.call(tool_name, arguments)
            return (
                200,
                "OK",
                _jsonrpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": outcome.content}],
                        "isError": outcome.is_error,
                    },
                ),
            )
        return (
            200,
            "OK",
            _jsonrpc_error(req_id, -32601, f"method not found: {rpc_method}"),
        )

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        current = asyncio.current_task()
        self._active_writers.add(writer)
        if current is not None:
            self._active_tasks.add(current)
        try:
            try:
                raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            except Exception:
                return
            head_text = raw_head.decode("iso-8859-1")
            lines = head_text.split("\r\n")
            request_line = lines[0].split(" ")
            if len(request_line) < 2:
                writer.write(_http_response(400, "Bad Request", b"{}"))
                await writer.drain()
                return
            method, target = request_line[0], request_line[1]
            path = target.split("?", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if not line:
                    continue
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if "transfer-encoding" in headers and "chunked" in headers["transfer-encoding"].lower():
                writer.write(
                    _http_response(
                        411,
                        "Length Required",
                        _jsonrpc_error(None, -32600, "chunked transfer-encoding is not supported"),
                    )
                )
                await writer.drain()
                return

            raw_length = headers.get("content-length", "0").strip()
            try:
                content_length = int(raw_length) if raw_length else 0
            except ValueError:
                writer.write(
                    _http_response(
                        400,
                        "Bad Request",
                        _jsonrpc_error(None, -32600, "invalid Content-Length header"),
                    )
                )
                await writer.drain()
                return

            if content_length < 0:
                writer.write(
                    _http_response(
                        400,
                        "Bad Request",
                        _jsonrpc_error(None, -32600, "negative Content-Length header"),
                    )
                )
                await writer.drain()
                return
            if content_length > MAX_MCP_BODY_BYTES:
                writer.write(
                    _http_response(
                        413,
                        "Payload Too Large",
                        _jsonrpc_error(None, -32013, "request body exceeds maximum allowed size"),
                    )
                )
                await writer.drain()
                return

            body = (
                await asyncio.wait_for(reader.readexactly(content_length), timeout=5.0)
                if content_length > 0
                else b""
            )
            status, reason, resp_body = await self.handle_http_request(method, path, headers, body)
            writer.write(_http_response(status, reason, resp_body))
            await writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("LoopbackMCPGatewayServer failed handling connection")
            try:
                writer.write(
                    _http_response(
                        500,
                        "Internal Server Error",
                        _jsonrpc_error(None, -32603, "internal gateway error"),
                    )
                )
                await writer.drain()
            except Exception:
                pass
        finally:
            self._active_writers.discard(writer)
            if current is not None:
                self._active_tasks.discard(current)
            try:
                writer.close()
            except Exception:
                pass
            try:
                await writer.wait_closed()
            except Exception:
                pass
