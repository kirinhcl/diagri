"""Another program holds the control ledger, or the spare one: shared by the locked ledger tests."""

import json
import sqlite3
from pathlib import Path

from growbridge.archive.models import Channel, RightKind, RuleAction
from growbridge.ports import RightScope
from growbridge.sim.fixtures import make_safety

ACTIONS = "SELECT record FROM control_actions ORDER BY rowid"


class Holder:
    """Another connection that takes a database's write lock and keeps it until ``free``."""

    def __init__(self, path):
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.execute("BEGIN IMMEDIATE")

    def free(self):
        self.connection.close()  # rolls back


def spare_path(db) -> Path:
    return Path(db.path).with_name("control_late.sqlite3")


def stored(path, sql=ACTIONS) -> list[dict]:
    """What a database file holds now, as another connection sees it: the action records, or the
    details of the events."""
    reader = sqlite3.connect(path)
    try:
        return [json.loads(row[0]) for row in reader.execute(sql)]
    finally:
        reader.close()


def events_in(path, kind) -> list[dict]:
    return stored(path, f"SELECT detail FROM control_events WHERE kind = '{kind}' ORDER BY id")


def protection_right(rig) -> int:
    """The right of an approved safety rule that switches the light off."""
    return rig.service.approve_safety(make_safety(), "alice")


def care_right(rig, channel=Channel.FAN, level=1) -> int:
    levels = (RuleAction(channel=channel, level=level),)
    return rig.service.grant(RightKind.CARE, RightScope(device_id="SIMULATED", levels=levels))


def watch_first_byte(rig, monkeypatch) -> list[list[dict]]:
    """What the spare ledger's file held each time a write command reached the device."""
    seen = []
    real = rig.sim.send

    async def send(command):
        if command["method"] == "setConfigField":
            seen.append(stored(spare_path(rig.db)))
        await real(command)

    monkeypatch.setattr(rig.sim, "send", send)
    return seen
