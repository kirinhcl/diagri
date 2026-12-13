"""A literature run replays on a data copy: tools that read the web answer from the record, the
others run against the copy and the read-only original source store."""

import hashlib
import json

import pytest
from literature_support import FakePapers, claim_paper
from test_e2e_agents import call, design, task
from test_e2e_trace_record import _trace_files

from growbridge.literature.backends import LiteratureBackends
from growbridge.literature.fetch import FetchedPage
from growbridge.literature.store import SOURCES_DIR
from growbridge.literature.web_search import WebSearchResult
from growbridge.replay_runtime import replay_file
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply

CLAIM = "Leaf area rose by 30% under 200 umol m-2 s-1 compared with 100."


class _Web:
    async def search(self, query: str) -> WebSearchResult:
        return WebSearchResult(hits=(), cost=0.0)


class _Fetcher:
    async def fetch(self, url: str) -> FetchedPage:
        raise AssertionError("fetch ran")


class ExplodingPapers:
    async def search(self, query: str, limit: int) -> tuple:
        raise AssertionError("an external tool ran during a replay")


def _backends(papers) -> LiteratureBackends:
    return LiteratureBackends(papers=papers, web=_Web(), fetcher=_Fetcher())


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


TEXT = f"Light and lettuce\n\nWe grew lettuce at two light levels. {CLAIM}"
TEXT_ID = _sha(TEXT.encode())
SOURCE_ID = _sha(claim_paper().raw)


def _card_client() -> ScriptedClient:
    """search_papers -> read_source -> propose_evidence_card -> done."""
    card = call(
        "propose_evidence_card",
        "c3",
        task_id="task-ev-lit",
        source_class="paper",
        citation="Author A (2020) Light and lettuce. Journal of Leaves",
        claim="200 umol m-2 s-1 raises leaf area",
        value=200.0,
        unit="umol m-2 s-1",
        quote=CLAIM,
        source_id=SOURCE_ID,
    )
    return ScriptedClient(
        [
            tool_reply(call("search_papers", "c1", query="lettuce light")),
            tool_reply(call("read_source", "c2", text_id=TEXT_ID)),
            tool_reply(card),
            text_reply("done"),
        ]
    )


async def _recorded(world, settings, monkeypatch, client):
    settings.model_trace = True
    monkeypatch.setattr(
        "growbridge.runtime_agents.build_backends",
        lambda *_: _backends(FakePapers([claim_paper()])),
    )
    runtime = await world.boot()
    runtime.pre_run_copies = True
    project, _protocol, _round = await design(world, runtime)
    runtime.tasks.create(task(project, "literature", "ev-lit"))
    assert await runtime.run_agents(client) == 1
    (trace_path,) = _trace_files(settings)
    return runtime, trace_path


def _listing(root) -> dict:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


async def test_a_literature_run_replays_without_the_network(world, settings, monkeypatch):
    runtime, trace_path = await _recorded(world, settings, monkeypatch, _card_client())
    store = settings.data_dir / SOURCES_DIR
    before = _listing(store)
    assert before
    monkeypatch.setattr(
        "growbridge.runtime_agents.build_backends", lambda *_: _backends(ExplodingPapers())
    )

    _source, report, _ = await replay_file(trace_path, lambda: settings)

    assert report.exit_code == 0, report
    names = [s.name for s in report.steps]
    assert names == ["search_papers", "read_source", "propose_evidence_card"]
    assert all(s.same for s in report.steps)
    assert _listing(store) == before  # the original store is never written


async def test_a_replay_with_a_missing_source_file_names_its_sha256(world, settings, monkeypatch):
    _, trace_path = await _recorded(world, settings, monkeypatch, _card_client())
    text_id = TEXT_ID
    (settings.data_dir / SOURCES_DIR / text_id).unlink()

    _source, report, _ = await replay_file(trace_path, lambda: settings)

    assert report.exit_code != 0
    first = next(s for s in report.steps if not s.same)
    assert first.name == "read_source"
    assert first.denied_code == "unavailable"
    assert text_id in (first.replayed or "")


def _no_sources_client() -> ScriptedClient:
    return ScriptedClient(
        [
            tool_reply(call("search_papers", "c1", query="lettuce light")),
            tool_reply(
                call(
                    "report_no_sources",
                    "c2",
                    task_id="task-ev-lit",
                    topics=[{"topic": "growth_cycle"}],
                )
            ),
            text_reply("done"),
        ]
    )


async def test_report_no_sources_replays_through_the_read_only_store(world, settings, monkeypatch):
    _, trace_path = await _recorded(world, settings, monkeypatch, _no_sources_client())
    store = settings.data_dir / SOURCES_DIR
    before = _listing(store)

    _source, report, _ = await replay_file(trace_path, lambda: settings)

    assert report.exit_code == 0, report
    assert _listing(store) == before


async def test_different_no_sources_bytes_are_a_difference_not_a_crash(
    world, settings, monkeypatch
):
    _, trace_path = await _recorded(world, settings, monkeypatch, _no_sources_client())
    store = settings.data_dir / SOURCES_DIR
    before = _listing(store)
    monkeypatch.setattr(
        "growbridge.agents.literature_cards.canonical_json",
        lambda value: json.dumps(value) + " ",
    )

    _source, report, _ = await replay_file(trace_path, lambda: settings)

    assert report.exit_code != 0
    assert any(not s.same and s.name == "report_no_sources" for s in report.steps)
    assert _listing(store) == before


def test_marker():
    assert pytest is not None
