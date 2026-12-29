"""Standard ``AgentHarness`` abstraction, built-in loop implementation, and harness registry.

Separates DiAGRI's task orchestration (``Dispatcher``: task claiming, budget, context assembly,
permissions, tracing, follow-ups) from the underlying agent execution runtime. The built-in
``BuiltinToolLoopHarness`` wraps ``run_agent`` with identical semantics, while ``HarnessRegistry``
allows plugging in alternative runtimes (for example a future ``ClaudeAgentSDKHarness``) without
changing dispatcher logic.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from growbridge.agents.llm import DEFAULT_PRICE, ModelClient, ModelReply, TokenPrice
from growbridge.agents.loop import AgentRun, Observer, RunUsage, ToolRecord, run_agent
from growbridge.agents.time_limit import RunDeadline
from growbridge.agents.tools import ToolOutcome
from growbridge.archive.models import Model, ResearchTask
from growbridge.config import RoleModel

BUILTIN_HARNESS_NAME = "builtin_tool_loop"


class HarnessTraceEvent(Model):
    """One structured execution event recorded by a harness."""

    kind: str
    turn: int
    detail: dict[str, Any] = {}


@dataclass(frozen=True)
class HarnessRequest:
    """Inputs handed by the dispatcher to an ``AgentHarness`` for a single task execution."""

    task: ResearchTask
    role: str
    role_config: RoleModel
    system: str
    user: str
    toolset: Any
    budget: Any
    project_id: str
    client: ModelClient | None = None
    context: Mapping[str, Any] | None = None
    price: TokenPrice = DEFAULT_PRICE
    max_turns: int | None = None
    deadline: RunDeadline | None = None
    out_of_time: Callable[[int], bool] | None = None
    observe: Observer | None = None
    replaying: bool = False


class HarnessResult(Model):
    """Standardised output of one ``AgentHarness.run`` execution."""

    stop_reason: str
    text: str = ""
    turns: int = 0
    usage: RunUsage = RunUsage()
    tool_calls: tuple[ToolRecord, ...] = ()
    deliverables: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    web_restricted: bool = False
    trace: tuple[HarnessTraceEvent, ...] = ()
    metadata: dict[str, Any] = {}

    def to_agent_run(self) -> AgentRun:
        """Project into ``AgentRun`` for existing callers and trace accounting."""
        return AgentRun(
            text=self.text,
            stop_reason=self.stop_reason,
            turns=self.turns,
            input_tokens=self.usage.input_tokens,
            output_tokens=self.usage.output_tokens,
            cost=self.usage.cost,
            tool_calls=self.tool_calls,
            web_restricted=self.web_restricted,
            cache_write_tokens=self.usage.cache_write_tokens,
            cache_read_tokens=self.usage.cache_read_tokens,
        )

    @classmethod
    def from_agent_run(
        cls,
        run: AgentRun,
        *,
        deliverables: Sequence[str] = (),
        artifacts: Sequence[str] = (),
        trace: Sequence[HarnessTraceEvent] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> HarnessResult:
        """Build a ``HarnessResult`` from a ``run_agent`` outcome."""
        return cls(
            stop_reason=run.stop_reason,
            text=run.text,
            turns=run.turns,
            usage=RunUsage(
                input_tokens=run.input_tokens,
                output_tokens=run.output_tokens,
                cache_write_tokens=run.cache_write_tokens,
                cache_read_tokens=run.cache_read_tokens,
                cost=run.cost,
            ),
            tool_calls=run.tool_calls,
            deliverables=tuple(deliverables),
            artifacts=tuple(artifacts),
            web_restricted=run.web_restricted,
            trace=tuple(trace),
            metadata=dict(metadata or {}),
        )


@runtime_checkable
class AgentHarness(Protocol):
    """Execution harness interface consumed by ``Dispatcher``."""

    name: str

    async def run(self, request: HarnessRequest) -> HarnessResult: ...


class BuiltinToolLoopHarness:
    """Default ``AgentHarness`` wrapping DiAGRI's built-in manual tool loop (``run_agent``)."""

    name: str = BUILTIN_HARNESS_NAME

    async def run(self, request: HarnessRequest) -> HarnessResult:
        if request.client is None:
            raise ValueError("BuiltinToolLoopHarness requires a ModelClient in request.client")
        trace_events: list[HarnessTraceEvent] = []
        turn_counter = 0

        async def recording_observe(reply: ModelReply, outcomes: list[ToolOutcome]) -> None:
            nonlocal turn_counter
            turn_counter += 1
            trace_events.append(
                HarnessTraceEvent(
                    kind="model",
                    turn=turn_counter,
                    detail={
                        "stop_reason": reply.stop_reason,
                        "input_tokens": reply.input_tokens,
                        "output_tokens": reply.output_tokens,
                        "tool_calls": [call.name for call in reply.tool_calls],
                    },
                )
            )
            for outcome in outcomes:
                trace_events.append(
                    HarnessTraceEvent(
                        kind="tool",
                        turn=turn_counter,
                        detail={"name": outcome.name, "is_error": outcome.is_error},
                    )
                )
            if request.observe is not None:
                observed = request.observe(reply, outcomes)
                if inspect.isawaitable(observed):
                    await observed

        max_turns = (
            request.max_turns if request.max_turns is not None else request.role_config.max_calls
        )
        run = await run_agent(
            request.client,
            request.role_config,
            request.system,
            request.user,
            request.toolset,
            request.budget,
            request.project_id,
            max_turns=max_turns,
            price=request.price,
            observe=recording_observe,
            out_of_time=request.out_of_time,
        )
        return HarnessResult.from_agent_run(
            run,
            trace=trace_events,
            metadata={"harness": self.name},
        )


HarnessFactory = Callable[..., AgentHarness]


class HarnessRegistry:
    """Registry of named ``AgentHarness`` implementations (builtin and external runtimes)."""

    def __init__(self, factories: Mapping[str, HarnessFactory] | None = None):
        self._factories: dict[str, HarnessFactory] = dict(factories or {})

    def register(self, name: str, factory: HarnessFactory, *, replace: bool = False) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("harness name must be a non-empty string")
        if name in self._factories and not replace:
            raise ValueError(f"harness {name!r} is already registered")
        self._factories[name] = factory

    def create(self, name: str = BUILTIN_HARNESS_NAME, **kwargs: Any) -> AgentHarness:
        factory = self._factories.get(name)
        if factory is None:
            raise KeyError(f"unknown agent harness: {name!r}")
        return factory(**kwargs)

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories)

    def __contains__(self, name: object) -> bool:
        return name in self._factories

    def copy(self) -> HarnessRegistry:
        return HarnessRegistry(self._factories)


def create_default_harness_registry() -> HarnessRegistry:
    """Create a fresh ``HarnessRegistry`` populated with the built-in tool-loop harness."""
    return HarnessRegistry({BUILTIN_HARNESS_NAME: BuiltinToolLoopHarness})


_DEFAULT_HARNESS_REGISTRY = create_default_harness_registry()


def default_harness_registry() -> HarnessRegistry:
    """The shared default ``HarnessRegistry``."""
    return _DEFAULT_HARNESS_REGISTRY


def default_harness() -> AgentHarness:
    """Instantiate the default ``AgentHarness`` (``BuiltinToolLoopHarness``)."""
    return _DEFAULT_HARNESS_REGISTRY.create(BUILTIN_HARNESS_NAME)
