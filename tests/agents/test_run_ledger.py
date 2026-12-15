"""The run ledger: what one literature run searched and read, learnt from its own tool results."""

import json

import pytest

from growbridge.agents.llm import ModelReply
from growbridge.agents.run_ledger import RunLedger, SeenSource, bind_ledger, current_ledger
from growbridge.agents.tools import ToolOutcome
from growbridge.ports import Denied

PAPER, ABSTRACT, PAGE, PAGE_TEXT = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
AT = "2026-12-11T10:00:00+00:00"
REPLY = ModelReply(stop_reason="tool_use")


def outcome(name: str, body: dict | str, is_error: bool = False) -> ToolOutcome:
    content = body if isinstance(body, str) else json.dumps(body)
    return ToolOutcome(name=name, content=content, is_error=is_error)


def papers_result() -> ToolOutcome:
    record = {
        "source_id": PAPER,
        "text_id": ABSTRACT,
        "url": "https://doi.org/10.1/x",
        "accessed_at": AT,
        "doi": "10.1/x",
        "title": "Light and lettuce",
        "year": 2020,
        "venue": "J",
        "authors": ["A"],
        "cited_by": 3,
        "abstract": "More light.",
        "oa_url": "",
    }
    return outcome("search_papers", {"query": "lettuce light", "results": [record]})


def fetch_result() -> ToolOutcome:
    body = {
        "source_id": PAGE,
        "text_id": PAGE_TEXT,
        "url": "https://ext.example.edu/a",
        "final_url": "https://ext.example.edu/b",
        "content_type": "text/html",
        "accessed_at": AT,
        "truncated": False,
        "page": 1,
        "pages": 1,
        "text": "Sow at 18 C.",
    }
    return outcome("fetch_source", body)


def test_the_ledger_learns_sources_and_queries_from_tool_results():
    ledger = RunLedger()
    refused = outcome("fetch_source", "Error: denied (param): address_not_public", is_error=True)
    web = outcome("search_web", {"query": "lettuce handbook", "results": []})

    ledger.observe(REPLY, [papers_result(), fetch_result(), refused])
    ledger.observe(REPLY, [web])

    paper = SeenSource(
        PAPER, ABSTRACT, "openalex", "https://doi.org/10.1/x", AT, "10.1/x", "Light and lettuce"
    )
    assert ledger.seen(PAPER) == paper
    assert ledger.seen(PAGE) == SeenSource(PAGE, PAGE_TEXT, "web", "https://ext.example.edu/b", AT)
    assert ledger.seen("e" * 64) is None
    assert ledger.seen_text(ABSTRACT) and ledger.seen_text(PAGE_TEXT)
    assert not ledger.seen_text(PAPER)
    assert ledger.openalex_records() == (paper,)
    assert ledger.queries == ("lettuce light", "lettuce handbook")


def test_a_result_that_cannot_be_read_teaches_the_ledger_nothing():
    ledger = RunLedger()
    broken = [
        outcome("fetch_source", "not json"),
        outcome("fetch_source", {"source_id": "short", "text_id": PAGE_TEXT, "final_url": "u"}),
        outcome("search_papers", {"query": 5, "results": "none"}),
        outcome("read_source", {"text_id": PAGE_TEXT, "page": 1, "pages": 1, "text": "x"}),
    ]

    ledger.observe(REPLY, broken)

    assert ledger.queries == () and ledger.openalex_records() == ()
    assert not ledger.seen_text(PAGE_TEXT)


def test_the_same_query_is_kept_once():
    ledger = RunLedger()
    ledger.observe(REPLY, [papers_result(), papers_result()])
    assert ledger.queries == ("lettuce light",)


def test_take_counts_calls_up_to_the_limit():
    ledger = RunLedger()
    ledger.take("fetch_source", 2)
    ledger.take("fetch_source", 2)
    ledger.take("search_web", 1)  # each tool has its own count

    with pytest.raises(Denied) as caught:
        ledger.take("fetch_source", 2)

    assert caught.value.code == "quota" and caught.value.reason == "literature_run_limit"
    assert caught.value.params == {"tool": "fetch_source", "limit": 2}


def test_the_ledger_is_known_only_inside_its_run():
    ledger = RunLedger()
    with pytest.raises(Denied) as caught:
        current_ledger()
    assert caught.value.reason == "no_run"

    with bind_ledger(ledger):
        assert current_ledger() is ledger

    with pytest.raises(Denied):
        current_ledger()
