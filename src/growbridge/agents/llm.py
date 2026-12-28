"""Model client port, provider adapters, and client factory (architecture doc §11.7).

Credentials are never passed in configuration files: adapters resolve them from the environment
unless explicitly injected by callers (for example in tests). Optional SDKs (such as
``anthropic``) are imported lazily so the package works without them.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import httpx

from growbridge.archive.models import Model
from growbridge.ports import Denied

if TYPE_CHECKING:
    from growbridge.config import RoleModel

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
CACHE_WRITE_FACTOR = 1.25  # a 5-minute cache write, per unit of input price
CACHE_READ_FACTOR = 0.1  # the highest documented cache read rate, per unit of input price


class ToolCall(Model):
    id: str
    name: str
    input: dict[str, Any]


class ModelReply(Model):
    stop_reason: str
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    content: Any = None  # the assistant content, replayed verbatim on the next request
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0


class TokenPrice(Model):
    """USD per million tokens, used for budget accounting only.

    The defaults are the list price of ``claude-opus-5-5`` (the default model), with the cache
    written for 5 minutes. A role that runs another model must pass that model's price to
    ``run_agent``.
    """

    input_per_mtok: float = 4.0
    output_per_mtok: float = 20.0
    cache_write_per_mtok: float = 5.0
    cache_read_per_mtok: float = 0.2

    @classmethod
    def from_stated(cls, input_per_mtok: float, output_per_mtok: float) -> TokenPrice:
        """A configured model's price. Its cache prices follow from its input price: a 5-minute
        write is 1.25 times the input price, and a read is charged at 0.1 times, the highest
        documented read rate, so the budget never charges less than the model costs."""
        return cls(
            input_per_mtok=input_per_mtok,
            output_per_mtok=output_per_mtok,
            cache_write_per_mtok=input_per_mtok * CACHE_WRITE_FACTOR,
            cache_read_per_mtok=input_per_mtok * CACHE_READ_FACTOR,
        )

    def cost(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_write_tokens: int = 0,
        cache_read_tokens: int = 0,
    ) -> float:
        return (
            input_tokens * self.input_per_mtok
            + output_tokens * self.output_per_mtok
            + cache_write_tokens * self.cache_write_per_mtok
            + cache_read_tokens * self.cache_read_per_mtok
        ) / 1_000_000


DEFAULT_PRICE = TokenPrice()


class ModelClient(Protocol):
    async def create(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[dict],
        tools: Sequence[dict],
        max_tokens: int,
        effort: str,
    ) -> ModelReply: ...


def parse_response(response: Any) -> ModelReply:
    """Turn an SDK message into a ``ModelReply``; the content blocks are kept as they came."""
    blocks = list(response.content)
    text = "".join(b.text for b in blocks if b.type == "text")
    calls = tuple(
        ToolCall(id=b.id, name=b.name, input=dict(b.input)) for b in blocks if b.type == "tool_use"
    )
    return ModelReply(
        stop_reason=str(response.stop_reason),
        text=text,
        tool_calls=calls,
        content=response.content,
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        cache_write_tokens=_count(response.usage, "cache_creation_input_tokens"),
        cache_read_tokens=_count(response.usage, "cache_read_input_tokens"),
    )


def _count(usage: Any, field: str) -> int:
    """A cache usage field; the API leaves it empty (None) when there was nothing to count."""
    return getattr(usage, field, None) or 0


class AnthropicClient:
    """``ModelClient`` over the official SDK. No sampling parameters, no forced tool choice."""

    def __init__(self, client: Any = None):
        if client is None:
            import anthropic  # optional dependency, imported on first use

            client = anthropic.AsyncAnthropic()
        self.client = client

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
        # The role's system prompt (and the tools before it) is cached on its own, so tasks of
        # the same role share it; the top-level marker caches the conversation as it grows.
        # Both are 5-minute entries, the write ``TokenPrice`` charges for: a "1h" ttl would bill
        # writes at twice the input price, so change CACHE_WRITE_FACTOR with it.
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": list(messages),
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": effort},
            "cache_control": {"type": "ephemeral"},
        }
        if tools:
            request["tools"] = list(tools)
        return parse_response(await self.client.messages.create(**request))


def _block_attr(block: Any, key: str, default: Any = None) -> Any:
    if isinstance(block, Mapping):
        return block.get(key, default)
    return getattr(block, key, default)


def _is_loopback_host(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _has_control_chars(value: str) -> bool:
    return "\r" in value or "\n" in value


def _validate_base_url(raw_url: str, *, sends_credentials: bool) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("base_url must be a non-empty http(s) URL without CR/LF")
    cleaned = raw_url.strip()
    if not cleaned or _has_control_chars(cleaned):
        raise ValueError("base_url must be a non-empty http(s) URL without CR/LF")
    if "?" in cleaned or "#" in cleaned:
        raise ValueError("base_url must not contain a query string or fragment")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"base_url scheme must be http or https, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not contain embedded credentials (userinfo)")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain a query string or fragment")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("base_url must include a hostname")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"base_url has an invalid port: {exc}") from None
    if scheme == "http" and sends_credentials and not _is_loopback_host(hostname):
        raise ValueError(
            "refusing to send credentials over plaintext http to a non-loopback host; use https"
        )
    return cleaned.rstrip("/")


def _validate_timeout(timeout: Any) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        raise ValueError("timeout must be a finite positive number")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a finite positive number")
    return value


def _validate_headers(extra_headers: Mapping[str, str] | None) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in (extra_headers or {}).items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError("extra_headers keys and values must be strings")
        if _has_control_chars(key) or _has_control_chars(value):
            raise ValueError("extra_headers must not contain CR or LF characters")
        cleaned[key] = value
    return cleaned


def to_openai_messages(system: str, messages: Sequence[dict]) -> list[dict[str, Any]]:
    """Translate DiAGRI's Anthropic-style turn history into OpenAI chat-completions messages."""
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "user":
            if isinstance(content, str):
                out.append({"role": "user", "content": content})
            elif isinstance(content, list):
                text_parts: list[str] = []
                for block in content:
                    kind = _block_attr(block, "type")
                    if kind == "tool_result":
                        out.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(_block_attr(block, "tool_use_id", "")),
                                "content": str(_block_attr(block, "content", "")),
                            }
                        )
                    elif kind == "text":
                        text_parts.append(str(_block_attr(block, "text", "")))
                if text_parts:
                    out.append({"role": "user", "content": "".join(text_parts)})
            else:
                out.append({"role": "user", "content": "" if content is None else str(content)})
        elif role == "assistant":
            if isinstance(content, str):
                out.append({"role": "assistant", "content": content})
            elif isinstance(content, list):
                text_parts = []
                tool_calls: list[dict[str, Any]] = []
                for block in content:
                    kind = _block_attr(block, "type")
                    if kind == "text":
                        text_parts.append(str(_block_attr(block, "text", "")))
                    elif kind == "tool_use":
                        tool_calls.append(
                            {
                                "id": str(_block_attr(block, "id", "")),
                                "type": "function",
                                "function": {
                                    "name": str(_block_attr(block, "name", "")),
                                    "arguments": json.dumps(
                                        _block_attr(block, "input", {}), ensure_ascii=False
                                    ),
                                },
                            }
                        )
                text_joined = "".join(text_parts)
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": text_joined if (text_joined or not tool_calls) else None,
                }
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                out.append(assistant_msg)
            else:
                out.append(
                    {"role": "assistant", "content": "" if content is None else str(content)}
                )
        else:
            out.append(dict(message))
    return out


