"""How a model run ended, decided from its outcome alone (no database, no clock).

``Dispatcher.run_task`` ends a claimed task with the result; a replay of a recorded run reads the
same result without ending anything, so the decision lives here as pure functions.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from growbridge.agents.loop import TIME_LIMIT, AgentRun
from growbridge.agents.role_registry import (
    REPORT_TOOL as REPORT_TOOL,
)
from growbridge.agents.role_registry import (
    RoleRegistry,
    default_role_registry,
)
from growbridge.archive.models import Model
from growbridge.ports import Denied
from growbridge.workflow.states import TaskState

_DEFAULT_REGISTRY = default_role_registry()
# What a run of the role must have done to count as finished: one of these tools without error
# and, where a field is named, with that result field true. (A frozen dataset or a compute job is
# real progress for the researcher: the next step comes in a later task. "Searched and found
# nothing usable" is a real result for the literature agent.)
DELIVERABLES: dict[str, dict[str, str | None]] = {
    role: dict(_DEFAULT_REGISTRY.deliverables_for(role))
    for role in _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY.deliverables_for(role)
}
UNDELIVERED: dict[str, str] = {
    role: _DEFAULT_REGISTRY.undelivered_reason(role)
    for role in _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY.deliverables_for(role)
}
# Roles whose last words never go into the reason: they read web pages, and the reason travels
# on to roles that hold write tools (design 2026-12-10, §6.5).
WEB_READING_ROLES = _DEFAULT_REGISTRY.web_reading_roles
REASON_CHARS = 1500


class RunInterrupted(Exception):
    """Raised by a replay to stop a run; ``Dispatcher.replay_run`` lets it through."""


class RunEnd(Model):
    state: TaskState
    reason: str
    said: str = ""
    code: str
    params: dict[str, Any] = {}
    denied: dict[str, Any] | None = None


def _has_deliverables(owner_role: str, registry: RoleRegistry | None) -> bool:
    if registry is not None:
        return bool(registry.deliverables_for(owner_role))
    return owner_role in DELIVERABLES


def _ended(
    run: AgentRun,
    owner_role: str,
    deliveries: Sequence[str],
    registry: RoleRegistry | None = None,
) -> bool:
    """Whether the run ended as a finished one: the model ended its turn, or the time limit
    stopped a run that had already delivered (what it delivered is kept, §6.7)."""
    if run.stop_reason == "end_turn":
        return True
    return (
        run.stop_reason == TIME_LIMIT
        and _has_deliverables(owner_role, registry)
        and bool(deliveries)
    )


def _undelivered_reason(owner_role: str, said: str, registry: RoleRegistry | None = None) -> str:
    if registry is not None:
        base = registry.undelivered_reason(owner_role)
        if registry.is_web_reading(owner_role):
            return base
        return f"{base}: {said or '(no text)'}"
    if owner_role in WEB_READING_ROLES:
        return UNDELIVERED[owner_role]
    return f"{UNDELIVERED[owner_role]}: {said or '(no text)'}"


def end_of_run(
    run: AgentRun,
    owner_role: str,
    reviews: Sequence[bool],
    deliveries: Sequence[str],
    *,
    registry: RoleRegistry | None = None,
) -> RunEnd:
    """The end of a run that came back from the model loop."""
    said = run.text.strip()
    if not _ended(run, owner_role, deliveries, registry):
        return RunEnd(
            state=TaskState.NEEDS_ATTENTION,
            reason=f"model stopped without finishing: {run.stop_reason}",
            code="model_stopped",
            params={"stop_reason": run.stop_reason},
        )
    if _has_deliverables(owner_role, registry) and not deliveries:
        reason = _undelivered_reason(owner_role, said, registry)
        return RunEnd(
            state=TaskState.NEEDS_ATTENTION,
            reason=reason[:REASON_CHARS],
            code="undelivered",
            params={"role": owner_role},
        )
    state = TaskState.NEEDS_REVIEW if reviews else TaskState.DONE
    return RunEnd(state=state, reason="run finished", said=said, code="run_finished")


def end_of_denied(exc: Denied) -> RunEnd:
    """The end of a run that a permission or budget check refused."""
    return RunEnd(
        state=TaskState.NEEDS_ATTENTION,
        reason=f"{exc.code}: {exc}",
        code="denied",
        params={"denied_code": exc.code},
        denied={
            "code": exc.code,
            "message": str(exc),
            "reason": exc.reason,
            "params": exc.params,
        },
    )


def end_of_error(exc: Exception) -> RunEnd:
    """The end of a run whose model or client failed."""
    return RunEnd(
        state=TaskState.NEEDS_ATTENTION,
        reason=f"model unavailable: {type(exc).__name__}: {exc}",
        code="model_unavailable",
    )
