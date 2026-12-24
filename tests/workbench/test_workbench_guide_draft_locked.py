"""A guide draft while another program holds the database the draft is recorded in: nothing is paid
for during a lock, and a draft that was paid for is kept, once."""

import asyncio
import logging
import sqlite3

import pytest
from test_workbench_guide import GUIDE, new_project, start
from test_workbench_guide_draft import (
    DRAFT,
    ROMAINE_NAME,
    Client,
    a_save,
    blocks_of,
    call_record,
    detail,
    drafted_steps,
    post_draft,
    questioned,
    replies_of,
    with_crop,
)
from workbench_support import SECRET, Bench

from growbridge.agents.budget import CallBudget
from growbridge.archive.db import Database
from growbridge.archive.models import Budget
from growbridge.guide.advisor import GuideAdvisor
from growbridge.guide.services import GuideServices
from growbridge.guide.steps import ANSWERED

LIMIT = 10.0
DRAFT_ROUTE = "/wb/guide/sessions/{session_id}/draft"


class SlowNcbi:
    """A species lookup that never answers; ``asked`` says that it was reached."""

    def __init__(self):
        self.asked = asyncio.Event()

    async def lookup(self, _names):
        self.asked.set()
        await asyncio.Event().wait()


class Rig:
    """A guide session with its question answered."""

    def __init__(self, tmp_path, raw):
        self.client, self.ncbi = Client(replies_of(raw)), SlowNcbi()
        self.agents = Database(tmp_path / "agents.sqlite3")  # the budget's own, as in the runtime
        self.bench = Bench(tmp_path, guide_factory=self._services)
        self.bench.operators.add("alice", SECRET)
        self.operator = self.bench.lan
        assert self.bench.login(self.operator).status_code == 200
        self.project = new_project(self.bench, self.operator)
        self.budget.set(self.project, Budget(max_calls=5, max_cost=1.0))
        self.sid = start(self.bench, self.operator, self.project)
        questioned(self.bench, self.operator, self.sid)
        self.bench.db.never_wait()
        self.held: list[sqlite3.Connection] = []

    def _services(self, built: Bench) -> GuideServices:
        self.budget = CallBudget(self.agents, built.clock)
        advisor = GuideAdvisor(self.client, self.budget)
        return GuideServices(built.guide, advisor=advisor, taxonomy=self.ncbi)

    def lock(self) -> None:
        """Take the write lock as another program would."""
        self.held.append(sqlite3.connect(self.bench.db.path, isolation_level=None))
        self.held[-1].execute("BEGIN IMMEDIATE")

    def free(self) -> None:
        while self.held:
            self.held.pop().close()  # rolls back

    def lock_once_paid(self, monkeypatch) -> asyncio.Event:
        """Locked right after the cost of the call is stored; the event says so."""
        ask, paid = GuideAdvisor.ask, asyncio.Event()

        async def then_locked(advisor, *args):
            asked = await ask(advisor, *args)
            self.lock()
            paid.set()
            return asked

        monkeypatch.setattr(GuideAdvisor, "ask", then_locked)
        return paid

    def draft(self) -> asyncio.Task:
        routes = self.bench.router.routes
        route = next(route.endpoint for route in routes if route.path == DRAFT_ROUTE)
        return asyncio.create_task(route(session_id=self.sid, actor=self.bench.actor("alice")))

    def view(self) -> dict:
        return self.operator.get(f"{GUIDE}/{self.sid}").json()


@pytest.fixture
def raw() -> dict:
    return DRAFT


@pytest.fixture
def rig(tmp_path, raw):
    made = Rig(tmp_path, raw)
    yield made
    made.free()
    made.bench.db.close()
    made.agents.close()


async def test_a_paid_draft_waits_for_the_lock_and_is_stored_once(rig, monkeypatch):
    paid = rig.lock_once_paid(monkeypatch)
    drafting = rig.draft()
    async with asyncio.timeout(LIMIT):
        await paid.wait()
        await asyncio.sleep(0.3)  # the event loop runs on

        assert not drafting.done() and drafted_steps(rig.bench, rig.sid) == []
        assert rig.view()["sheet"]["drafting"] is True  # the page goes on saying so
        again = post_draft(rig.bench, rig.operator, rig.sid)
        assert (again.status_code, detail(again)["reason"]) == (409, "guide_draft_running")
        rig.free()
        view = await drafting

    assert view["sheet"]["draft"]["ok"] is True and view["sheet"]["drafting"] is False
    assert all(blocks_of(view)[step]["origin"] == "draft" for step in ANSWERED)
    assert drafted_steps(rig.bench, rig.sid) == list(ANSWERED)
    assert len(rig.client.requests) == 1
    assert rig.budget.usage(rig.project).used_calls == 1


async def test_a_save_during_the_wait_supersedes_the_draft(rig, monkeypatch):
    paid = rig.lock_once_paid(monkeypatch)
    drafting = rig.draft()
    async with asyncio.timeout(LIMIT):
        await paid.wait()
        assert not drafting.done()
        rig.free()
        a_save(rig.bench, rig.project, rig.sid)()  # before the draft's next try
        await drafting

    assert call_record(rig.bench, rig.sid)["superseded"] is True
    assert drafted_steps(rig.bench, rig.sid) == []


@pytest.mark.parametrize("freed", [True, False])
async def test_a_stop_during_the_wait_gets_one_more_try(rig, monkeypatch, caplog, freed):
    paid = rig.lock_once_paid(monkeypatch)
    drafting = rig.draft()
    async with asyncio.timeout(LIMIT):
        await paid.wait()
        if freed:
            rig.free()
        drafting.cancel()
        with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
            await drafting

    assert drafted_steps(rig.bench, rig.sid) == (list(ANSWERED) if freed else [])
    lost = [record.getMessage() for record in caplog.records if "is lost" in record.getMessage()]
    assert len(lost) == (0 if freed else 1)
    assert all(rig.sid in text and DRAFT["hypothesis"] not in text for text in lost)


@pytest.mark.parametrize("raw", [with_crop(ROMAINE_NAME)])
async def test_a_stop_during_the_species_lookup_keeps_the_draft_without_it(rig):
    drafting = rig.draft()
    async with asyncio.timeout(LIMIT):
        await rig.ncbi.asked.wait()
        drafting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await drafting

    blocks = blocks_of(rig.view())
    assert blocks["crop"]["unverified"] == [ROMAINE_NAME] and blocks["crop"]["answer"] is None
    assert blocks["treatments"]["origin"] == "draft"


def test_during_a_lock_nothing_is_asked_or_paid(rig):
    rig.lock()

    reply = post_draft(rig.bench, rig.operator, rig.sid)

    assert reply.status_code == 503 and detail(reply)["reason"] == "database_locked"
    assert rig.client.requests == [] and rig.view()["sheet"]["drafting"] is False
    rig.free()
    assert post_draft(rig.bench, rig.operator, rig.sid).status_code == 200
