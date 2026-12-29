"""What one model run searched and read (design 2026-12-10, §6.1, §6.4).

The dispatcher binds a fresh ledger to each run and hands it every turn's tool outcomes once the
tools ran (``observe``). Tools read it through ``current_ledger()``: ``read_source`` pages only
through texts this run fetched or found, and a literature card may cite only a source of this
run. The ledger learns from the tool results alone, so a replay that hands back recorded results
builds the same ledger. ``take`` counts a run's calls of a limited tool, failed calls included.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from growbridge.agents.llm import ModelReply
from growbridge.agents.tools import ToolOutcome
from growbridge.ports import Denied

PAPERS_TOOL = "search_papers"
WEB_TOOL = "search_web"
FETCH_TOOL = "fetch_source"
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class SeenSource:
    """An archived source this run read: a fetched page, or a paper record and its abstract.

    ``url`` is where the bytes came from: a page's final address after redirects, or a paper's
    DOI link (its OpenAlex id without a DOI)."""

    source_id: str
    text_id: str
    kind: Literal["web", "openalex"]
    url: str
    accessed_at: str
    doi: str = ""
    title: str = ""


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _ids_of(item: Any) -> bool:
    return isinstance(item, dict) and _is_id(item.get("source_id")) and _is_id(item.get("text_id"))


def _paper(item: Any) -> SeenSource | None:
    if not _ids_of(item):
        return None
    return SeenSource(
        item["source_id"],
        item["text_id"],
        "openalex",
        _text(item.get("url")),
        _text(item.get("accessed_at")),
        _text(item.get("doi")),
        _text(item.get("title")),
    )


def _page(body: dict) -> SeenSource | None:
    if not _ids_of(body):
        return None
    return SeenSource(
        body["source_id"],
        body["text_id"],
        "web",
        _text(body.get("final_url")),
        _text(body.get("accessed_at")),
    )


class RunLedger:
    def __init__(self) -> None:
        self._sources: dict[str, SeenSource] = {}
        self._texts: set[str] = set()
        self._queries: list[str] = []
        self._taken: dict[str, int] = {}

    def record_outcome(self, outcome: ToolOutcome) -> None:
        """Learn from one tool outcome. An error result, and a result that cannot be read,
        teach nothing; this never raises."""
        if outcome.is_error or outcome.name not in (PAPERS_TOOL, WEB_TOOL, FETCH_TOOL):
            return
        try:
            body = json.loads(outcome.content)
        except ValueError:
            return
        if isinstance(body, dict):
            self._learn(outcome.name, body)

    def observe(self, reply: ModelReply, outcomes: Sequence[ToolOutcome]) -> None:
        """Learn from one turn's results (``reply`` is the turn they answer). An error result,
        and a result that cannot be read, teach nothing; this never raises."""
        for outcome in outcomes:
            self.record_outcome(outcome)

    def _learn(self, tool: str, body: dict) -> None:
        if tool == FETCH_TOOL:
            self._add(_page(body))
            return
        self._query(body.get("query"))
        results = body.get("results")
        if tool == PAPERS_TOOL and isinstance(results, list):
            for item in results:
                self._add(_paper(item))

    def _add(self, seen: SeenSource | None) -> None:
        if seen is None:
            return
        self._sources.setdefault(seen.source_id, seen)  # the same bytes again: first one kept
        self._texts.add(seen.text_id)

    def _query(self, query: Any) -> None:
        if isinstance(query, str) and query and query not in self._queries:
            self._queries.append(query)

    def seen(self, source_id: str) -> SeenSource | None:
        return self._sources.get(source_id)

    def seen_text(self, text_id: str) -> bool:
        return text_id in self._texts

    def openalex_records(self) -> tuple[SeenSource, ...]:
        return tuple(s for s in self._sources.values() if s.kind == "openalex")

    @property
    def queries(self) -> tuple[str, ...]:
        """The paper and web search queries of the run, each once, in the order first run."""
        return tuple(self._queries)

    def take(self, tool: str, limit: int) -> None:
        """Count one call of ``tool``; the call after ``limit`` of them is refused."""
        used = self._taken.get(tool, 0)
        if used >= limit:
            raise Denied(
                "quota",
                f"this run already called {tool} {limit} times, its limit",
                reason="literature_run_limit",
                params={"tool": tool, "limit": limit},
            )
        self._taken[tool] = used + 1


_LEDGER: ContextVar[RunLedger | None] = ContextVar("growbridge_run_ledger", default=None)


@contextmanager
def bind_ledger(ledger: RunLedger) -> Iterator[None]:
    token = _LEDGER.set(ledger)
    try:
        yield
    finally:
        _LEDGER.reset(token)


def current_ledger() -> RunLedger:
    """The ledger of the running dispatch; a call outside one is refused."""
    ledger = _LEDGER.get()
    if ledger is None:
        raise Denied(
            "scope",
            "no run is going on: tools only work inside a dispatched run",
            reason="no_run",
            params={},
        )
    return ledger
