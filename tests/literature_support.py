"""Stand-ins for the literature role's outside services (no network), and Deps that use them.

Shared by the dispatch and agent test packages, like ``dispatch_env``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence

from growbridge.agents.handlers_common import Deps
from growbridge.config import LiteratureLimits
from growbridge.literature.backends import LiteratureBackends
from growbridge.literature.fetch import FetchedPage, FetchRefused
from growbridge.literature.openalex import PaperRecord
from growbridge.literature.store import SourceStore
from growbridge.literature.web_search import WebHit, WebSearchResult, WebSearchUnavailable


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakePapers:
    def __init__(self, records: Sequence[PaperRecord] = (), error: Exception | None = None):
        self.records = tuple(records)
        self.error = error
        self.queries: list[str] = []

    async def search(self, query: str, limit: int) -> tuple[PaperRecord, ...]:
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return self.records[:limit]


class FakeWeb:
    def __init__(
        self,
        hits: Sequence[WebHit] = (),
        cost: float = 0.02,
        error: WebSearchUnavailable | None = None,
    ):
        self.hits, self.cost, self.error = tuple(hits), cost, error
        self.queries: list[str] = []

    async def search(self, query: str) -> WebSearchResult:
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return WebSearchResult(hits=self.hits, cost=self.cost)


class FakeFetcher:
    """Answers each url with its page, or raises its refusal; an unknown url is a test error."""

    def __init__(self, pages: Mapping[str, FetchedPage | FetchRefused] | None = None):
        self.pages = dict(pages or {})
        self.urls: list[str] = []

    async def fetch(self, url: str) -> FetchedPage:
        self.urls.append(url)
        answer = self.pages[url]
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeBudget:
    def __init__(self):
        self.charged: list[tuple[str, float]] = []

    def charge(self, project_id: str, cost: float) -> None:
        self.charged.append((project_id, cost))


def paper(**fields) -> PaperRecord:
    values = {
        "openalex_id": "https://openalex.org/W1",
        "doi": "10.1/x",
        "title": "Light and lettuce",
        "year": 2020,
        "venue": "Journal of Leaves",
        "authors": ("A. Author", "B. Author"),
        "cited_by": 3,
        "abstract": "Leaf area rose with light up to 250 umol.",
        "oa_url": "https://example.org/w1.pdf",
        "raw": b'{"id": "https://openalex.org/W1"}',
        **fields,
    }
    return PaperRecord(**values)


def page(url: str, body: bytes = b"<p>Sow lettuce at 18 C.</p>", **fields) -> FetchedPage:
    values = {
        "url": url,
        "final_url": url,
        "status": 200,
        "content_type": "text/html",
        "charset": "utf-8",
        "body": body,
        "fetched_at": 0.0,
        **fields,
    }
    return FetchedPage(**values)


def literature_deps(
    env,
    tmp_path,
    *,
    papers: FakePapers | None = None,
    web: FakeWeb | None = None,
    fetcher: FakeFetcher | None = None,
    limits: LiteratureLimits | None = None,
    **overrides,
) -> Deps:
    """``env.make_deps`` with fake literature backends, a source store and a recording budget."""
    backends = LiteratureBackends(
        papers=papers or FakePapers(), web=web or FakeWeb(), fetcher=fetcher or FakeFetcher()
    )
    values = {
        "literature": backends,
        "sources": SourceStore(tmp_path / "sources"),
        "budget": FakeBudget(),
        "literature_limits": limits or LiteratureLimits(),
        **overrides,
    }
    return env.make_deps(**values)
