"""``ClaudeAgentSDKHarness`` adapter implementing DiAGRI's ``AgentHarness`` protocol.

Optional dependency contract:
- ``claude-agent-sdk`` is imported lazily only when running without an injected runner/transport.
- If ``claude-agent-sdk`` is not installed, raises ``ClaudeAgentSDKUnavailableError`` with a clear
  message without breaking package import or other harnesses.

Security & isolation invariants enforced on every run:
1. All SDK built-in local tools (including any unlisted/future CLI built-ins) are disabled via
   ``tools=[]`` (empty built-in allowlist), an explicit disallowlist, ``strict-mcp-config``, and a
   second-line ``can_use_tool`` permission callback rejecting anything outside the run's DiAGRI
   MCP gateway or in ``CONTROL_TOOLS``.
2. ``setting_sources`` is empty so no local user/project settings, hooks, or skills are loaded.
3. ``cwd`` is a freshly created empty read-only (``0o500``) temporary directory removed in
   ``finally``.
4. DiAGRI tools are reachable solely through a single-run ``127.0.0.1`` loopback
   ``ToolGateway`` MCP endpoint protected by a one-time random bearer token (SHA-256 stored on
   the server, constant-time verified). Note: using the loopback HTTP MCP transport here keeps
   one uniform ``ToolGateway`` boundary across SDK and out-of-process harnesses while remaining
   strictly loopback-only.
5. Plaintext bearer tokens are redacted from ``ClaudeSDKLaunchConfig.__repr__`` and scrubbed from
   retained harness/runner diagnostic state on exit; closing the MCP server revokes the permit
   and wipes the token digest immediately.
6. Final assistant prose is never treated as a deliverable (``deliverables=()``); deliverables
   are verified solely at the tool boundary by ``Dispatcher`` / ``ToolGateway``.
"""

from __future__ import annotations

import inspect
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

import httpx

from growbridge.agents.harness import (
    HarnessRequest,
    HarnessResult,
    HarnessTraceEvent,
)
from growbridge.agents.llm import ModelClient, ModelReply
from growbridge.agents.loop import TIME_LIMIT, RunUsage, ToolRecord, wrap_as_data
from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.agents.time_limit import deliverable_exemptions
from growbridge.agents.tool_gateway import (
    LoopbackMCPEndpoint,
    LoopbackMCPGatewayServer,
    RunPermit,
    ToolGateway,
)
from growbridge.agents.tools import ToolOutcome

CLAUDE_AGENT_SDK_HARNESS_NAME = "claude-agent-sdk"
CLAUDE_AGENT_SDK_HARNESS_ALIAS = "claude_agent_sdk"
MCP_SERVER_NAME = "diagri_gateway"
MCP_TOOL_PREFIX = f"mcp__{MCP_SERVER_NAME}__"
REDACTED = "<redacted>"

BUILTIN_SDK_DISALLOWED_TOOLS: tuple[str, ...] = (
    "Bash",
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "Glob",
    "Grep",
    "LS",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
    "TodoRead",
    "TodoWrite",
    "Task",
    "Agent",
    "Skill",
)


class ClaudeAgentSDKUnavailableError(RuntimeError):
    """Raised when ``claude-agent-sdk`` is not installed and no mock runner is supplied."""


