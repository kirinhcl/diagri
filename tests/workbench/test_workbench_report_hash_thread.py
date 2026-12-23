"""Reading a round's report hashes its file in a thread, so the event loop (and the executor tick
that shares it) keeps going; who may read the round is checked again afterwards."""

import asyncio
import threading

import pytest
from fastapi import APIRouter
from test_workbench_rounds import _published

from growbridge.ports import Actor, Denied
from growbridge.workbench import rounds as rounds_module

STUCK_SECONDS = 5.0  # a hash that blocks the loop gives up then, so the test cannot hang
TEST_SECONDS = 20.0
ALICE = Actor(kind="operator", id="alice")


class HeldDigest:
    """``file_digest`` that waits, on whatever thread calls it, until the loop releases it."""

    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_in_time = False

    def __call__(self, path):
        self.entered.set()
        self.released_in_time = self.release.wait(STUCK_SECONDS)
        return self.real(path)

    async def reached(self) -> None:
        while not self.entered.is_set():
            await asyncio.sleep(0.001)


class OneOwner:
    """Shows every project to its owner only; the owner can change."""

    def __init__(self, owner: str):
        self.owner = owner

    def sees_project(self, actor, project_id) -> bool:
        return actor.id == self.owner

    def hand_over(self) -> None:
        self.owner = "bob"


@pytest.fixture
def held(monkeypatch):
    digest = HeldDigest(rounds_module.file_digest)
    monkeypatch.setattr(rounds_module, "file_digest", digest)
    yield digest
    digest.release.set()


def _reader(bench, access=None):
    """The report route's own coroutine function, to run it in the test's event loop."""
    router = APIRouter()
    rounds_module._steering_routes(router, lambda: None, bench.workflow, bench.archive, access)
    return next(r.endpoint for r in router.routes if r.path == "/rounds/{round_id}/report")


async def _during(held, operation, change=lambda: None):
    """Run ``operation``; the loop makes ``change`` while the digest waits."""
    running = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(held.reached(), TEST_SECONDS)
        change()
    finally:
        held.release.set()
    return await asyncio.wait_for(running, TEST_SECONDS)


async def test_reading_a_report_hashes_it_off_the_loop(bench, held):
    round_id, _ = _published(bench, {"conclusion": "uncertain"})

    body = await _during(held, _reader(bench)(round_id, ALICE))

    assert held.released_in_time, "the event loop was blocked by the digest"
    assert body["report"] == {"conclusion": "uncertain"}


async def test_a_round_handed_over_during_the_hash_is_not_shown(bench, held):
    round_id, _ = _published(bench, {"conclusion": "uncertain"})
    access = OneOwner("alice")

    with pytest.raises(Denied) as refused:
        await _during(held, _reader(bench, access)(round_id, ALICE), access.hand_over)

    assert held.released_in_time
    assert str(refused.value) == f"unknown round {round_id}"
