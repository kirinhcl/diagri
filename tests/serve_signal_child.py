"""Child process of ``test_serve_signals``: runs ``serve``'s automatic-research path on loopback
ports with a stand-in runtime that writes what happens, in order, to a marks file.

Usage: python serve_signal_child.py <marks file> <data dir> <port> [<on-site port>]
"""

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

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self.mark("bridge stopped")


class StandInRuntime:
    """What ``serve`` uses of the runtime; its stop stands for closing backups and databases."""

    compute = None

    def __init__(self, mark: Marks):
        self.mark = mark
        self.bridge = StandInBridge(mark)
        self.control = SimpleNamespace(irrigating=self.irrigating)

    def irrigating(self) -> bool:  # the shutdown hook asks this before the bridge stops
        self.mark("shutdown hook ran")
        return False

    def workbench(self, role_tokens=None, client=None) -> APIRouter:
        return APIRouter()

    async def start(self) -> None:
        self.mark("started")

    async def tick(self) -> None:
        pass

    async def stop(self) -> None:
        self.mark("runtime stopped")


def main(marks: Path, data_dir: Path, port: int, lan_port: int | None) -> None:
    runtime = StandInRuntime(Marks(marks))
    growbridge.runtime.build_runtime = lambda settings, **options: runtime
    on_site = {"lan_bind": "127.0.0.1", "lan_port": lan_port} if lan_port else {}
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=data_dir,
        auto_research=True,
        port=port,
        **on_site,
    )
    cli._run_auto_research(settings)


if __name__ == "__main__":
    lan = int(sys.argv[4]) if len(sys.argv) > 4 else None
    main(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), lan)
