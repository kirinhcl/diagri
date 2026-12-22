"""The macOS scan reads the log the Swift helper writes, one JSON record per newline."""

import json
from types import SimpleNamespace

import pytest

from growbridge import transport as transport_module


class ScanHelper:
    """Plays the helper's scan. Like Swift's JSONSerialization it writes UTF-8 and leaves
    U+2028, U+2029 and U+0085 unescaped; each record ends with one newline."""

    def __init__(self, names: list[str]):
        self.names = names

    async def spawn(self, *args, **kwargs):
        devices = [
            {"event": "device", "name": name, "id": f"id-{number}", "rssi": -50 - number}
            for number, name in enumerate(self.names)
        ]
        events = [{"event": "start"}, *devices, {"event": "complete", "reason": "scan_complete"}]
        text = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
        with open(args[args.index("--output") + 1], "wb") as log:
            log.write(text.encode("utf-8"))
        return self

    async def wait(self):
        return 0


@pytest.fixture
def scan(monkeypatch, tmp_path):
    async def run(names):
        monkeypatch.setattr(transport_module, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(transport_module, "build_native", lambda _: tmp_path / "App.app")
        monkeypatch.setattr(
            transport_module.asyncio, "create_subprocess_exec", ScanHelper(names).spawn
        )
        return await transport_module.scan_devices(tmp_path)

    return run


@pytest.mark.parametrize("char", ["\u2028", "\u2029", "\u0085"], ids=["2028", "2029", "0085"])
async def test_scan_reads_a_name_with_a_unicode_line_break_whole(scan, char):
    name = f"SF-left{char}right"

    assert await scan([name]) == [{"name": name, "address": "id-0", "rssi": -50}]


async def test_another_makers_name_with_a_line_break_does_not_stop_the_scan(scan):
    found = await scan(["Lamp\u2028kitchen", "SF-GGS"])

    assert found == [{"name": "SF-GGS", "address": "id-1", "rssi": -51}]
