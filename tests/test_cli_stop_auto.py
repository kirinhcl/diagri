"""``serve`` ends an automatic irrigation in flight before the bridge closes, on every stop.

The automatic run goes on beside the tick, so cancelling the ticker does not end it. ``serve``
hands the app a shutdown hook (``runtime_auto.before_bridge_closes``): the app's lifespan runs it
when uvicorn stops (SIGTERM, SIGINT), before its own ``bridge.stop()``. The hook cancels the
ticker, so no tick starts another automatic run, and ends the run in flight, whose pump-off then
still reaches the device. ``serve``'s ``finally`` repeats the stop (a no-op by then) and always
stops the runtime.
"""

import asyncio
import signal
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


class Control:
    """The control service as the stop hook uses it, with no pump run in flight."""

    def irrigating(self) -> bool:
        return False

    def close_for_stop(self) -> None:
        pass

    async def irrigation_ended(self) -> None:
        pass

    async def writes_ended(self) -> None:
        pass


class Bridge:
    """The runtime's bridge as the stop hook uses it."""

    def close_within(self, seconds: float) -> None:
        pass


def served(
    monkeypatch, tmp_path, order: list[str], irrigation: Irrigation, uvicorn_stop, signals=()
):
    """``serve`` over a fake runtime; ``uvicorn_stop(app)`` stands for the listeners' stop, and
    ``signals`` for the stop signals the listeners held back meanwhile."""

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

    the_bridge = Bridge()
    runtime = SimpleNamespace(
        compute=None,
        bridge=the_bridge,
        start=start,
        tick=tick,
        stop=stop,
        workbench=lambda role_tokens=None, client=None: object(),
        _auto_irrigation=irrigation,
        control=Control(),  # no person's run in flight
    )

    def create_app(settings, bridge=None, workbench=None, on_shutdown=None):
        assert bridge is the_bridge
        return SimpleNamespace(on_shutdown=on_shutdown, order=order)

    async def listeners(app, settings, stop_signals=None, on_stop=None):
        while "tick" not in order:  # serving
            await asyncio.sleep(0)
        stop_signals.extend(signals)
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


async def test_a_failing_stop_of_the_automatic_run_still_stops_the_runtime(
    monkeypatch, tmp_path, caplog
):
    order: list[str] = []

    async def forced_exit(app):  # a second SIGINT: uvicorn skips the lifespan shutdown
        return None

    irrigation = Irrigation(order, fails=True)
    settings = served(monkeypatch, tmp_path, order, irrigation, forced_exit)

    with caplog.at_level("ERROR", logger=cli.log.name), pytest.raises(SystemExit) as ended:
        await cli._serve_auto_research(settings)  # no RuntimeError comes out

    assert ended.value.code == 1  # no signal's status to keep: the failure shows in the status
    assert hook_failures(caplog) == ["the automatic run could not be ended"]
    assert order[-1] == "runtime stopped"


async def lifespan_shutdown_failing(app):
    await app.on_shutdown()  # the hook fails here; the lifespan still stops the bridge
    app.order.append("bridge stopped")


async def test_a_failing_hook_without_a_stop_signal_is_logged_once_and_exits_1(
    monkeypatch, tmp_path, caplog
):
    order: list[str] = []
    settings = served(
        monkeypatch, tmp_path, order, Irrigation(order, fails=True), lifespan_shutdown_failing
    )

    with caplog.at_level("ERROR", logger=cli.log.name), pytest.raises(SystemExit) as ended:
        await cli._serve_auto_research(settings)  # the lifespan and the finally both call it

    assert ended.value.code == 1
    assert hook_failures(caplog) == ["the automatic run could not be ended"]
    assert order[-2:] == ["bridge stopped", "runtime stopped"]


async def test_a_failing_hook_with_a_stop_signal_keeps_that_signal(monkeypatch, tmp_path, caplog):
    order: list[str] = []
    irrigation = Irrigation(order, fails=True)
    settings = served(
        monkeypatch,
        tmp_path,
        order,
        irrigation,
        lifespan_shutdown_failing,
        signals=[signal.SIGTERM],
    )

    with caplog.at_level("ERROR", logger=cli.log.name):
        held = await cli._serve_auto_research(settings)

    assert held == [signal.SIGTERM]  # raised again by the caller: the signal's exit status
    assert hook_failures(caplog) == ["the automatic run could not be ended"]
    assert "its pump may still be on" in caplog.text  # the only record of the failure
    assert order[-2:] == ["bridge stopped", "runtime stopped"]


def hook_failures(caplog) -> list[str]:
    return [str(record.exc_info[1]) for record in caplog.records if record.exc_info]
