"""Drive an ASGI app's lifespan in the test's own event loop, as uvicorn does.

uvicorn sends ``lifespan.startup``, serves, and on a stop (SIGTERM, SIGINT) sends
``lifespan.shutdown`` before it closes; the app's lifespan runs its shutdown then. Driving the same
messages here runs the app's real lifespan (through its middleware) beside the test's runtime,
bridge and tasks, which a TestClient would put on another thread and event loop.
"""

import asyncio
from collections.abc import Awaitable, Callable


async def run_lifespan(app, during: Callable[[], Awaitable[None]], limit: float = 10.0) -> list:
    """Start the app's lifespan, await ``during()``, shut it down; the messages the app sent."""
    inbox: asyncio.Queue = asyncio.Queue()
    sent: list[str] = []
    started = asyncio.Event()

    async def receive():
        return await inbox.get()

    async def send(message):
        sent.append(message["type"])
        if message["type"].startswith("lifespan.startup."):
            started.set()

    scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}, "state": {}}
    await inbox.put({"type": "lifespan.startup"})
    lifespan = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(started.wait(), limit)
    assert sent == ["lifespan.startup.complete"], sent
    await during()
    await inbox.put({"type": "lifespan.shutdown"})
    try:
        await asyncio.wait_for(lifespan, limit)
    except Exception:
        if sent[-1] != "lifespan.shutdown.failed":
            raise
        # as uvicorn: the app reported the failed shutdown (uvicorn logs it), then raised
    return sent
