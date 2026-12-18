"""Closing the background jobs takes at most ``CLOSE_SECONDS``: a job that ignores cancellation is
left running and named in a warning, so the runtime stop goes on to the bridge."""

import asyncio
import logging

from growbridge import runtime_background
from growbridge.runtime_background import Background

WAIT_LIMIT = 2.0  # far longer than the shortened close bound below


class StuckJob:
    """A job that swallows every cancellation until ``release`` is called."""

    def __init__(self) -> None:
        self.released = asyncio.Event()
        self.cancels = 0

    async def __call__(self) -> None:
        while not self.released.is_set():
            try:
                await self.released.wait()
            except asyncio.CancelledError:
                self.cancels += 1  # ignore it and keep waiting

    def release(self) -> None:
        self.released.set()


def test_the_close_bound_leaves_room_in_the_service_stop_timeout():
    assert 0 < runtime_background.CLOSE_SECONDS <= 5.0


async def test_close_gives_up_on_a_job_that_ignores_cancellation(monkeypatch, caplog):
    monkeypatch.setattr(runtime_background, "CLOSE_SECONDS", 0.05)
    background = Background()
    stuck = StuckJob()
    background.start("outbox", stuck)
    await asyncio.sleep(0)  # the job starts waiting

    with caplog.at_level(logging.WARNING, logger=runtime_background.__name__):
        await asyncio.wait_for(background.close(), WAIT_LIMIT)

    assert stuck.cancels == 1
    assert background.running("outbox")
    assert "outbox" in caplog.text
    stuck.release()
    await asyncio.wait_for(background.settle(), WAIT_LIMIT)


async def test_close_waits_for_jobs_that_end_when_cancelled(monkeypatch, caplog):
    monkeypatch.setattr(runtime_background, "CLOSE_SECONDS", 1.0)
    background = Background()
    ended: list[str] = []

    async def job() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ended.append("heartbeat")

    background.start("heartbeat", job)
    await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING, logger=runtime_background.__name__):
        await asyncio.wait_for(background.close(), WAIT_LIMIT)

    assert ended == ["heartbeat"]
    assert not background.running("heartbeat")
    assert caplog.text == ""


async def test_close_with_no_job_returns_at_once():
    await asyncio.wait_for(Background().close(), WAIT_LIMIT)
