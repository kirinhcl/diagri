"""Tick steps that wait on a remote service run as background jobs.

The runtime tick runs once a second and carries the device-safety work: the executor's protection
rules, the pump watchdog and stage recovery. Notification delivery, the external heartbeat and
compute recovery wait on services outside this host, so the tick only starts them and goes on: at
most one job of each name runs at a time, and a job that reaches its time limit is cancelled and
reported like a failing step. Backups already run this way (``runtime_backup``).
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

# The longest each job may run before it is cancelled (seconds). Each remote call inside a job has
# its own, shorter limit, so a call that never answers is recorded and the work behind it goes on.
JOB_LIMITS: dict[str, float] = {"outbox": 300.0, "compute": 300.0, "heartbeat": 60.0}


async def within(limit: float, work: Awaitable[Any]) -> None:
    """Await ``work``; past ``limit`` seconds it is cancelled and ``TimeoutError`` is raised."""
    timer = asyncio.timeout(limit)
    try:
        async with timer:
            await work
    except TimeoutError:
        if not timer.expired():
            raise  # the work's own timeout, not this limit
        raise TimeoutError(f"did not finish within {limit:g} s") from None


class Background:
    """Named jobs the tick starts and never waits for."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._closed = False

    def running(self, name: str) -> bool:
        task = self._tasks.get(name)
        return task is not None and not task.done()

    def start(self, name: str, job: Callable[[], Coroutine[Any, Any, Any]]) -> bool:
        """Start ``job`` as ``name``; ``False``, and nothing started, while ``name`` still runs
        or once ``close`` has been called (the runtime is stopping)."""
        if self._closed or self.running(name):
            return False
        self._tasks[name] = asyncio.create_task(job(), name=f"growbridge-{name}")
        return True

    def _running(self) -> list[asyncio.Task[Any]]:
        return [task for task in self._tasks.values() if not task.done()]

    async def settle(self) -> None:
        """Wait until the jobs running now have ended."""
        await asyncio.gather(*self._running(), return_exceptions=True)

    async def close(self) -> None:
        """Start no further job, cancel the running ones and wait until they have ended."""
        self._closed = True
        running = self._running()
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
