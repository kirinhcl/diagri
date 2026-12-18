"""Closing the backup jobs takes at most ``CLOSE_SECONDS``: a backup that ignores cancellation is
left running and named in a warning, so the runtime stop goes on to the bridge."""

import asyncio
import logging
from types import SimpleNamespace

from growbridge import runtime_backup
from growbridge.runtime import Runtime
from growbridge.runtime_background import Background
from growbridge.runtime_backup import Backups
from growbridge.sim.clock import FakeClock

WAIT_LIMIT = 2.0  # far longer than the shortened close bound below


class StuckBackup:
    """A backup that swallows every cancellation until ``release`` is called."""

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


def make_backups(tmp_path) -> Backups:
    return Backups({}, tmp_path, 3600.0, FakeClock(), lambda *_a, **_k: None, lambda *_a: None)


async def start_stuck(backups: Backups) -> StuckBackup:
    stuck = StuckBackup()
    backups.task = asyncio.create_task(stuck(), name="backup")
    await asyncio.sleep(0)  # the backup starts waiting
    return stuck


def test_the_close_bound_leaves_room_in_the_service_stop_timeout():
    assert 0 < runtime_backup.CLOSE_SECONDS <= 2.0


async def test_close_gives_up_on_a_backup_that_ignores_cancellation(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(runtime_backup, "CLOSE_SECONDS", 0.05)
    backups = make_backups(tmp_path)
    stuck = await start_stuck(backups)

    with caplog.at_level(logging.WARNING, logger=runtime_backup.__name__):
        await asyncio.wait_for(backups.close(), WAIT_LIMIT)

    assert stuck.cancels == 1
    assert backups.task is not None and not backups.task.done()  # left behind
    assert "backup" in caplog.text
    stuck.release()
    await asyncio.wait_for(backups.task, WAIT_LIMIT)


async def test_close_waits_for_a_backup_that_honours_the_cancel(tmp_path, caplog):
    backups = make_backups(tmp_path)
    backups.task = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING, logger=runtime_backup.__name__):
        await asyncio.wait_for(backups.close(), WAIT_LIMIT)

    assert backups.task.cancelled()
    assert caplog.text == ""


async def test_close_without_a_backup_returns_at_once(tmp_path):
    await asyncio.wait_for(make_backups(tmp_path).close(), WAIT_LIMIT)


async def test_a_stuck_backup_does_not_hold_up_the_bridge_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_backup, "CLOSE_SECONDS", 0.05)
    backups = make_backups(tmp_path)
    stuck = await start_stuck(backups)
    stops: list[str] = []

    async def bridge_stop() -> None:
        stops.append("bridge")

    runtime = SimpleNamespace(
        stopped=False,
        background=Background(),
        backups=backups,
        bridge=SimpleNamespace(stop=bridge_stop),
        databases=[],
    )

    await asyncio.wait_for(Runtime.stop(runtime), WAIT_LIMIT)

    assert stops == ["bridge"]
    stuck.release()
    await asyncio.wait_for(backups.task, WAIT_LIMIT)
