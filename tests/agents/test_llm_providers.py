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
    TokenPrice,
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
    finish_reason: str | None = "stop",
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


async def test_openai_compatible_client_plain_reply_headers_and_cached_token_accounting():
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
    # prompt_tokens=120 includes cached_tokens=40, so uncached input_tokens must be 80
    assert (reply.input_tokens, reply.output_tokens, reply.cache_read_tokens) == (80, 30, 40)

    # Budget cost bills 80 uncached + 40 cached (0.1x) + 30 output without double-counting cached
    price = TokenPrice.from_stated(10.0, 20.0)
    expected_cost = (80 * 10.0 + 40 * 1.0 + 30 * 20.0) / 1_000_000
    assert price.cost(
        reply.input_tokens,
        reply.output_tokens,
        reply.cache_write_tokens,
        reply.cache_read_tokens,
    ) == pytest.approx(expected_cost)


def test_cached_tokens_exceeding_prompt_tokens_clamps_uncached_input_to_zero():
    reply = parse_openai_response(_openai_json(prompt_tokens=10, cached_tokens=50))
    assert (reply.input_tokens, reply.cache_read_tokens) == (0, 50)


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

    req1, body1 = recorded[0]
    assert "authorization" not in req1.headers
    assert body1["tools"][0]["type"] == "function"
    assert body1["tools"][0]["function"]["name"] == "get_project_state"
    assert "parameters" in body1["tools"][0]["function"]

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
        (
            None,
            [{"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}],
            "tool_use",
        ),
        ("tool_calls", [], "end_turn"),
        ("function_call", [], "end_turn"),
        ("stop", None, "end_turn"),
    ],
)
def test_parse_openai_response_stop_reasons(finish_reason, tool_calls, expected_stop):
    reply = parse_openai_response(
        _openai_json(content="partial", tool_calls=tool_calls, finish_reason=finish_reason)
    )
    assert reply.stop_reason == expected_stop


def test_parse_openai_response_rejects_bad_payloads():
    for bad_root in (None, [], "string", 42):
        with pytest.raises(ValueError, match="JSON object"):
            parse_openai_response(bad_root)

    with pytest.raises(ValueError, match="no choices"):
        parse_openai_response({"choices": []})

    with pytest.raises(ValueError, match="rate_limit_error: slow down"):
        parse_openai_response({"error": {"type": "rate_limit_error", "message": "slow down"}})

    for bad_name in (None, "", "   ", 123):
        with pytest.raises(ValueError, match="valid function name"):
            parse_openai_response(
                _openai_json(
                    tool_calls=[
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": bad_name, "arguments": "{}"},
                        }
                    ],
                    finish_reason="tool_calls",
                )
            )

    bad_args = _openai_json(
        tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{not-json"}}
        ],
        finish_reason="tool_calls",
    )
    with pytest.raises(ValueError, match="invalid JSON tool arguments"):
        parse_openai_response(bad_args)


@pytest.mark.parametrize("status_code", [302, 401, 429, 500])
async def test_openai_client_sanitizes_http_status_errors(status_code):
    secret = "sk-super-secret-token-999"

    async def handler(_request: httpx.Request) -> httpx.Response:
        headers = {"Location": "https://evil-redirect.example/leak"} if status_code == 302 else {}
        return httpx.Response(status_code, headers=headers, text=f"upstream failed for {secret}")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = OpenAICompatibleClient(
        base_url="https://private-gateway.example/secret-tenant/v1",
        api_key=secret,
        http_client=http,
    )
    with pytest.raises(RuntimeError) as caught:
        await client.create(
            model="gpt-4o", system="s", messages=[], tools=[], max_tokens=64, effort="low"
        )
    message = str(caught.value)
    assert f"HTTP {status_code}" in message
    assert secret not in message
    assert "private-gateway.example" not in message
    assert "secret-tenant" not in message
    assert "evil-redirect.example" not in message
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


