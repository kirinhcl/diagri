"""URL-only web search through Anthropic's server-side web search tool.

The model is asked to run one search and say nothing else; only each result's url, title and
age are kept. Page text (``encrypted_content``) and the model's own words are dropped, so
nothing but a pointer to a page reaches the agent, which must fetch the page to read it.
"""

from dataclasses import dataclass
from typing import Any

from growbridge.agents.llm import TokenPrice

# The basic tool: only urls and titles are wanted, and the dynamic-filtering version adds
# code-execution charges.
WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 1}
SEARCH_FEE = 0.01  # USD per search request
SEARCH_PROMPT = (
    "Run exactly one web search for the query below. Do not answer it and do not summarise "
    "the results; the search results are all that is wanted.\n\nQuery: {query}"
)
RESULT_BLOCK = "web_search_tool_result"
ERROR_TYPE = "web_search_tool_result_error"
# The error codes the web search tool documents. A failure reaches the model unwrapped, so any
# other code (text the API, or whoever answers in its place, chose) is named "unrecognised".
KNOWN_ERROR_CODES = frozenset(
    {
        "invalid_tool_input",
        "unavailable",
        "max_uses_exceeded",
        "too_many_requests",
        "query_too_long",
    }
)
UNRECOGNISED = "unrecognised"


class WebSearchUnavailable(Exception):
    """The search could not be run or the tool reported an error.

    ``cost`` is what a reply that did arrive already cost (0.0 when the call itself failed), so
    the caller can still charge it to the budget. ``replied`` says a reply arrived (and was
    paid for) even when its cost could not be read.
    """

    def __init__(self, message: str, cost: float = 0.0, *, replied: bool = False):
        super().__init__(message)
        self.cost = cost
        self.replied = replied


@dataclass(frozen=True)
class WebHit:
    url: str
    title: str
    page_age: str


@dataclass(frozen=True)
class WebSearchResult:
    hits: tuple[WebHit, ...]
    cost: float


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from an SDK object or a plain dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _hits_of(block: Any) -> tuple[tuple[WebHit, ...], str | None]:
    """The hits of one result block, and the error code if the block is an error."""
    content = _get(block, "content")
    if _get(content, "type") == ERROR_TYPE:
        code = _get(content, "error_code")
        known = isinstance(code, str) and code in KNOWN_ERROR_CODES
        return (), code if known else UNRECOGNISED
    hits = tuple(
        WebHit(
            url=_get(item, "url") or "",
            title=_get(item, "title") or "",
            page_age=_get(item, "page_age") or "",
        )
        for item in content or []
        if _get(item, "url")
    )
    return hits, None


def _request_failure(error: Exception) -> str:
    """A failed request by its exception type and HTTP status, never ``str(error)``: an API
    error's text is the error body the server chose."""
    status = getattr(error, "status_code", None)
    answered = (
        f", HTTP {status}" if isinstance(status, int) and not isinstance(status, bool) else ""
    )
    return f"web search request failed ({type(error).__name__}{answered})"


def _cost(usage: Any, price: TokenPrice) -> float:
    searches = _get(_get(usage, "server_tool_use"), "web_search_requests") or 0
    tokens = price.cost(
        _get(usage, "input_tokens") or 0,
        _get(usage, "output_tokens") or 0,
        _get(usage, "cache_creation_input_tokens") or 0,
        _get(usage, "cache_read_input_tokens") or 0,
    )
    return tokens + SEARCH_FEE * searches


class AnthropicWebSearch:
    def __init__(
        self, *, model: str, price: TokenPrice, client: Any = None, max_tokens: int = 1024
    ):
        self._client = client  # None: the SDK's own client, made at the first search
        self._model = model
        self._price = price
        self._max_tokens = max_tokens

    def _sdk(self) -> Any:
        if self._client is None:
            try:
                import anthropic  # optional dependency, imported on first use
            except ImportError as error:
                raise WebSearchUnavailable("the anthropic package is not installed") from error
            self._client = anthropic.AsyncAnthropic()
        return self._client

    async def search(self, query: str) -> WebSearchResult:
        client = self._sdk()
        try:
            response = await client.messages.create(
                model=self._model,
                max_tokens=self._max_tokens,
                messages=[{"role": "user", "content": SEARCH_PROMPT.format(query=query)}],
                tools=[WEB_SEARCH_TOOL],
                output_config={"effort": "low"},
            )
        except Exception as error:
            raise WebSearchUnavailable(_request_failure(error)) from error
        cost = 0.0
        try:
            cost = _cost(_get(response, "usage"), self._price)
            hits: list[WebHit] = []
            error_code = None
            for block in _get(response, "content") or []:
                if _get(block, "type") == RESULT_BLOCK:
                    found, error = _hits_of(block)
                    hits.extend(found)
                    error_code = error_code or error
        except (TypeError, AttributeError, ValueError) as error:
            raise WebSearchUnavailable(
                f"web search reply unreadable: {type(error).__name__}", cost, replied=True
            ) from error
        if error_code and not hits:
            raise WebSearchUnavailable(f"web search failed: {error_code}", cost, replied=True)
        return WebSearchResult(hits=tuple(hits), cost=cost)
