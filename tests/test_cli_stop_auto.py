"""``serve`` ends an automatic irrigation in flight before the bridge closes, on every stop.

The automatic run goes on beside the tick, so cancelling the ticker does not end it. ``serve``
hands the app a shutdown hook (``runtime_auto.before_bridge_closes``): the app's lifespan runs it
when uvicorn stops (SIGTERM, SIGINT), before its own ``bridge.stop()``. The hook cancels the
ticker, so no tick starts another automatic run, and ends the run in flight, whose pump-off then
still reaches the device. ``serve``'s ``finally`` repeats the stop (a no-op by then) and always
stops the runtime.
"""

import asyncio
from types import SimpleNamespace

import pytest

from growbridge import cli
from growbridge.config import Settings


class Irrigation:
    """The runtime's AutoIrrigation, as the stop hook finds it; its stop is idempotent."""

    def __init__(self, order: list[str], fails: bool = False):
        self.order = order
        self.fails = fails
        self.stopped = False

    async def stop(self) -> None:
        if self.fails:
            raise RuntimeError("the automatic run could not be ended")
        if not self.stopped:
            self.stopped = True
            self.order.append("automatic run ended")


def served(monkeypatch, tmp_path, order: list[str], irrigation: Irrigation, uvicorn_stop):
    """``serve`` over a fake runtime; ``uvicorn_stop(app)`` stands for the listeners' stop."""

    async def start():
        order.append("started")

    async def tick():
        order.append("tick")
        try:
            await asyncio.Event().wait()  # a tick in progress when the stop comes
        except asyncio.CancelledError:
            order.append("ticker cancelled")
            raise

    async def stop():
        order.append("runtime stopped")

    runtime = SimpleNamespace(
        compute=None,
        bridge="the runtime's bridge",
        start=start,
        tick=tick,
        stop=stop,
        workbench=lambda role_tokens=None, client=None: object(),
        _auto_irrigation=irrigation,
        control=SimpleNamespace(irrigating=lambda: False),  # no person's run in flight
    )

    def create_app(settings, bridge=None, workbench=None, on_shutdown=None):
        assert bridge == "the runtime's bridge"
        return SimpleNamespace(on_shutdown=on_shutdown)

    async def listeners(app, settings, stop_signals=None):
        while "tick" not in order:  # serving
            await asyncio.sleep(0)
        await uvicorn_stop(app)

    monkeypatch.setattr("growbridge.runtime.build_runtime", lambda *a, **k: runtime)
    monkeypatch.setattr("growbridge.api.create_app", create_app)
    monkeypatch.setattr(cli, "_serve_listeners", listeners)
    return Settings(device="SIMULATED", token="x" * 32, data_dir=tmp_path / "d")


async def test_the_lifespan_shutdown_ends_the_run_before_the_bridge_stops(monkeypatch, tmp_path):
    order: list[str] = []

    async def lifespan_shutdown(app):  # uvicorn on SIGTERM or SIGINT, before re-raising it
        await app.on_shutdown()
        order.append("bridge stopped")

    settings = served(monkeypatch, tmp_path, order, Irrigation(order), lifespan_shutdown)

    await cli._serve_auto_research(settings)

    assert order == [
        "started",
        "tick",
        "ticker cancelled",
        "automatic run ended",
        "bridge stopped",
        "runtime stopped",
    ]


async def test_a_failing_stop_of_the_automatic_run_still_stops_the_runtime(monkeypatch, tmp_path):
    order: list[str] = []

    async def forced_exit(app):  # a second SIGINT: uvicorn skips the lifespan shutdown
        return None

    irrigation = Irrigation(order, fails=True)
    settings = served(monkeypatch, tmp_path, order, irrigation, forced_exit)

    with pytest.raises(RuntimeError, match="could not be ended"):
        await cli._serve_auto_research(settings)

    assert order[-1] == "runtime stopped"
