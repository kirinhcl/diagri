"""Role-scoped tool registry for the model roles (architecture doc §4, §5.2, §11.6).

Handlers are injected by the runtime; this module only owns the role -> tool-name mapping, schema
generation and input validation. Model roles can never obtain a stage or device control tool.
"""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from growbridge.agents.role_registry import (
    CONTROL_TOOLS as CONTROL_TOOLS,
)
from growbridge.agents.role_registry import (
    ROLE_TOOLS as ROLE_TOOLS,
)
from growbridge.agents.role_registry import (
    RoleRegistry,
    default_role_registry,
)
from growbridge.archive.models import Model
from growbridge.ports import Denied

log = logging.getLogger(__name__)

# Long enough for a validation report of a whole run sheet: a clipped one makes the model fix
# a field or two per turn.
MAX_ERROR_CHARS = 4000


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[Any], Any]  # receives the validated input model; sync or async
    reads_web: bool = False
    external: bool = False  # reaches outside the machine; replay must never call it
    writes: bool = False
    sandbox: bool = False
    # a write that stays offered after web content was read (its input is checked elsewhere)
    quarantined_write: bool = False


class ToolOutcome(Model):
    name: str
    content: str
    is_error: bool = False


def _close_objects(node: Any) -> Any:
    """Return a copy of a JSON schema with ``additionalProperties: false`` on every object."""
    if isinstance(node, dict):
        out = {key: _close_objects(value) for key, value in node.items()}
        if out.get("type") == "object" or "properties" in out:
            out["additionalProperties"] = False
        return out
    if isinstance(node, list):
        return [_close_objects(item) for item in node]
    return node


def _inline_refs(node: Any, defs: dict[str, Any]) -> Any:
    """Return a copy of a JSON schema with every local ``$ref`` replaced by its definition.

    Some model servers render a ``$ref`` parameter as an untyped value, so the model never sees
    the nested fields (seen with Ollama: a run sheet arrived as ``any``). The tool input models
    have no recursive definitions, so the result is finite; a sibling of ``$ref`` (a description,
    say) is kept on top of the definition.
    """
    if isinstance(node, dict):
        if "$ref" in node:
            name = node["$ref"].removeprefix("#/$defs/")
            siblings = {k: _inline_refs(v, defs) for k, v in node.items() if k != "$ref"}
            return {**_inline_refs(defs[name], defs), **siblings}
        return {k: _inline_refs(v, defs) for k, v in node.items() if k != "$defs"}
    if isinstance(node, list):
        return [_inline_refs(item, defs) for item in node]
    return node


def input_schema(model: type[BaseModel]) -> dict:
    """The self-contained, closed JSON schema a model sees for a tool input."""
    schema = model.model_json_schema()
    return _close_objects(_inline_refs(schema, schema.get("$defs", {})))


def _serialise(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, BaseModel):
        return result.model_dump_json()
    return json.dumps(result, default=str, ensure_ascii=False)


def _error(name: str, message: str) -> ToolOutcome:
    return ToolOutcome(name=name, content=f"Error: {message}"[:MAX_ERROR_CHARS], is_error=True)


def _unavailable(name: str) -> ToolOutcome:
    return _error(name, f"tool {name!r} is not available")


def _invalid_input(name: str, detail: str) -> ToolOutcome:
    return _error(name, f"invalid input for {name}: {detail}")


def is_gate_refusal(name: str, outcome: ToolOutcome) -> bool:
    """Whether ``outcome`` is a refusal ``Toolset.gate`` or ``ToolGateway`` web isolation gives
    for ``name`` (the tool not available, or invalid input): the call never reached the handler."""
    if not outcome.is_error:
        return False
    return (
        outcome.content == _unavailable(name).content
        or outcome.content.startswith(_invalid_input(name, "").content)
        or outcome.content.startswith(
            f"Error: denied (web_isolation_restricted): tool {name!r} is not available"
        )
    )


