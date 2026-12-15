"""Child process of ``test_serve_signals``: runs ``serve``'s automatic-research path on loopback
ports with a stand-in runtime that writes what happens, in order, to a marks file.

Usage: python serve_signal_child.py [--pump-stays-on] <marks> <data dir> <port> [<on-site port>]

``GET /hold`` marks "request running" and then never answers, so a stop has a request to drain.
With ``--pump-stays-on`` the stand-in's irrigation never reports its pump off, so the shutdown
hook keeps waiting until its time is up (or the process is ended).
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter

import growbridge.runtime
from growbridge import cli
from growbridge.config import Settings


class Marks:
    def __init__(self, path: Path):
        self.path = path

    def __call__(self, text: str) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(text + "\n")


class StandInBridge:
    def __init__(self, mark: Marks):
        self.mark = mark
        self.stopped = False

    async def start(self) -> None:
        pass

    async def stop(self) -> None:  # like the real bridge, stopping it again does nothing
        if not self.stopped:
            self.stopped = True
            self.mark("bridge stopped")


class StandInRuntime:
    """What ``serve`` uses of the runtime; its stop stands for closing backups and databases and,
    like the real runtime's, stops the bridge."""

    compute = None

    def __init__(self, mark: Marks, pump_stays_on: bool):
        self.mark = mark
        self.pump_stays_on = pump_stays_on
        self.asked = False
        self.bridge = StandInBridge(mark)
        self.control = SimpleNamespace(irrigating=self.irrigating)

    def irrigating(self) -> bool:  # the shutdown hook asks this before the bridge stops
        if not self.asked:
            self.asked = True
            self.mark("shutdown hook ran")
        return self.pump_stays_on

    def workbench(self, role_tokens=None, client=None) -> APIRouter:
        router = APIRouter()

        @router.get("/hold")
        async def hold() -> None:
            self.mark("request running")
            await asyncio.Event().wait()

        return router

    async def start(self) -> None:
        self.mark("started")

    async def tick(self) -> None:
        pass

    async def stop(self) -> None:
        await self.bridge.stop()
        self.mark("runtime stopped")


def main(args: list[str]) -> None:
    pump_stays_on = "--pump-stays-on" in args
    marks, data_dir, port, *lan = [each for each in args if each != "--pump-stays-on"]
    runtime = StandInRuntime(Marks(Path(marks)), pump_stays_on)
    growbridge.runtime.build_runtime = lambda settings, **options: runtime
    on_site = {"lan_bind": "127.0.0.1", "lan_port": int(lan[0])} if lan else {}
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=Path(data_dir),
        auto_research=True,
        port=int(port),
        **on_site,
    )
    cli._run_auto_research(settings)


if __name__ == "__main__":
    main(sys.argv[1:])