async def test_openai_client_sanitizes_timeout_connect_and_non_json_errors():
    secret = "sk-timeout-secret"

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out calling {request.url}", request=request)

    http_timeout = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
    client_timeout = OpenAICompatibleClient(
        base_url="https://secret.example/v1",
        api_key=secret,
        timeout=7.5,
        http_client=http_timeout,
    )
    with pytest.raises(TimeoutError) as caught_timeout:
        await client_timeout.create(
            model="m", system="s", messages=[], tools=[], max_tokens=64, effort="low"
        )
    assert "7.5s" in str(caught_timeout.value)
    assert "secret.example" not in str(caught_timeout.value)
    assert caught_timeout.value.__cause__ is None

    async def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    http_conn = httpx.AsyncClient(transport=httpx.MockTransport(connect_handler))
    client_conn = OpenAICompatibleClient(
        base_url="https://secret.example/v1", api_key=secret, http_client=http_conn
    )
    with pytest.raises(RuntimeError) as caught_conn:
        await client_conn.create(
            model="m", system="s", messages=[], tools=[], max_tokens=64, effort="low"
        )
    assert "ConnectError" in str(caught_conn.value)
    assert "secret.example" not in str(caught_conn.value)

    async def html_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>secret gateway page</body></html>")

    http_html = httpx.AsyncClient(transport=httpx.MockTransport(html_handler))
    client_html = OpenAICompatibleClient(
        base_url="https://secret.example/v1", api_key=secret, http_client=http_html
    )
    with pytest.raises(ValueError, match="not valid JSON") as caught_json:
        await client_html.create(
            model="m", system="s", messages=[], tools=[], max_tokens=64, effort="low"
        )
    assert "secret gateway page" not in str(caught_json.value)


async def test_openai_client_passes_timeout_and_follow_redirects_false_to_injected_http_client():
    captured_kwargs: list[dict] = []

    class RecordingHttpClient:
        async def post(self, url: str, **kwargs):
            captured_kwargs.append({"url": url, **kwargs})
            return httpx.Response(
                200, json=_openai_json(content="ok"), request=httpx.Request("POST", url)
            )

    client = OpenAICompatibleClient(
        base_url="https://api.example/v1",
        api_key="tok",
        timeout=42.0,
        http_client=RecordingHttpClient(),  # type: ignore[arg-type]
        extra_headers={"authorization": "Bearer stale", "X-Custom": "1"},
    )
    reply = await client.create(
        model="m", system="s", messages=[], tools=[], max_tokens=64, effort="low"
    )
    assert reply.text == "ok"
    assert len(captured_kwargs) == 1
    sent = captured_kwargs[0]
    assert sent["timeout"] == 42.0
    assert sent["follow_redirects"] is False
    # Case-insensitive Authorization deduplication: api_key wins without duplicate key
    auth_keys = [k for k in sent["headers"] if k.lower() == "authorization"]
    assert auth_keys == ["Authorization"]
    assert sent["headers"]["Authorization"] == "Bearer tok"
    assert sent["headers"]["X-Custom"] == "1"


