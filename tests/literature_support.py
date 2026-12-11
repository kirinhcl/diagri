"""Stand-ins for the literature role's outside services (no network), Deps that use them, and a
literature run whose tools are called as the dispatcher calls them.

Shared by the dispatch and agent test packages, like ``dispatch_env``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Mapping, Sequence

import pytest

from growbridge.agents.handlers_common import Deps, bind_task
from growbridge.agents.llm import ModelReply
from growbridge.agents.run_ledger import RunLedger, bind_ledger
from growbridge.agents.tools import ToolOutcome, build_toolset
from growbridge.config import LiteratureLimits
from growbridge.literature.backends import LiteratureBackends
from growbridge.literature.fetch import FetchedPage, FetchRefused
from growbridge.literature.openalex import PaperRecord
from growbridge.literature.store import SourceStore
from growbridge.literature.web_search import WebHit, WebSearchResult, WebSearchUnavailable
from growbridge.ports import Denied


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


REPLY = ModelReply(stop_reason="tool_use")


class Run:
    """One literature run's tools, task and ledger, called as the dispatcher calls them."""

    def __init__(self, env, deps, owner: str = "literature"):
        self.env, self.deps = env, deps
        self.task = env.task(owner, f"ev-{owner}-run")
        self.ledger = RunLedger()
        self.tools = env.tools(deps)["literature"]

    async def call(self, name: str, **fields) -> ToolOutcome:
        toolset = build_toolset("literature", self.tools)
        with bind_task(self.task.id), bind_ledger(self.ledger):
            return await toolset.call(name, fields)

    async def body(self, name: str, **fields) -> dict:
        outcome = await self.call(name, **fields)
        assert not outcome.is_error, outcome.content
        self.ledger.observe(REPLY, [outcome])  # the dispatcher does this after the turn
        return json.loads(outcome.content)

    async def refusal(self, name: str, **fields) -> Denied:
        """The ``Denied`` a tool raises (the toolset text hides its reason, params)."""
        tool = next(t for t in self.tools if t.name == name)
        args = tool.input_model.model_validate(fields)
        with bind_task(self.task.id), bind_ledger(self.ledger), pytest.raises(Denied) as caught:
            result = tool.handler(args)
            if inspect.isawaitable(result):
                await result
        return caught.value


# A paper whose abstract states the claim of ``card_input``, quoted from it.
CLAIM_SENTENCE = "Leaf area rose by 30% under 200 umol m-2 s-1 compared with 100."
CARD_FIELDS = {
    "source_class": "paper",
    "citation": "Author A, Author B (2020) Light and lettuce. Journal of Leaves",
    "claim": "200 umol m-2 s-1 raises leaf area",
    "value": 200.0,
    "unit": "umol m-2 s-1",
    "quote": CLAIM_SENTENCE,
}


def claim_paper(**fields) -> PaperRecord:
    return paper(abstract=f"We grew lettuce at two light levels. {CLAIM_SENTENCE}", **fields)


async def read_paper(run: Run) -> dict:
    """Search for one paper in ``run`` (its papers backend must answer it); its result."""
    (found,) = (await run.body("search_papers", query="lettuce light"))["results"]
    return found


def card_input(task_id: str, source_id: str, **fields) -> dict:
    """A literature card proposal citing ``source_id``, by default the claim of ``claim_paper``."""
    return {**CARD_FIELDS, "task_id": task_id, "source_id": source_id, **fields}


async def card_run(env, tmp_path, *, owner: str = "literature", **deps_fields) -> tuple[Run, str]:
    """A literature run that found ``claim_paper``, and the source id of its record."""
    papers = FakePapers([claim_paper()])
    run = Run(env, literature_deps(env, tmp_path, papers=papers, **deps_fields), owner)
    found = await read_paper(run) if owner == "literature" else {"source_id": sha(b"x")}
    return run, found["source_id"]
