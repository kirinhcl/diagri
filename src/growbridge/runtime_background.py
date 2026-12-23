"""Tick steps that wait on a remote service or a long read run as background jobs.

The runtime tick runs once a second and carries the device-safety work: the executor's protection
rules, the pump watchdog and stage recovery. Notification delivery, the external heartbeat and
compute recovery wait on services outside this host, and the daily report on a thread that reads
a week of samples (``runtime_report``), so the tick only starts them and goes on: at most one job
of each name runs at a time, and a job that reaches its time limit is cancelled and reported like
a failing step. No such job writes to a device. Backups already run this way (``runtime_backup``).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

# The longest each job may run before it is cancelled (seconds). Each remote call inside a job has
# its own, shorter limit, so a call that never answers is recorded and the work behind it goes on.
JOB_LIMITS: dict[str, float] = {
    "outbox": 300.0,
    "compute": 300.0,
    "report": 300.0,
    "heartbeat": 60.0,
}
# At a stop, how long ``close`` waits for the cancelled jobs to end (seconds). The listeners'
# drains (2 x cli.GRACEFUL_SHUTDOWN_SECONDS) and runtime_auto.SHUTDOWN_HOOK_SECONDS come first;
# this bound keeps the backup, bridge and database closes inside the service stop timeout (30 s).
CLOSE_SECONDS = 3.0
log = logging.getLogger(__name__)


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
        self._held_until: dict[str, float] = {}  # event loop time
        self._closed = False

    def running(self, name: str) -> bool:
        task = self._tasks.get(name)
        return task is not None and not task.done()

    def start(self, name: str, job: Callable[[], Coroutine[Any, Any, Any]]) -> bool:
        """Start ``job`` as ``name``; ``False``, and nothing started, while ``name`` still runs
        or is held back (``hold``), or once ``close`` has been called (the runtime is stopping)."""
        if self._closed or self.running(name) or self._held(name):
            return False
        self._tasks[name] = asyncio.create_task(job(), name=f"growbridge-{name}")
        return True

    def hold(self, name: str, seconds: float) -> None:
        """Do not start ``name`` again for ``seconds``: a job that failed calls this when trying
        at every tick would only repeat the work. Its alert stays open meanwhile."""
        self._held_until[name] = asyncio.get_running_loop().time() + seconds

    def _held(self, name: str) -> bool:
        until = self._held_until.get(name)
        return until is not None and asyncio.get_running_loop().time() < until

    def _running(self) -> list[asyncio.Task[Any]]:
        return [task for task in self._tasks.values() if not task.done()]

    async def settle(self) -> None:
        """Wait until the jobs running now have ended."""
        await asyncio.gather(*self._running(), return_exceptions=True)

    async def close(self) -> None:
        """Start no further job, cancel the running ones and wait up to ``CLOSE_SECONDS`` for them
        to end. A job still running then (it ignored the cancel) is named in a warning and left
        behind, so the runtime stop goes on to the bridge."""
        self._closed = True
        running = self._running()
        if not running:
            return
        for task in running:
            task.cancel()
        _, pending = await asyncio.wait(running, timeout=CLOSE_SECONDS)
        if pending:
            names = ", ".join(sorted(task.get_name() for task in pending))
            log.warning(
                "background jobs still running %g s after the cancel, left behind: %s",
                CLOSE_SECONDS,
                names,
            )