def test_openai_client_validates_base_url_timeout_and_credentials():
    # Invalid schemes, whitespace, userinfo, query, fragment
    for bad_url in (
        "",
        "   ",
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?api-key=secret",
        "https://api.example.com/v1?",
        "https://api.example.com/v1#frag",
        "https://api.example.com/v1#",
        "https:///no-host",
    ):
        with pytest.raises(ValueError):
            OpenAICompatibleClient(base_url=bad_url, api_key="")

    # Cleartext http with credentials refused for non-loopback hosts
    with pytest.raises(ValueError, match="plaintext http"):
        OpenAICompatibleClient(base_url="http://remote.example.com/v1", api_key="secret")
    with pytest.raises(ValueError, match="plaintext http"):
        OpenAICompatibleClient(
            base_url="http://remote.example.com/v1",
            api_key="",
            extra_headers={"authorization": "Bearer secret"},
        )
    with pytest.raises(ValueError, match="plaintext http"):
        OpenAICompatibleClient(
            base_url="http://remote.example.com/v1",
            api_key="",
            extra_headers={"x-api-key": "secret"},
        )

    # Loopback http with credentials is permitted
    for loopback in (
        "http://localhost:11434/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
    ):
        assert OpenAICompatibleClient(base_url=loopback, api_key="local-key").base_url == loopback

    # Invalid timeout rejected
    for bad_timeout in (0, -5, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout"):
            OpenAICompatibleClient(base_url="https://api.example/v1", timeout=bad_timeout)  # type: ignore[arg-type]

    # CR/LF in api_key or extra_headers rejected
    with pytest.raises(ValueError, match="CR or LF"):
        OpenAICompatibleClient(base_url="https://api.example/v1", api_key="secret\n")
    with pytest.raises(ValueError, match="CR or LF"):
        OpenAICompatibleClient(
            base_url="https://api.example/v1", extra_headers={"X-Bad": "val\r\nX-Inject: 1"}
        )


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
            # Textless assistant message without tool calls must emit "" instead of None
            {"role": "assistant", "content": []},
        ],
    )
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "assistant"]
    assert msgs[2]["tool_calls"][0]["function"]["arguments"] == '{"k": 1}'
    assert msgs[3] == {"role": "tool", "tool_call_id": "u1", "content": "ok"}
    assert msgs[4] == {"role": "assistant", "content": ""}


async def test_provider_factory_builds_supported_clients():
    oa_role = RoleModel(
        provider="openai_compatible", model="gpt-4o", input_per_mtok=2.5, output_per_mtok=10.0
    )
    assert isinstance(
        build_model_client("openai_compatible", base_url="https://x.example/v1"),
        OpenAICompatibleClient,
    )
    assert isinstance(
        build_model_client(oa_role, base_url="https://x.example/v1"), OpenAICompatibleClient
    )

    scripted_role = RoleModel(provider="scripted", model="mock-v1")
    with pytest.raises(Denied) as scripted_exc:
        build_model_client(scripted_role)
    assert (scripted_exc.value.code, scripted_exc.value.reason) == ("unavailable", "unavailable")

    with pytest.raises(TypeError, match="ModelClient.create"):
        build_model_client(scripted_role, client=object())

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        build_model_client(scripted_role, replies=[text_reply("hello")])

    injected = ScriptedClient([text_reply("hello")])
    scripted = build_model_client(scripted_role, client=injected)
    assert scripted is injected
    reply = await scripted.create(
        model="mock-v1", system="s", messages=[], tools=[], max_tokens=256, effort="low"
    )
    assert reply.text == "hello"

    reg = create_default_provider_registry()
    reg.register("scripted", lambda *, replies=(): ScriptedClient(replies), replace=True)
    registered_scripted = build_model_client(
        scripted_role, registry=reg, replies=[text_reply("from-factory")]
    )
    assert isinstance(registered_scripted, ScriptedClient)
    reply2 = await registered_scripted.create(
        model="mock-v1", system="s", messages=[], tools=[], max_tokens=256, effort="low"
    )
    assert reply2.text == "from-factory"

    fake_sdk = SimpleNamespace(messages=SimpleNamespace(create=None))
    anth = build_model_client(RoleModel(), client=fake_sdk)
    assert isinstance(anth, AnthropicClient) and anth.client is fake_sdk

    with pytest.raises(Denied) as exc:
        build_model_client(RoleModel(provider="claude_code"))
    assert (exc.value.code, exc.value.reason) == ("unavailable", "unavailable")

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
    with pytest.raises(ValueError, match="non-empty"):
        reg.register("   ", lambda: CustomClient())
    reg.register("local_custom", lambda: CustomClient())
    assert "local_custom" in reg
    client = build_model_client("local_custom", registry=reg)
    reply = await client.create(
        model="m", system="s", messages=[], tools=[], max_tokens=256, effort="low"
    )
    assert reply.text == "from-custom"
    assert ToolCall(id="1", name="a", input={}).name == "a"
