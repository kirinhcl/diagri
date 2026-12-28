"""Child process of ``test_serve_signals``: runs ``serve``'s automatic-research path on loopback
ports with a stand-in runtime that writes what happens, in order, to a marks file.

Usage: python serve_signal_child.py [--pump-stays-on] [--hook-fails] [--irrigation] <marks>
       <data dir> <port> [<on-site port>]

``GET /hold`` marks "request running" and then never answers, so a stop has a request to drain.
With ``--pump-stays-on`` the stand-in's pump run never ends, so the shutdown hook keeps waiting
until its time is up (or the process is ended). With ``--hook-fails`` the shutdown hook raises
an error when it waits for the pump runs to end.

With ``--irrigation`` the runtime's control is a real ``ControlService`` over the simulated AC5,
and the listeners drain for only one second. ``GET /irrigate`` awaits a 60 s irrigation
directly, ``GET /irrigate-shielded`` through ``asyncio.shield`` (as the device panel does); both
pass the app's http middleware. "irrigation running" is marked once the pump is on. Each
pump-off write takes ``PUMP_OFF_SECONDS``, longer than the drain, so uvicorn cancels the request
while the pump-off is on its way; "pump off confirmed" is marked when it is confirmed, and the
run's end code ("record <code>") when the runtime stops.
"""

import asyncio
import sys
from pathlib import Path

from fastapi import APIRouter

import growbridge.runtime
from growbridge import cli
from growbridge.archive.db import Database
from growbridge.archive.models import ActionState, Channel, RightKind
from growbridge.config import Settings
from growbridge.control.service import ControlService
from growbridge.ports import ActionRequest, RightScope
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport

IRRIGATION_SECONDS = 60.0  # far longer than the whole stop
PUMP_OFF_SECONDS = 3.0  # longer than the shortened drain, well within the shutdown hook's time
DRAIN_SECONDS = 1  # the listeners' drain in --irrigation mode
RUN = "irrigation-1"


class Marks:
    def __init__(self, path: Path):
        self.path = path

    def __call__(self, text: str) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(text + "\n")


class StandInBridge:
    def __init__(self, mark: Marks, real: Bridge | None = None):
        self.mark = mark
        self.real = real  # the bridge the control service writes through, if any
        self.stopped = False

    async def start(self) -> None:
        pass

    def close_within(self, seconds: float) -> None:
        if self.real is not None:
            self.real.close_within(seconds)

    async def stop(self) -> None:  # like the real bridge, stopping it again does nothing
        if not self.stopped:
            self.stopped = True
            if self.real is not None:
                await self.real.stop()
            self.mark("bridge stopped")


class StandInControl:
    """The control service's stop, for the modes without a pump run of their own."""

    def __init__(self, mark: Marks, pump_stays_on: bool, hook_fails: bool):
        self.mark = mark
        self.pump_stays_on = pump_stays_on
        self.hook_fails = hook_fails

    def close_for_stop(self) -> None:
        pass

    def irrigating(self) -> bool:
        return self.pump_stays_on

    async def irrigation_ended(self) -> None:  # the shutdown hook waits here
        self.mark("shutdown hook ran")
        if self.hook_fails:
            raise RuntimeError("stand-in hook failure")
        if self.pump_stays_on:
            await asyncio.Event().wait()

    async def writes_ended(self) -> None:
        pass


