"""``serve`` stops in order: the ticker, then an automatic irrigation in flight, then the runtime.

The automatic run goes on beside the tick, so cancelling the ticker does not end it. The stop hook
(``runtime_auto.stop_auto``) must end it while the bridge is still open, so that the control
service's pump-off reaches the device before ``runtime.stop()`` closes the bridge.
"""

from types import SimpleNamespace

from growbridge import cli
from growbridge.config import Settings


class Irrigation:
    """The runtime's AutoIrrigation, as the stop hook finds it."""

    def __init__(self, order: list[str]):
        self.order = order

    async def stop(self) -> None:
        self.order.append("automatic run ended")


async def test_serve_ends_the_automatic_run_before_it_stops_the_runtime(monkeypatch, tmp_path):
    order: list[str] = []

    async def start():
        order.append("started")

    async def tick():
        order.append("tick")

    async def stop():
        order.append("runtime stopped")

    runtime = SimpleNamespace(
        compute=None,
        bridge=None,
        start=start,
        tick=tick,
        stop=stop,
        workbench=lambda role_tokens=None, client=None: object(),
        _auto_irrigation=Irrigation(order),
    )

    async def no_server(app, settings):
        order.append("listeners closed")

    monkeypatch.setattr("growbridge.runtime.build_runtime", lambda *a, **k: runtime)
    monkeypatch.setattr("growbridge.api.create_app", lambda *a, **k: object())
    monkeypatch.setattr(cli, "_serve_listeners", no_server)
    settings = Settings(device="SIMULATED", token="x" * 32, data_dir=tmp_path / "d")

    await cli._serve_auto_research(settings)

    ends = [step for step in order if step != "tick"]
    assert ends == ["started", "listeners closed", "automatic run ended", "runtime stopped"]