class Toolset:
    def __init__(self, role: str, tools: Sequence[Tool]):
        self.role = role
        self._tools = {tool.name: tool for tool in tools}

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._tools)

    def _visible(self, restricted: bool) -> list[Tool]:
        return [
            t
            for t in self._tools.values()
            if not (restricted and (t.sandbox or (t.writes and not t.quarantined_write)))
        ]

    def schemas(self, restricted: bool = False) -> list[dict]:
        """Tool definitions; ``restricted`` hides sandbox and write tools.

        Not ``strict``: its grammar rejected these schemas (numeric and length limits, more than
        24 optional parameters in a request, a compiled grammar too large). ``call`` validates
        every input against the tool's input model instead.
        """
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": input_schema(tool.input_model),
            }
            for tool in self._visible(restricted)
        ]

    def reads_web(self, name: str) -> bool:
        tool = self._tools.get(name)
        return bool(tool and tool.reads_web)

    def external(self, name: str) -> bool:
        tool = self._tools.get(name)
        return bool(tool and tool.external)

    def _admit(
        self, name: str, raw_input: Any, restricted: bool
    ) -> ToolOutcome | tuple[Tool, BaseModel]:
        """The tool and its validated input, or the error result that stops the call first."""
        tool = self._tools.get(name)
        if tool is None or tool not in self._visible(restricted):
            return _unavailable(name)
        try:
            return tool, tool.input_model.model_validate(raw_input)
        except ValidationError as exc:
            return _invalid_input(name, f"{exc.error_count()} problem(s): {exc}")

    def gate(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome | None:
        """The error result ``call`` would give before reaching the handler (the tool not
        available under ``restricted``, or invalid input); None when the call would reach it.
        Calls no handler."""
        admitted = self._admit(name, raw_input, restricted)
        return admitted if isinstance(admitted, ToolOutcome) else None

    async def call(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome:
        """Validate and run one tool; every failure is returned as an error result."""
        admitted = self._admit(name, raw_input, restricted)
        if isinstance(admitted, ToolOutcome):
            return admitted
        tool, args = admitted
        return await self._run(tool, args)

    async def _run(self, tool: Tool, args: BaseModel) -> ToolOutcome:
        try:
            result = tool.handler(args)
            if inspect.isawaitable(result):
                result = await result
        except Denied as exc:
            return _error(tool.name, f"denied ({exc.code}): {exc}")
        except Exception as exc:
            log.exception("tool %s failed", tool.name)
            return _error(tool.name, f"{tool.name} failed ({type(exc).__name__})")
        return ToolOutcome(name=tool.name, content=_serialise(result))


class WebIsolatingToolset:
    """Stateful web-isolation latch over ``inner``.

    Once any tool with ``reads_web=True`` succeeds (``not outcome.is_error``), ``restricted``
    latches to ``True`` for the rest of the run: subsequent ``schemas``, ``gate``, and ``call``
    invocations hide and refuse sandbox and non-quarantined write tools regardless of whether the
    caller (built-in loop or external harness) tracks ``restricted`` itself.
    """

    def __init__(self, inner: Any):
        self._inner = inner
        self._restricted = False

    @property
    def restricted(self) -> bool:
        return self._restricted

    @property
    def names(self) -> tuple[str, ...]:
        return self._inner.names

    def schemas(self, restricted: bool = False) -> list[dict]:
        return self._inner.schemas(restricted or self._restricted)

    def reads_web(self, name: str) -> bool:
        return self._inner.reads_web(name)

    def external(self, name: str) -> bool:
        return self._inner.external(name)

    def gate(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome | None:
        return self._inner.gate(name, raw_input, restricted or self._restricted)

    async def call(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome:
        effective = restricted or self._restricted
        outcome = await self._inner.call(name, raw_input, effective)
        if self._inner.reads_web(name) and not outcome.is_error:
            self._restricted = True
        return outcome


class PatientToolset:
    """``inner``, whose calls begin only once ``ready`` returned: a call that could not be recorded
    now waits instead of costing the model a turn. A call that has begun is never repeated.
    ``ended`` is told each outcome."""

    def __init__(
        self,
        inner: Any,
        ready: Callable[[], Awaitable[None]],
        ended: Callable[[ToolOutcome], None],
    ):
        self._inner = inner
        self._ready = ready
        self._ended = ended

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
        return self._inner.gate(name, raw_input, restricted)

    async def call(self, name: str, raw_input: Any, restricted: bool = False) -> ToolOutcome:
        await self._ready()
        outcome = await self._inner.call(name, raw_input, restricted)
        self._ended(outcome)
        return outcome


def build_toolset(
    role: str,
    tools: Sequence[Tool],
    allowed: Sequence[str] = (),
    *,
    registry: RoleRegistry | None = None,
) -> Toolset:
    """Select the tools a role may use.

    ``allowed`` (the configured tool list; empty means all the role may use) can only narrow the
    role's set. Asking for a control tool or one of another role is ``Denied("model_role")``.
    """
    active = registry if registry is not None else default_role_registry()
    wanted = active.validate_tools(role, allowed)
    return Toolset(role, [t for t in tools if t.name in wanted and t.name not in CONTROL_TOOLS])