class StandInRuntime:
    """What ``serve`` uses of the runtime; its stop stands for closing backups and databases and,
    like the real runtime's, stops the bridge."""

    compute = None

    def __init__(self, mark: Marks, flags: set[str], settings: Settings):
        self.mark = mark
        self.settings = settings
        self.irrigation = "--irrigation" in flags
        self.bridge = StandInBridge(mark)
        self.control = StandInControl(mark, "--pump-stays-on" in flags, "--hook-fails" in flags)
        self.db: Database | None = None
        self.sim: SimulatedTransport | None = None
        self.number = 0

    def workbench(self, role_tokens=None, client=None) -> APIRouter:
        router = APIRouter()

        @router.get("/hold")
        async def hold() -> None:
            self.mark("request running")
            await asyncio.Event().wait()

        @router.get("/irrigate")
        async def irrigate() -> None:
            await self._watched(self.control.irrigate(self._request(), IRRIGATION_SECONDS))

        @router.get("/irrigate-shielded")
        async def irrigate_shielded() -> None:
            run = asyncio.ensure_future(self.control.irrigate(self._request(), IRRIGATION_SECONDS))
            await self._watched(asyncio.shield(run))

        return router

    def _request(self) -> ActionRequest:
        return ActionRequest(
            request_id=RUN, right_number=self.number, channel=Channel.PUMP, level=1, trigger="t"
        )

    async def _watched(self, run) -> None:
        async def pump_on() -> None:
            while not (self.control.irrigating() and self.pump_writes() == [1]):
                await asyncio.sleep(0.01)
            self.mark("irrigation running")

        watcher = asyncio.create_task(pump_on())
        try:
            await run
        finally:
            watcher.cancel()

    def pump_writes(self) -> list[int]:
        writes = [c for c in self.sim.commands if c["method"] == "setConfigField"]
        return [c["params"]["O4"]["mOnOff"] for c in writes if "O4" in c["params"]]

    async def start(self) -> None:
        if self.irrigation:
            await self._start_control()
        self.mark("started")

    async def _start_control(self) -> None:
        self.sim = sim = SimulatedTransport()
        send = sim.send

        async def slow_pump_off(command):
            params = command.get("params", {})
            if command["method"] == "setConfigField" and params.get("O4", {}).get("mOnOff") == 0:
                await asyncio.sleep(PUMP_OFF_SECONDS)
            await send(command)

        sim.send = slow_pump_off
        clock = FakeClock()
        real = Bridge(self.settings, lambda _: sim, clock=clock)
        await real.start()
        while not real.identity:
            await asyncio.sleep(0.01)
        self.bridge = StandInBridge(self.mark, real)
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.settings.data_dir / "control.sqlite3")
        control = ControlService(real, self.db, clock, "host-a")
        control.register_host()
        await control.startup()
        switch_off = control._switch_pump_off

        async def marked_off():
            outcome = await switch_off()
            if outcome.state is ActionState.CONFIRMED:
                self.mark("pump off confirmed")
            return outcome

        control._switch_pump_off = marked_off
        ended = control.irrigation_ended

        async def marked_wait() -> None:
            self.mark("shutdown hook ran")
            await ended()

        control.irrigation_ended = marked_wait
        scope = RightScope(device_id=control.device_id, channels=(Channel.PUMP,))
        self.number = control.grant(RightKind.MANUAL, scope, operator="alice")
        self.control = control

    async def tick(self) -> None:
        pass

    async def stop(self) -> None:
        await self.bridge.stop()
        if self.irrigation:
            record = self.control.receipt(RUN)
            self.mark(f"record {record.ended_early_code if record else None}")
            self.db.close()
        self.mark("runtime stopped")


def main(args: list[str]) -> None:
    known = {"--pump-stays-on", "--hook-fails", "--irrigation"}
    flags = {each for each in args if each in known}
    marks, data_dir, port, *lan = [each for each in args if each not in known]
    on_site = {"lan_bind": "127.0.0.1", "lan_port": int(lan[0])} if lan else {}
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=Path(data_dir),
        auto_research=True,
        port=int(port),
        controls_enabled=True,
        pump_cooldown_seconds=0,
        max_pump_seconds=IRRIGATION_SECONDS,
        **on_site,
    )
    runtime = StandInRuntime(Marks(Path(marks)), flags, settings)
    growbridge.runtime.build_runtime = lambda settings, **options: runtime
    if runtime.irrigation:
        cli.GRACEFUL_SHUTDOWN_SECONDS = DRAIN_SECONDS
    cli._run_auto_research(settings)


if __name__ == "__main__":
    main(sys.argv[1:])
