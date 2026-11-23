"""Child process of ``test_serve_signals``: runs ``cli._serve_auto_research`` on a loopback port
with a stand-in runtime that writes ``started`` and ``stopped`` to a marks file.

Usage: python -I serve_signal_child.py <port> <marks file> <data dir>
"""

import asyncio
import sys
from pathlib import Path

from fastapi import APIRouter

import growbridge.runtime
from growbridge import cli
from growbridge.config import Settings


class StandInBridge:
    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


class StandInRuntime:
    compute = None

    def __init__(self, marks: Path):
        self.marks = marks
        self.bridge = StandInBridge()

    def mark(self, text: str) -> None:
        with self.marks.open("a", encoding="utf-8") as stream:
            stream.write(text + "\n")

    def workbench(self, role_tokens=None) -> APIRouter:
        return APIRouter()

    async def start(self) -> None:
        self.mark("started")

    async def tick(self) -> None:
        pass

    async def stop(self) -> None:
        self.mark("stopped")


def main(port: int, marks: Path, data_dir: Path) -> None:
    runtime = StandInRuntime(marks)
    growbridge.runtime.build_runtime = lambda settings, **options: runtime
    settings = Settings(
        device="SIMULATED", token="x" * 32, data_dir=data_dir, auto_research=True, port=port
    )
    asyncio.run(cli._serve_auto_research(settings))


if __name__ == "__main__":
    main(int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