def to_openai_tools(tools: Sequence[dict]) -> list[dict[str, Any]]:
    """Translate DiAGRI tool schemas into OpenAI ``function`` tool definitions."""
    translated: list[dict[str, Any]] = []
    for tool in tools:
        if tool.get("type") == "function" and "function" in tool:
            translated.append(dict(tool))
            continue
        translated.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
        )
    return translated


def _extract_openai_text(raw_content: Any) -> str:
    if raw_content is None:
        return ""
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts = []
        for part in raw_content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return str(raw_content)


def _parse_tool_arguments(name: str, raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON tool arguments for {name!r}: {exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError(f"tool arguments for {name!r} must decode to a JSON object")
        return parsed
    raise ValueError(f"unsupported tool arguments type for {name!r}: {type(raw).__name__}")


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _error_summary(raw_error: Any) -> str:
    if isinstance(raw_error, Mapping):
        kind = raw_error.get("type") or raw_error.get("code")
        msg = raw_error.get("message")
        if kind and msg:
            return f"{kind}: {str(msg)[:200]}"
        if msg:
            return str(msg)[:200]
        if kind:
            return str(kind)[:200]
    return str(raw_error)[:200]


def parse_openai_response(payload: Any) -> ModelReply:
    """Turn an OpenAI-compatible ``/chat/completions`` JSON body into a ``ModelReply``."""
    if not isinstance(payload, Mapping):
        raise ValueError(
            f"OpenAI-compatible response must be a JSON object, got {type(payload).__name__}"
        )
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        if "error" in payload:
            raise ValueError(
                f"OpenAI-compatible endpoint returned error: {_error_summary(payload['error'])}"
            )
        raise ValueError("OpenAI-compatible response contained no choices")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ValueError("OpenAI-compatible response choice must be a JSON object")
    message = choice.get("message")
    if message is None:
        message = {}
    elif not isinstance(message, Mapping):
        raise ValueError("OpenAI-compatible response message must be a JSON object")

    text = _extract_openai_text(message.get("content"))
    raw_calls = message.get("tool_calls") or ()
    if not isinstance(raw_calls, list | tuple):
        raise ValueError("OpenAI-compatible response tool_calls must be a list")
    calls_list: list[ToolCall] = []
    for index, raw_call in enumerate(raw_calls):
        if not isinstance(raw_call, Mapping):
            raise ValueError("OpenAI-compatible tool call entry must be a JSON object")
        func = raw_call.get("function")
        if not isinstance(func, Mapping):
            raise ValueError("OpenAI-compatible tool call is missing a function object")
        raw_name = func.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("OpenAI-compatible tool call is missing a valid function name")
        name = raw_name.strip()
        raw_id = raw_call.get("id")
        call_id = (
            raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"call_{index + 1}"
        )
        args = _parse_tool_arguments(name, func.get("arguments"))
        calls_list.append(ToolCall(id=call_id, name=name, input=args))
    calls = tuple(calls_list)

    finish = choice.get("finish_reason")
    if finish == "length":
        stop_reason = "max_tokens"
    elif finish == "content_filter":
        stop_reason = "refusal"
    elif calls and finish in ("tool_calls", "function_call", "stop", None):
        stop_reason = "tool_use"
    elif finish in ("stop", "tool_calls", "function_call", None):
        stop_reason = "end_turn"
    else:
        stop_reason = str(finish)

    blocks: list[dict[str, Any]] = []
    if text:
        blocks.append({"type": "text", "text": text})
    for call in calls:
        blocks.append({"type": "tool_use", "id": call.id, "name": call.name, "input": call.input})

    raw_usage = payload.get("usage")
    usage = raw_usage if isinstance(raw_usage, Mapping) else {}
    raw_details = usage.get("prompt_tokens_details")
    details = raw_details if isinstance(raw_details, Mapping) else {}
    prompt_tokens = _non_negative_int(usage.get("prompt_tokens"))
    cache_read = _non_negative_int(details.get("cached_tokens"))
    cache_write = _non_negative_int(details.get("cache_write_tokens"))
    # OpenAI's prompt_tokens includes cached tokens, whereas DiAGRI's TokenPrice.cost() bills
    # input_tokens (uncached) and cache_read_tokens/cache_write_tokens separately.
    uncached_input = max(0, prompt_tokens - cache_read - cache_write)
    return ModelReply(
        stop_reason=stop_reason,
        text=text,
        tool_calls=calls,
        content=blocks,
        input_tokens=uncached_input,
        output_tokens=_non_negative_int(usage.get("completion_tokens")),
        cache_write_tokens=cache_write,
        cache_read_tokens=cache_read,
    )


class OpenAICompatibleClient:
    """``ModelClient`` over any OpenAI-compatible ``/chat/completions`` HTTP endpoint.

    Uses ``httpx`` (already a core dependency) with no extra SDK requirement. Resolves
    ``GROWBRIDGE_OPENAI_BASE_URL`` / ``OPENAI_BASE_URL`` and ``GROWBRIDGE_OPENAI_API_KEY`` /
    ``OPENAI_API_KEY`` from the environment when not passed explicitly.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 120.0,
        http_client: httpx.AsyncClient | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ):
        self.timeout = _validate_timeout(timeout)
        if api_key is not None:
            resolved_key = api_key
        else:
            resolved_key = (
                os.environ.get("GROWBRIDGE_OPENAI_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or ""
            )
        if not isinstance(resolved_key, str) or _has_control_chars(resolved_key):
            raise ValueError("api_key must be a string without CR or LF characters")
        self.api_key = resolved_key.strip()
        self.extra_headers = _validate_headers(extra_headers)
        sends_creds = bool(self.api_key) or any(
            k.lower() in ("authorization", "x-api-key", "api-key") and v.strip()
            for k, v in self.extra_headers.items()
        )
        resolved_url = (
            base_url
            if base_url is not None
            else (
                os.environ.get("GROWBRIDGE_OPENAI_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or DEFAULT_OPENAI_BASE_URL
            )
        )
        self.base_url = _validate_base_url(resolved_url, sends_credentials=sends_creds)
        self._http_client = http_client

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        seen: dict[str, str] = {"content-type": "Content-Type"}
        for key, value in self.extra_headers.items():
            lowered = key.lower()
            if lowered == "content-type":
                continue
            if lowered == "authorization" and self.api_key:
                continue
            if lowered in seen:
                headers.pop(seen[lowered], None)
            seen[lowered] = key
            headers[key] = value
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _post(self, url: str, body: dict[str, Any]) -> httpx.Response:
        # Never let raw httpx exceptions escape: they carry the full request URL and headers
        # (including Authorization), which would otherwise land in traces and logs.
        try:
            if self._http_client is not None:
                response = await self._http_client.post(
                    url,
                    headers=self._headers(),
                    json=body,
                    timeout=self.timeout,
                    follow_redirects=False,
                )
            else:
                async with httpx.AsyncClient(
                    timeout=self.timeout, follow_redirects=False
                ) as client:
                    response = await client.post(url, headers=self._headers(), json=body)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise RuntimeError(f"OpenAI-compatible endpoint returned HTTP {status}") from None
        except httpx.TimeoutException:
            raise TimeoutError(
                f"OpenAI-compatible request timed out after {self.timeout:g}s"
            ) from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"OpenAI-compatible request failed ({type(exc).__name__})") from None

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
        del effort  # not a universal OpenAI-compatible field; omitted for broad compatibility
        body: dict[str, Any] = {
            "model": model,
            "messages": to_openai_messages(system, messages),
            "max_tokens": max_tokens,
        }
        if tools:
            body["tools"] = to_openai_tools(tools)
        response = await self._post(f"{self.base_url}/chat/completions", body)
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("OpenAI-compatible response is not valid JSON") from None
        return parse_openai_response(payload)


ClientFactory = Callable[..., ModelClient]


def _build_anthropic(**kwargs: Any) -> ModelClient:
    return AnthropicClient(**kwargs)


def _build_openai_compatible(**kwargs: Any) -> ModelClient:
    return OpenAICompatibleClient(**kwargs)


def _build_scripted(*, client: ModelClient | None = None, **kwargs: Any) -> ModelClient:
    if kwargs:
        unknown = ", ".join(sorted(kwargs))
        raise TypeError(f"unexpected keyword argument(s) for scripted client: {unknown}")
    if client is not None:
        if not callable(getattr(client, "create", None)):
            raise TypeError("scripted client must implement ModelClient.create")
        return client
    raise Denied(
        "unavailable",
        "provider 'scripted' requires passing client=... or registering a 'scripted' factory "
        "on ProviderRegistry",
        reason="unavailable",
        params={},
    )


def _build_claude_code(**kwargs: Any) -> ModelClient:
    del kwargs
    raise Denied(
        "unavailable",
        "provider 'claude_code' requires an external agent harness rather than a standalone "
        "ModelClient",
        reason="unavailable",
        params={},
    )


class ProviderRegistry:
    """Registry of ``ModelClient`` factories keyed by provider name."""

    def __init__(self, factories: Mapping[str, ClientFactory] | None = None):
        self._factories: dict[str, ClientFactory] = dict(factories or {})

    def register(self, name: str, factory: ClientFactory, *, replace: bool = False) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("provider name must be a non-empty string")
        if name in self._factories and not replace:
            raise ValueError(f"provider {name!r} is already registered")
        self._factories[name] = factory

    def create(self, provider_or_role: str | RoleModel, **kwargs: Any) -> ModelClient:
        provider = (
            provider_or_role if isinstance(provider_or_role, str) else provider_or_role.provider
        )
        factory = self._factories.get(provider)
        if factory is None:
            raise ValueError(f"unknown model provider: {provider!r}")
        return factory(**kwargs)

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories)

    def __contains__(self, name: object) -> bool:
        return name in self._factories

    def copy(self) -> ProviderRegistry:
        return ProviderRegistry(self._factories)


def create_default_provider_registry() -> ProviderRegistry:
    """Create a fresh ``ProviderRegistry`` with DiAGRI's built-in model providers."""
    return ProviderRegistry(
        {
            "anthropic": _build_anthropic,
            "openai_compatible": _build_openai_compatible,
            "scripted": _build_scripted,
            "claude_code": _build_claude_code,
        }
    )


_DEFAULT_PROVIDER_REGISTRY = create_default_provider_registry()


def default_provider_registry() -> ProviderRegistry:
    """The shared default ``ProviderRegistry``."""
    return _DEFAULT_PROVIDER_REGISTRY


def build_model_client(
    provider_or_role: str | RoleModel = "anthropic",
    *,
    registry: ProviderRegistry | None = None,
    **kwargs: Any,
) -> ModelClient:
    """Construct a ``ModelClient`` for a provider name or ``RoleModel`` configuration."""
    active = registry if registry is not None else default_provider_registry()
    return active.create(provider_or_role, **kwargs)
