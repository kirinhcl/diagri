"""A run's wall-clock cap (``RoleModel.max_seconds``) inside a turn as well as between turns.

The loop checks the cap before each model call; one reply can still carry many tool calls. Once
the deadline has passed, ``TimeLimitedToolset`` refuses every further call without running its
handler (the call under way is never cut). It sits inside the trace wrapper, so each refusal is
an ordinary traced tool line, and a replay refuses the same calls from the record
(design 2026-12-14, turn time limit). The role's deliverables that stay on the machine still run,
so a run that delivers in a reply arriving after the cap finishes (researcher's ruling,
2026-12-14).
"""

from dataclasses import dataclass
from typing import Any

from growbridge.agents.loop import TIME_LIMIT
from growbridge.agents.role_registry import RoleRegistry
from growbridge.agents.run_end import DELIVERABLES
from growbridge.agents.tools import ToolOutcome, Toolset


@dataclass(frozen=True)
class RunDeadline:
    """When a run's cap passes, on the clock's monotonic time."""

    clock: Any
    at: float
    seconds: float

    @classmethod
    def start(cls, clock: Any, seconds: float) -> "RunDeadline":
        return cls(clock=clock, at=clock.monotonic() + seconds, seconds=seconds)

    def passed(self) -> bool:
        return self.clock.monotonic() >= self.at


def time_limit_refusal(name: str, seconds: float) -> ToolOutcome:
    """The error result of a call made after the cap, worded as ``Toolset`` words a refusal."""
    return ToolOutcome(
        name=name,
        content=(
            f"Error: denied ({TIME_LIMIT}): the run's {seconds:g} s time limit has passed; "
            "this call was not made"
        ),
        is_error=True,
    )


def deliverable_exemptions(
    role: str,
    toolset: Toolset,
    *,
    registry: RoleRegistry | None = None,
) -> frozenset[str]:
    """The role's deliverable tools that stay on the machine: quick writes, still run after the
    cap. A deliverable that reaches outside (a compute job) is refused like any other call."""
    wanted = registry.deliverables_for(role) if registry is not None else DELIVERABLES.get(role, {})
    return frozenset(
        name for name in wanted if name in toolset.names and not toolset.external(name)
    )


class TimeLimitedToolset:
    """A toolset that refuses every call but ``exempt`` once ``deadline`` has passed; otherwise
    the inner one."""

    def __init__(self, inner: Any, deadline: RunDeadline, exempt: frozenset[str] = frozenset()):
        self._inner = inner
        self._deadline = deadline
        self._exempt = exempt

    def _refused(self, name: str) -> bool:
        return name not in self._exempt and self._deadline.passed()

    @property
    def names(self) -> tuple[str, ...]:
        return self._inner.names

    def schemas(self, restricted: bool = False) -> list[dict]:
        return self._inner.schemas(restricted)

    def reads_web(self, name: str) -> bool:
        return self._inner.reads_web(name)

    def external(self, name: str) -> bool:
        return self._inner.external(name)

    def gate(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome | None:
        if self._refused(name):
            return time_limit_refusal(name, self._deadline.seconds)
        return self._inner.gate(name, raw_input, restricted)

    async def call(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome:
        if self._refused(name):
            return time_limit_refusal(name, self._deadline.seconds)
        return await self._inner.call(name, raw_input, restricted)
