"""Tests for multi-provider LLM clients (OpenAI-compatible adapter and provider factory)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from agent_helpers import FakeBudget, make_tool

from growbridge.agents.llm import (
    AnthropicClient,
    ModelReply,
    OpenAICompatibleClient,
    ProviderRegistry,
    ToolCall,
    build_model_client,
    create_default_provider_registry,
    parse_openai_response,
    to_openai_messages,
    to_openai_tools,
)
from growbridge.agents.loop import run_agent
from growbridge.agents.tools import build_toolset
from growbridge.config import RoleModel
from growbridge.ports import Denied
from growbridge.sim.llm import ScriptedClient, text_reply


def _openai_json(
    *,
    content: str | None = "ok",
    tool_calls: list[dict] | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cached_tokens: int = 0,
) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    usage: dict = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
    if cached_tokens:
        usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


def _mock_client(
    responses: list[dict], *, base_url: str = "https://llm.local/v1", api_key: str = "secret"
) -> tuple[OpenAICompatibleClient, list[tuple[httpx.Request, dict]]]:
    recorded: list[tuple[httpx.Request, dict]] = []
    queue = list(responses)

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded.append((request, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json=queue.pop(0))

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = OpenAICompatibleClient(base_url=base_url, api_key=api_key, http_client=http)
    return client, recorded


async def test_openai_compatible_client_plain_reply_and_headers():
    client, recorded = _mock_client(
        [_openai_json(content="all set", prompt_tokens=120, completion_tokens=30, cached_tokens=40)]
    )
    reply = await client.create(
        model="gpt-4o",
        system="Be concise.",
        messages=[{"role": "user", "content": "status?"}],
        tools=[],
        max_tokens=512,
        effort="medium",
    )

    assert len(recorded) == 1
    req, body = recorded[0]
    assert str(req.url) == "https://llm.local/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer secret"
    assert body == {
        "model": "gpt-4o",
        "messages": [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "status?"},
        ],
        "max_tokens": 512,
    }
    assert "tools" not in body
    assert reply.stop_reason == "end_turn"
    assert reply.text == "all set"
    assert reply.tool_calls == ()
    assert (reply.input_tokens, reply.output_tokens, reply.cache_read_tokens) == (120, 30, 40)


async def test_openai_compatible_client_runs_multi_turn_tool_loop():
    tool_turn = _openai_json(
        content="Checking state.",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "get_project_state",
                    "arguments": '{"text": "hi", "count": 2}',
                },
            }
        ],
        finish_reason="tool_calls",
        prompt_tokens=50,
        completion_tokens=20,
    )
    final_turn = _openai_json(
        content="Done.", finish_reason="stop", prompt_tokens=90, completion_tokens=10
    )
    client, recorded = _mock_client([tool_turn, final_turn], api_key="")

    role = RoleModel(
        provider="openai_compatible",
        model="local-qwen",
        input_per_mtok=0.0,
        output_per_mtok=0.0,
    )
    toolset = build_toolset("orchestrator", [make_tool("get_project_state")])
    run = await run_agent(client, role, "sys prompt", "run check", toolset, FakeBudget(), "p1")

    assert run.stop_reason == "end_turn"
    assert run.text == "Done."
    assert run.turns == 2
    assert len(run.tool_calls) == 1 and run.tool_calls[0].name == "get_project_state"
    assert not run.tool_calls[0].is_error

    # First request: no auth header when api_key is empty, tools translated to OpenAI functions
    req1, body1 = recorded[0]
    assert "authorization" not in req1.headers
    assert body1["tools"][0]["type"] == "function"
    assert body1["tools"][0]["function"]["name"] == "get_project_state"
    assert "parameters" in body1["tools"][0]["function"]

    # Second request: assistant tool_calls + role="tool" result message
    _, body2 = recorded[1]
    assert [m["role"] for m in body2["messages"]] == ["system", "user", "assistant", "tool"]
    assert body2["messages"][2]["tool_calls"][0]["id"] == "call_1"
    assert body2["messages"][3]["tool_call_id"] == "call_1"
    assert "hihi" in body2["messages"][3]["content"]


@pytest.mark.parametrize(
    ("finish_reason", "tool_calls", "expected_stop"),
    [
        (
            "length",
            [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}],
            "max_tokens",
        ),
        ("content_filter", None, "refusal"),
        (
            "stop",
            [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}],
            "tool_use",
        ),
        ("stop", None, "end_turn"),
    ],
)
def test_parse_openai_response_stop_reasons(finish_reason, tool_calls, expected_stop):
    reply = parse_openai_response(
        _openai_json(content="partial", tool_calls=tool_calls, finish_reason=finish_reason)
    )
    assert reply.stop_reason == expected_stop


def test_parse_openai_response_rejects_bad_payloads():
    with pytest.raises(ValueError, match="no choices"):
        parse_openai_response({"choices": []})

    bad_args = _openai_json(
        tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{not-json"}}
        ],
        finish_reason="tool_calls",
    )
    with pytest.raises(ValueError, match="invalid JSON tool arguments"):
        parse_openai_response(bad_args)


def test_openai_client_resolves_env_vars(monkeypatch):
    monkeypatch.setenv("GROWBRIDGE_OPENAI_BASE_URL", "http://127.0.0.1:11434/v1/")
    monkeypatch.setenv("GROWBRIDGE_OPENAI_API_KEY", "env-key")
    client = OpenAICompatibleClient()
    assert client.base_url == "http://127.0.0.1:11434/v1"
    assert client.api_key == "env-key"


def test_to_openai_tools_and_messages_helpers():
    tools = to_openai_tools(
        [{"name": "t", "description": "desc", "input_schema": {"type": "object", "properties": {}}}]
    )
    assert tools == [
        {
            "type": "function",
            "function": {
                "name": "t",
                "description": "desc",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    msgs = to_openai_messages(
        "sys",
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    SimpleNamespace(type="text", text="calling"),
                    SimpleNamespace(type="tool_use", id="u1", name="t", input={"k": 1}),
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "u1", "content": "ok"}],
            },
        ],
    )
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool"]
    assert msgs[2]["tool_calls"][0]["function"]["arguments"] == '{"k": 1}'
    assert msgs[3] == {"role": "tool", "tool_call_id": "u1", "content": "ok"}


async def test_provider_factory_builds_supported_clients():
    # OpenAI-compatible from provider string and RoleModel
    oa_role = RoleModel(
        provider="openai_compatible", model="gpt-4o", input_per_mtok=2.5, output_per_mtok=10.0
    )
    assert isinstance(
        build_model_client("openai_compatible", base_url="http://x/v1"), OpenAICompatibleClient
    )
    assert isinstance(build_model_client(oa_role, base_url="http://x/v1"), OpenAICompatibleClient)

    # Scripted client from RoleModel
    scripted_role = RoleModel(provider="scripted", model="mock-v1")
    scripted = build_model_client(scripted_role, replies=[text_reply("hello")])
    assert isinstance(scripted, ScriptedClient)
    reply = await scripted.create(
        model="mock-v1", system="s", messages=[], tools=[], max_tokens=256, effort="low"
    )
    assert reply.text == "hello"

    # Anthropic client with injected SDK object
    fake_sdk = SimpleNamespace(messages=SimpleNamespace(create=None))
    anth = build_model_client(RoleModel(), client=fake_sdk)
    assert isinstance(anth, AnthropicClient) and anth.client is fake_sdk

    # claude_code requires a harness rather than standalone ModelClient
    with pytest.raises(Denied) as exc:
        build_model_client(RoleModel(provider="claude_code"))
    assert (exc.value.code, exc.value.reason) == ("unavailable", "unavailable")

    # Unknown provider raises ValueError
    with pytest.raises(ValueError, match="unknown model provider"):
        build_model_client("nonexistent")


async def test_provider_registry_supports_custom_provider_registration():
    class CustomClient:
        async def create(self, **_kwargs) -> ModelReply:
            return ModelReply(
                stop_reason="end_turn",
                text="from-custom",
                tool_calls=(),
                content=[{"type": "text", "text": "from-custom"}],
            )

    reg: ProviderRegistry = create_default_provider_registry()
    reg.register("local_custom", lambda: CustomClient())
    assert "local_custom" in reg
    client = build_model_client("local_custom", registry=reg)
    reply = await client.create(
        model="m", system="s", messages=[], tools=[], max_tokens=256, effort="low"
    )
    assert reply.text == "from-custom"
    assert ToolCall(id="1", name="a", input={}).name == "a"