def _redact_mcp_servers(
    mcp_servers: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Return a copy of ``mcp_servers`` with all header values replaced by ``<redacted>``."""
    sanitized: dict[str, dict[str, Any]] = {}
    for name, cfg in mcp_servers.items():
        entry = dict(cfg)
        headers = entry.get("headers")
        if isinstance(headers, Mapping):
            entry["headers"] = {k: REDACTED for k in headers}
        sanitized[name] = entry
    return sanitized


@dataclass(frozen=True)
class ClaudeSDKLaunchConfig:
    """Inspectable launch options passed to the Claude Agent SDK runner (or mock transport).

    ``__repr__`` redacts all MCP headers so bearer tokens never leak into logs or tracebacks.
    """

    model: str
    system_prompt: str
    user_prompt: str
    max_turns: int
    effort: str
    cwd: str
    allowed_builtin_tools: tuple[str, ...]
    disallowed_tools: tuple[str, ...]
    allowed_mcp_tools: tuple[str, ...]
    setting_sources: tuple[str, ...]
    mcp_servers: Mapping[str, Mapping[str, Any]]
    can_use_tool: Callable[[str, Mapping[str, Any]], tuple[bool, str]]
    extra_args: Mapping[str, str | None] = ()  # type: ignore[assignment]
    permission_mode: str = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.extra_args, Mapping):
            object.__setattr__(self, "extra_args", dict(self.extra_args))

    def redacted(self) -> ClaudeSDKLaunchConfig:
        """Return a copy safe to retain in diagnostics without any plaintext bearer token."""
        return replace(self, mcp_servers=_redact_mcp_servers(self.mcp_servers))

    def __repr__(self) -> str:
        safe_servers = _redact_mcp_servers(self.mcp_servers)
        return (
            f"ClaudeSDKLaunchConfig(model={self.model!r}, max_turns={self.max_turns}, "
            f"effort={self.effort!r}, cwd={self.cwd!r}, "
            f"allowed_builtin_tools={self.allowed_builtin_tools!r}, "
            f"setting_sources={self.setting_sources!r}, "
            f"extra_args={dict(self.extra_args)!r}, "
            f"permission_mode={self.permission_mode!r}, "
            f"mcp_servers={safe_servers!r})"
        )


@dataclass(frozen=True)
class ClaudeSDKRunOutput:
    """Normalized output returned by a ``ClaudeSDKRunner`` implementation."""

    stop_reason: str
    text: str = ""
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float | None = None
    usage_unknown: bool = False
    tool_calls: tuple[ToolRecord, ...] = ()
    trace: tuple[HarnessTraceEvent, ...] = ()


class ClaudeSDKRunner(Protocol):
    """Pluggable runner/transport used by ``ClaudeAgentSDKHarness`` (real SDK or offline mock)."""

    async def run(
        self,
        config: ClaudeSDKLaunchConfig,
        request: HarnessRequest,
    ) -> ClaudeSDKRunOutput: ...


class _ReplyQueueClient:
    """Self-contained scripted client for offline tests without importing ``growbridge.sim``."""

    def __init__(self, replies: Sequence[ModelReply]) -> None:
        self._replies = list(replies)

    async def create(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[dict],
        tools: Sequence[dict],
        max_tokens: int,
        effort: str,
    ) -> ModelReply:
        if not self._replies:
            raise RuntimeError("ScriptedClaudeSDKRunner ran out of scripted replies")
        return self._replies.pop(0)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class ScriptedClaudeSDKRunner:
    """Offline mock transport that exercises the real loopback ``ToolGateway`` MCP endpoint.

    Retains only redacted launch configs in ``self.configs`` so plaintext tokens never persist.
    """

    def __init__(
        self,
        client_or_replies: ModelClient | Sequence[ModelReply] | None = None,
        *,
        simulate_unknown_usage: bool = False,
    ) -> None:
        self._explicit_client: ModelClient | None = None
        self._replies: tuple[ModelReply, ...] | None = None
        if client_or_replies is not None:
            if hasattr(client_or_replies, "create"):
                self._explicit_client = client_or_replies
            else:
                self._replies = tuple(client_or_replies)
        self.simulate_unknown_usage = simulate_unknown_usage
        self.configs: list[ClaudeSDKLaunchConfig] = []
        self.observed_cwd_readonly: bool | None = None
        self.observed_cwd_empty: bool | None = None
        self.mcp_rpc_calls: list[dict[str, Any]] = []

    def _resolve_client(self, request: HarnessRequest) -> ModelClient:
        if self._explicit_client is not None:
            return self._explicit_client
        if self._replies is not None:
            return _ReplyQueueClient(self._replies)
        if request.client is not None:
            return request.client
        raise ValueError(
            "ScriptedClaudeSDKRunner requires a scripted client, replies, or request.client"
        )

    async def _rpc(
        self,
        http: httpx.AsyncClient,
        url: str,
        headers: Mapping[str, str],
        req_id: int,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params or {})}
        resp = await http.post(url, headers=dict(headers), json=payload)
        resp.raise_for_status()
        data = resp.json()
        self.mcp_rpc_calls.append(
            {"method": method, "params": dict(params or {}), "response": data}
        )
        return data

    async def run(
        self,
        config: ClaudeSDKLaunchConfig,
        request: HarnessRequest,
    ) -> ClaudeSDKRunOutput:
        self.configs.append(config.redacted())
        cwd_path = Path(config.cwd)
        self.observed_cwd_empty = cwd_path.is_dir() and not any(cwd_path.iterdir())
        self.observed_cwd_readonly = (cwd_path.stat().st_mode & 0o222) == 0

        client = self._resolve_client(request)
        server_cfg = config.mcp_servers[MCP_SERVER_NAME]
        url = str(server_cfg["url"])
        headers = dict(server_cfg.get("headers", {}))

        messages: list[dict[str, Any]] = [{"role": "user", "content": config.user_prompt}]
        records: list[ToolRecord] = []
        trace_events: list[HarnessTraceEvent] = []
        usage = RunUsage()
        last: ModelReply | None = None
        rpc_id = 0

        async with httpx.AsyncClient(timeout=10.0) as http:
            rpc_id += 1
            await self._rpc(http, url, headers, rpc_id, "initialize")
            rpc_id += 1
            await self._rpc(http, url, headers, rpc_id, "notifications/initialized")

            for turn in range(1, config.max_turns + 1):
                if request.out_of_time is not None and request.out_of_time(turn):
                    return self._finish(last, TIME_LIMIT, turn - 1, usage, records, trace_events)

                await _maybe_await(request.budget.reserve(request.project_id, calls=1))

                rpc_id += 1
                listed = await self._rpc(http, url, headers, rpc_id, "tools/list")
                mcp_tools = [
                    {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "input_schema": t.get("inputSchema", {}),
                    }
                    for t in listed.get("result", {}).get("tools", [])
                ]

                last = await client.create(
                    model=config.model,
                    system=config.system_prompt,
                    messages=messages,
                    tools=mcp_tools,
                    max_tokens=request.role_config.max_tokens,
                    effort=config.effort,
                )
                spent = request.price.cost(
                    last.input_tokens,
                    last.output_tokens,
                    last.cache_write_tokens,
                    last.cache_read_tokens,
                )
                await _maybe_await(request.budget.charge(request.project_id, spent))
                usage = usage.plus(last, spent)

                trace_events.append(
                    HarnessTraceEvent(
                        kind="model",
                        turn=turn,
                        detail={
                            "stop_reason": last.stop_reason,
                            "input_tokens": last.input_tokens,
                            "output_tokens": last.output_tokens,
                            "tool_calls": [c.name for c in last.tool_calls],
                        },
                    )
                )

                if last.stop_reason == "pause_turn":
                    messages = [*messages, {"role": "assistant", "content": last.content}]
                    continue

                if last.stop_reason != "tool_use":
                    if request.observe is not None:
                        await _maybe_await(request.observe(last, []))
                    return self._finish(last, last.stop_reason, turn, usage, records, trace_events)

                blocks: list[dict[str, Any]] = []
                outcomes: list[ToolOutcome] = []
                for tc in last.tool_calls:
                    if tc.name in config.disallowed_tools:
                        allowed, reason = config.can_use_tool(tc.name, tc.input)
                        assert not allowed
                        outcome = ToolOutcome(
                            name=tc.name,
                            content=f"Error: denied (sdk_builtin_disabled): {reason}",
                            is_error=True,
                        )
                    else:
                        rpc_id += 1
                        call_resp = await self._rpc(
                            http,
                            url,
                            headers,
                            rpc_id,
                            "tools/call",
                            {"name": tc.name, "arguments": dict(tc.input)},
                        )
                        result_obj = call_resp.get("result", {})
                        content_items = result_obj.get("content", [])
                        text = "".join(
                            str(item.get("text", ""))
                            for item in content_items
                            if isinstance(item, Mapping)
                        )
                        is_err = bool(result_obj.get("isError", False))
                        outcome = ToolOutcome(name=tc.name, content=text, is_error=is_err)

                    records.append(ToolRecord(name=outcome.name, is_error=outcome.is_error))
                    trace_events.append(
                        HarnessTraceEvent(
                            kind="tool",
                            turn=turn,
                            detail={"name": outcome.name, "is_error": outcome.is_error},
                        )
                    )
                    outcomes.append(outcome)
                    if outcome.is_error:
                        block: dict[str, Any] = {"content": outcome.content, "is_error": True}
                    else:
                        block = {"content": wrap_as_data(outcome.name, outcome.content)}
                    blocks.append({"type": "tool_result", "tool_use_id": tc.id, **block})

                if request.observe is not None:
                    await _maybe_await(request.observe(last, outcomes))
                messages = [
                    *messages,
                    {"role": "assistant", "content": last.content},
                    {"role": "user", "content": blocks},
                ]

        return self._finish(last, "max_turns", config.max_turns, usage, records, trace_events)

    def _finish(
        self,
        last: ModelReply | None,
        stop_reason: str,
        turns: int,
        usage: RunUsage,
        records: list[ToolRecord],
        trace_events: list[HarnessTraceEvent],
    ) -> ClaudeSDKRunOutput:
        if self.simulate_unknown_usage:
            return ClaudeSDKRunOutput(
                stop_reason=stop_reason,
                text=last.text if last else "",
                turns=turns,
                input_tokens=0,
                output_tokens=0,
                cache_write_tokens=0,
                cache_read_tokens=0,
                cost_usd=0.0,
                usage_unknown=True,
                tool_calls=tuple(records),
                trace=tuple(trace_events),
            )
        return ClaudeSDKRunOutput(
            stop_reason=stop_reason,
            text=last.text if last else "",
            turns=turns,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cost_usd=usage.cost,
            usage_unknown=False,
            tool_calls=tuple(records),
            trace=tuple(trace_events),
        )


def _accepts_kwarg(callable_obj: Any, name: str) -> bool:
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return True
    if name in sig.parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


class _RealClaudeAgentSDKRunner:
    """Live runner backed by the optional ``claude-agent-sdk`` package."""

    async def run(
        self,
        config: ClaudeSDKLaunchConfig,
        request: HarnessRequest,
    ) -> ClaudeSDKRunOutput:
        try:
            import claude_agent_sdk  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ClaudeAgentSDKUnavailableError(
                "optional dependency 'claude-agent-sdk' is not installed; install "
                "'claude-agent-sdk' to run live Claude Agent SDK sessions, or inject a "
                "ScriptedClaudeSDKRunner for offline testing"
            ) from exc

        if request.out_of_time is not None and request.out_of_time(1):
            return ClaudeSDKRunOutput(stop_reason=TIME_LIMIT, turns=0)
        if request.deadline is not None and request.deadline.passed():
            return ClaudeSDKRunOutput(stop_reason=TIME_LIMIT, turns=0)

        await _maybe_await(request.budget.reserve(request.project_id, calls=1))

        async def _permission_callback(
            tool_name: str, tool_input: dict[str, Any], _context: Any = None
        ) -> Any:
            allowed, reason = config.can_use_tool(tool_name, tool_input)
            allow_cls = getattr(claude_agent_sdk, "PermissionResultAllow", None)
            deny_cls = getattr(claude_agent_sdk, "PermissionResultDeny", None)
            if allowed and allow_cls is not None:
                return allow_cls()
            if not allowed and deny_cls is not None:
                return deny_cls(message=reason)
            return {"behavior": "allow" if allowed else "deny", "message": reason}

        options_cls = claude_agent_sdk.ClaudeAgentOptions
        option_kwargs: dict[str, Any] = {
            "model": config.model,
            "system_prompt": config.system_prompt,
            "max_turns": config.max_turns,
            "cwd": config.cwd,
            # Empty tools=[] disables ALL built-in CLI tools (including unlisted/future ones).
            "tools": list(config.allowed_builtin_tools),
            "allowed_tools": list(config.allowed_mcp_tools),
            "disallowed_tools": list(config.disallowed_tools),
            "setting_sources": list(config.setting_sources),
            "mcp_servers": dict(config.mcp_servers),
            "extra_args": dict(config.extra_args),
            "permission_mode": config.permission_mode,
            "can_use_tool": _permission_callback,
        }
        if _accepts_kwarg(options_cls, "effort"):
            option_kwargs["effort"] = config.effort
        options = options_cls(**option_kwargs)

        text_parts: list[str] = []
        turns = 0
        input_tokens = 0
        output_tokens = 0
        cache_write_tokens = 0
        cache_read_tokens = 0
        saw_usage = False
        stop_reason = "end_turn"

        async for message in claude_agent_sdk.query(prompt=config.user_prompt, options=options):
            msg_type = type(message).__name__
            if msg_type == "AssistantMessage":
                turns += 1
                if turns > 1:
                    await _maybe_await(request.budget.reserve(request.project_id, calls=1))
                for block in getattr(message, "content", ()) or ():
                    if hasattr(block, "text") and isinstance(block.text, str):
                        text_parts.append(block.text)
                if (request.out_of_time is not None and request.out_of_time(turns + 1)) or (
                    request.deadline is not None and request.deadline.passed()
                ):
                    stop_reason = TIME_LIMIT
                    break
            elif msg_type == "ResultMessage":
                usage_obj = getattr(message, "usage", None)
                if isinstance(usage_obj, Mapping):
                    saw_usage = True
                    input_tokens += int(usage_obj.get("input_tokens", 0) or 0)
                    output_tokens += int(usage_obj.get("output_tokens", 0) or 0)
                    cache_write_tokens += int(usage_obj.get("cache_creation_input_tokens", 0) or 0)
                    cache_read_tokens += int(usage_obj.get("cache_read_input_tokens", 0) or 0)
                if getattr(message, "is_error", False):
                    stop_reason = "error"

        cost = (
            request.price.cost(input_tokens, output_tokens, cache_write_tokens, cache_read_tokens)
            if saw_usage
            else 0.0
        )
        if saw_usage and cost > 0.0:
            await _maybe_await(request.budget.charge(request.project_id, cost))

        return ClaudeSDKRunOutput(
            stop_reason=stop_reason,
            text="\n".join(text_parts),
            turns=turns,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_write_tokens=cache_write_tokens,
            cache_read_tokens=cache_read_tokens,
            cost_usd=cost,
            usage_unknown=not saw_usage,
        )


def _build_permission_callback(
    permit: RunPermit,
) -> Callable[[str, Mapping[str, Any]], tuple[bool, str]]:
    """Second-line permission guard enforcing MCP-only DiAGRI tools and zero CONTROL_TOOLS."""

    def can_use_tool(tool_name: str, _tool_input: Mapping[str, Any]) -> tuple[bool, str]:
        if tool_name in BUILTIN_SDK_DISALLOWED_TOOLS:
            return False, f"built-in SDK tool {tool_name!r} is disabled"
        if not tool_name.startswith(MCP_TOOL_PREFIX):
            return False, f"tool {tool_name!r} is outside the run's DiAGRI MCP gateway"
        bare = tool_name[len(MCP_TOOL_PREFIX) :]
        if bare in CONTROL_TOOLS:
            return False, f"control tool {bare!r} is permanently forbidden"
        if bare not in permit.tool_allowlist:
            return False, f"tool {bare!r} is not in RunPermit.tool_allowlist"
        return True, "allowed"

    return can_use_tool


def _ensure_gateway(request: HarnessRequest) -> ToolGateway:
    if isinstance(request.toolset, ToolGateway):
        return request.toolset
    raw_names = frozenset(request.toolset.names) - CONTROL_TOOLS
    reads_web = any(request.toolset.reads_web(name) for name in raw_names)
    deadline_mono = request.deadline.at if request.deadline is not None else None
    clock = request.deadline.clock if request.deadline is not None else None
    exempt = deliverable_exemptions(request.role, request.toolset)
    permit = RunPermit.issue(
        project_id=request.project_id,
        task_id=request.task.id,
        role=request.role,
        tool_allowlist=raw_names,
        deadline_monotonic=deadline_mono,
        reads_web=reads_web,
        budget_usd_cap=request.task.budget.max_cost if request.task.budget else None,
        exempt_from_deadline=exempt,
    )
    return ToolGateway(request.toolset, permit, clock=clock, budget=request.budget)


class ClaudeAgentSDKHarness:
    """``AgentHarness`` adapter for Claude Agent SDK with strict loopback ``ToolGateway`` MCP."""

    name: str = CLAUDE_AGENT_SDK_HARNESS_NAME

    def __init__(
        self,
        runner: ClaudeSDKRunner | None = None,
        *,
        client: ModelClient | None = None,
        replies: Sequence[ModelReply] | None = None,
    ) -> None:
        if runner is not None:
            self._runner: ClaudeSDKRunner = runner
        elif client is not None:
            self._runner = ScriptedClaudeSDKRunner(client)
        elif replies is not None:
            self._runner = ScriptedClaudeSDKRunner(replies)
        else:
            self._runner = _RealClaudeAgentSDKRunner()
        self.last_config: ClaudeSDKLaunchConfig | None = None
        self.last_endpoint: LoopbackMCPEndpoint | None = None
        self.last_mcp_server: LoopbackMCPGatewayServer | None = None
        self.last_gateway: ToolGateway | None = None
        self.last_cwd: Path | None = None

    async def run(self, request: HarnessRequest) -> HarnessResult:
        gateway = _ensure_gateway(request)
        self.last_gateway = gateway
        mcp_server = LoopbackMCPGatewayServer(gateway)
        self.last_mcp_server = mcp_server

        tmp_cwd = Path(tempfile.mkdtemp(prefix="diagri-claude-sdk-"))
        self.last_cwd = tmp_cwd

        endpoint: LoopbackMCPEndpoint | None = None
        try:
            os.chmod(tmp_cwd, 0o500)
            endpoint = await mcp_server.start()
            # Never retain plaintext bearer token on harness instance attributes
            self.last_endpoint = replace(endpoint, token=REDACTED)

            max_turns = (
                request.max_turns
                if request.max_turns is not None
                else request.role_config.max_calls
            )
            allowed_mcp = tuple(f"{MCP_TOOL_PREFIX}{name}" for name in gateway.names)
            config = ClaudeSDKLaunchConfig(
                model=request.role_config.model,
                system_prompt=request.system,
                user_prompt=request.user,
                max_turns=max_turns,
                effort=request.role_config.effort,
                cwd=str(tmp_cwd),
                allowed_builtin_tools=(),
                disallowed_tools=BUILTIN_SDK_DISALLOWED_TOOLS,
                allowed_mcp_tools=allowed_mcp,
                setting_sources=(),
                mcp_servers={
                    MCP_SERVER_NAME: {
                        "type": "http",
                        "url": endpoint.url,
                        "headers": {"Authorization": f"Bearer {endpoint.token}"},
                    }
                },
                can_use_tool=_build_permission_callback(gateway.permit),
                extra_args={"strict-mcp-config": None},
                permission_mode="default",
            )
            self.last_config = config.redacted()

            out = await self._runner.run(config, request)
            cost = (
                out.cost_usd
                if out.cost_usd is not None
                else request.price.cost(
                    out.input_tokens,
                    out.output_tokens,
                    out.cache_write_tokens,
                    out.cache_read_tokens,
                )
            )
            if not out.usage_unknown and cost > 0:
                gateway.record_spend(cost)

            tool_calls = out.tool_calls or tuple(
                ToolRecord(name=entry.tool_name, is_error=entry.status != "ok")
                for entry in gateway.audit_log
            )
            return HarnessResult(
                stop_reason=out.stop_reason,
                text=out.text,
                turns=out.turns,
                usage=RunUsage(
                    input_tokens=out.input_tokens,
                    output_tokens=out.output_tokens,
                    cache_write_tokens=out.cache_write_tokens,
                    cache_read_tokens=out.cache_read_tokens,
                    cost=cost,
                ),
                tool_calls=tool_calls,
                # Final prose is never trusted as a deliverable; Dispatcher observes tool outcomes.
                deliverables=(),
                web_restricted=gateway.web_restricted,
                trace=out.trace,
                metadata={
                    "harness": self.name,
                    "usage_unknown": out.usage_unknown,
                    "mcp_loopback_only": True,
                    "gateway_audit_count": len(gateway.audit_log),
                },
            )
        finally:
            await mcp_server.close()
            if self.last_endpoint is not None:
                self.last_endpoint = replace(self.last_endpoint, token=REDACTED)
            try:
                os.chmod(tmp_cwd, 0o700)
            except OSError:
                pass
            shutil.rmtree(tmp_cwd, ignore_errors=True)
