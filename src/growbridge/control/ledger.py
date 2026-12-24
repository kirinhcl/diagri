"""Durable state of the control service: host registration, rights, action ledger, safety.

Everything here is synchronous SQLite behind ``Database``; callers never ``await`` inside a
transaction. Rights and actions are never deleted: revoking and voiding write new facts onto
the same row, and every restart or hand-over leaves an event behind (spec 7.1, 7.9).
"""

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from growbridge.archive.db import Database
from growbridge.archive.models import (
    STORED,
    ActionRecord,
    ActionState,
    Channel,
    RightKind,
    RuleAction,
    SafetyConfig,
    WriteRight,
)
from growbridge.ports import PumpOffClearance

NAMESPACE = "control"
STEPS = (
    "CREATE TABLE control_host(device_id TEXT PRIMARY KEY, host_id TEXT NOT NULL,"
    " registered_at REAL NOT NULL)",
    "CREATE TABLE control_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE control_rights(number INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,"
    " device_id TEXT NOT NULL, recovery_number INTEGER NOT NULL, granted_at REAL NOT NULL,"
    " channels TEXT NOT NULL, levels TEXT NOT NULL, experiment_id TEXT, stage_id TEXT,"
    " run_sheet_digest TEXT, operator TEXT, revoked_at REAL)",
    "CREATE TABLE control_actions(request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,"
    " state TEXT NOT NULL, right_number INTEGER NOT NULL, record TEXT NOT NULL)",
    "CREATE INDEX control_actions_state ON control_actions(state)",
    "CREATE TABLE control_safety(id INTEGER PRIMARY KEY AUTOINCREMENT, config TEXT NOT NULL,"
    " recovery_number INTEGER NOT NULL, operator TEXT NOT NULL, approved_at REAL NOT NULL)",
    "CREATE TABLE control_events(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,"
    " kind TEXT NOT NULL, detail TEXT NOT NULL)",
)
FLAG_INTERLOCK = "interlock"
FLAG_TRANSPORT_STOPPED = "transport_stopped"
META_RECOVERY = "recovery"
META_LAST_IRRIGATION = "last_irrigation_at"
EDGE_PUMP_OFF = "edge_pump_off"  # the edge's reports, recorded by pump_guard.py (its EVENT)
INTERLOCK, PUMP_OFF, ONSITE_CHECK = "interlock", "pump_off", "onsite_check"  # their events
PUMP_OFF_COMMAND = "pump_off_command"  # an operator's "pump off", kept by sending.py
CHAIN_LIMIT = 50  # supersedes steps from an interlock's action back to its pump run
Event = tuple[float, str, dict[str, Any]]  # a control event: server time, kind, detail
Timed = tuple[float, dict[str, Any]]  # one of them without its kind


class Ledger:
    def __init__(self, db: Database):
        self.db = db
        db.migrate(NAMESPACE, STEPS)

    @contextmanager
    def transaction(self, late: bool = False) -> Iterator[None]:
        """Several writes as one step. ``late`` matters to ``LateLedger`` only."""
        with self.db.transaction():
            yield

    # --- host and flags -----------------------------------------------------------------------

    def register_host(self, device_id: str, host_id: str, at: float) -> bool:
        """Claim the device for ``host_id``; False when another host already holds it."""
        with self.db.transaction():
            row = self.db.one("SELECT host_id FROM control_host WHERE device_id = ?", (device_id,))
            if row is None:
                self.db.execute(
                    "INSERT INTO control_host VALUES (?, ?, ?)", (device_id, host_id, at)
                )
                return True
            return bool(row["host_id"] == host_id)

    def host_of(self, device_id: str) -> str | None:
        row = self.db.one("SELECT host_id FROM control_host WHERE device_id = ?", (device_id,))
        return None if row is None else str(row["host_id"])

    def meta(self, key: str, default: str = "") -> str:
        row = self.db.one("SELECT value FROM control_meta WHERE key = ?", (key,))
        return default if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO control_meta VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def flag(self, key: str) -> bool:
        return self.meta(key, "0") == "1"

    def set_flag(self, key: str, value: bool) -> None:
        self.set_meta(key, "1" if value else "0")

    def recovery(self) -> int:
        return int(self.meta(META_RECOVERY, "1"))

    def event(self, kind: str, detail: dict[str, Any], at: float) -> None:
        self.db.execute(
            "INSERT INTO control_events(at, kind, detail) VALUES (?, ?, ?)",
            (at, kind, json.dumps(detail, sort_keys=True, default=str)),
        )

    def timed_events(self, *kinds: str) -> list[tuple[float, str, dict[str, Any]]]:
        """Every control event of ``kinds`` as (server time, kind, detail), in recorded order."""
        marks = ", ".join("?" for _ in kinds)
        rows = self.db.query(
            f"SELECT at, kind, detail FROM control_events WHERE kind IN ({marks}) ORDER BY id",
            kinds,
        )
        return [(float(row["at"]), str(row["kind"]), json.loads(row["detail"])) for row in rows]

    def events(self, kind: str) -> list[dict[str, Any]]:
        """The details of every control event of ``kind``, oldest first."""
        rows = self.db.query(
            "SELECT detail FROM control_events WHERE kind = ? ORDER BY id", (kind,)
        )
        return [json.loads(row["detail"]) for row in rows]

    # --- rights -------------------------------------------------------------------------------

    def add_right(self, right: WriteRight) -> int:
        cursor = self.db.execute(
            "INSERT INTO control_rights(kind, device_id, recovery_number, granted_at, channels,"
            " levels, experiment_id, stage_id, run_sheet_digest, operator)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                right.kind.value,
                right.device_id,
                right.recovery_number,
                right.granted_at,
                json.dumps([channel.value for channel in right.channels]),
                json.dumps([level.model_dump(mode="json") for level in right.levels]),
                right.experiment_id,
                right.stage_id,
                right.run_sheet_digest,
                right.operator,
            ),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def right(self, number: int) -> WriteRight | None:
        row = self.db.one("SELECT * FROM control_rights WHERE number = ?", (number,))
        return None if row is None else _right(row)

    def active_rights(
        self, device_id: str, recovery: int, kind: RightKind | None = None
    ) -> list[WriteRight]:
        kind_value = None if kind is None else kind.value
        rows = self.db.query(
            "SELECT * FROM control_rights WHERE device_id = ? AND recovery_number = ?"
            " AND revoked_at IS NULL AND (? IS NULL OR kind = ?) ORDER BY number",
            (device_id, recovery, kind_value, kind_value),
        )
        return [_right(row) for row in rows]

    def revoke(self, number: int, at: float) -> None:
        self.db.execute(
            "UPDATE control_rights SET revoked_at = ? WHERE number = ? AND revoked_at IS NULL",
            (at, number),
        )

    def revoke_all(self, at: float) -> None:
        self.db.execute("UPDATE control_rights SET revoked_at = ? WHERE revoked_at IS NULL", (at,))

    # --- actions ------------------------------------------------------------------------------

    def action(self, request_id: str) -> tuple[ActionRecord, str] | None:
        row = self.db.one(
            "SELECT record, fingerprint FROM control_actions WHERE request_id = ?", (request_id,)
        )
        if row is None:
            return None
        return ActionRecord.model_validate_json(row["record"]), str(row["fingerprint"])

    def insert_action(self, record: ActionRecord, fingerprint: str) -> None:
        self.db.execute(
            "INSERT INTO control_actions VALUES (?, ?, ?, ?, ?)",
            (
                record.request_id,
                fingerprint,
                record.state.value,
                record.right_number,
                record.model_dump_json(),
            ),
        )

    def update_action(self, record: ActionRecord) -> None:
        self.db.execute(
            "UPDATE control_actions SET state = ?, record = ? WHERE request_id = ?",
            (record.state.value, record.model_dump_json(), record.request_id),
        )

    def put_action(self, record: ActionRecord, fingerprint: str) -> None:
        """The record as it is now, whether the ledger knows the action already or not."""
        self.db.execute(
            "INSERT INTO control_actions VALUES (?, ?, ?, ?, ?) ON CONFLICT(request_id)"
            " DO UPDATE SET state = excluded.state, record = excluded.record",
            (
                record.request_id,
                fingerprint,
                record.state.value,
                record.right_number,
                record.model_dump_json(),
            ),
        )

    def actions_in(
        self, *states: ActionState, right_number: int | None = None
    ) -> list[ActionRecord]:
        marks = ", ".join("?" for _ in states)
        rows = self.db.query(
            f"SELECT record FROM control_actions WHERE state IN ({marks})"
            " AND (? IS NULL OR right_number = ?) ORDER BY rowid",
            (*(state.value for state in states), right_number, right_number),
        )
        return [ActionRecord.model_validate_json(row["record"]) for row in rows]

    def actions_after(self, rowid: int, limit: int) -> list[tuple[int, str, str]]:
        """The next actions as (rowid, request id, record as stored), oldest first. Not parsed:
        one row that cannot be read must not hide the others."""
        rows = self.db.query(
            "SELECT rowid AS at, request_id, record FROM control_actions WHERE rowid > ?"
            " ORDER BY rowid LIMIT ?",
            (rowid, limit),
        )
        return [(int(row["at"]), str(row["request_id"]), str(row["record"])) for row in rows]

    def unsettled(self) -> list[ActionRecord]:
        return [r for r in self.actions_in(ActionState.UNKNOWN) if r.settled_at is None]

    # --- safety configuration -----------------------------------------------------------------

    def save_safety(self, config: SafetyConfig, recovery: int, operator: str, at: float) -> None:
        self.db.execute(
            "INSERT INTO control_safety(config, recovery_number, operator, approved_at)"
            " VALUES (?, ?, ?, ?)",
            (config.model_dump_json(), recovery, operator, at),
        )

    def latest_safety(self) -> tuple[SafetyConfig, int] | None:
        row = self.db.one(
            "SELECT config, recovery_number FROM control_safety ORDER BY id DESC LIMIT 1"
        )
        if row is None:
            return None
        config = SafetyConfig.model_validate_json(row["config"], context=STORED)
        return config, int(row["recovery_number"])

    def highest_safety_version(self) -> int | None:
        """The highest version ever approved on this device, in force or not (None before the
        first). Older versions of GrowBridge let the number go down, so this is not always the
        latest row's."""
        row = self.db.one(
            "SELECT MAX(CAST(json_extract(config, '$.version') AS INTEGER)) AS version"
            " FROM control_safety"
        )
        return None if row is None or row["version"] is None else int(row["version"])


def pump_off_clearance(ledger: Ledger, since: float, now: float) -> PumpOffClearance | None:
    """The evidence that a pump-off-unconfirmed interlock has cleared (``ControlPort``); raises
    when the ledger cannot be read. ``since`` is when the stage entered recovery."""
    if ledger.flag(FLAG_INTERLOCK):
        return None
    events = ledger.timed_events(INTERLOCK, PUMP_OFF, ONSITE_CHECK, EDGE_PUMP_OFF)
    episode = _episode(events, since)
    if episode is None:
        return None
    (interlock_at, interlock), (readback_at, readback) = episode
    request_id = readback.get("request_id")
    evidence = PumpOffClearance(
        pump_off_request_id=request_id if isinstance(request_id, str) else None,
        pump_off_at=readback_at,
    )
    run = _run_of(ledger, interlock.get("request_id"))
    if run is None:
        return evidence
    evidence = replace(evidence, run_request_id=run)
    reports = [d for _, kind, d in events if kind == EDGE_PUMP_OFF and d.get("request_id") == run]
    report = reports[-1] if reports else None  # the last one received decides
    if report is None or not _sent_between(report, interlock_at, now):
        return evidence
    off_at = report.get("at")
    return replace(
        evidence,
        edge_received_at=float(report["received_at"]),
        edge_off_at=float(off_at) if _number(off_at) else None,
    )


def _run_of(ledger: Ledger, request_id: Any) -> str | None:
    """The pump run an interlock's action leads back to through ``supersedes``: the interlock
    path's own pump-off records (level 0) follow the action they superseded."""
    for _ in range(CHAIN_LIMIT):
        found = ledger.action(request_id) if isinstance(request_id, str) else None
        if found is None or found[0].channel is not Channel.PUMP:
            return None
        if found[0].planned_level == 1:
            return found[0].request_id
        request_id = found[0].supersedes
    return None


def _episode(events: list[Event], since: float) -> tuple[Timed, Timed] | None:
    """The interlock a recovery that began at ``since`` is about, and the read-back that cleared
    it. The interlock is the latest interlock event at or before ``since``; the first event after
    it that clears an interlock (a confirmed pump-off of either trigger, or an on-site check)
    must be the interlock path's confirmed pump-off, at or after ``since``. None otherwise: an
    interlock cleared before the stage entered recovery belongs to another episode."""
    starts = [i for i, (at, kind, _) in enumerate(events) if kind == INTERLOCK and at <= since]
    if not starts:
        return None
    clearing = next((e for e in events[starts[-1] + 1 :] if _clears(e[1], e[2])), None)
    if clearing is None or clearing[0] < since or not _readback(clearing[1], clearing[2]):
        return None
    interlock_at, _, interlock = events[starts[-1]]
    return (interlock_at, interlock), (clearing[0], clearing[2])


def _clears(kind: str, detail: dict[str, Any]) -> bool:
    """An event that can clear the interlock (``service.py``): an on-site check, or a confirmed
    pump-off of either trigger."""
    return kind == ONSITE_CHECK or (kind == PUMP_OFF and detail.get("confirmed") is True)


def _readback(kind: str, detail: dict[str, Any]) -> bool:
    """The interlock path's confirmed pump-off: the read-back that counts as evidence."""
    return (
        kind == PUMP_OFF and detail.get("confirmed") is True and detail.get("trigger") == INTERLOCK
    )


def _sent_between(report: dict[str, Any], start: float, end: float) -> bool:
    """The edge says it sent the pump-off, the pump was not already known to be off, and the
    server received the report between ``start`` and ``end`` (never the edge's clock)."""
    received = report.get("received_at")
    sent = report.get("sent") is True and report.get("after_confirmed_off") is False
    return sent and _number(received) and start <= received <= end


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _right(row: Any) -> WriteRight:
    return WriteRight(
        number=row["number"],
        kind=RightKind(row["kind"]),
        device_id=row["device_id"],
        recovery_number=row["recovery_number"],
        granted_at=row["granted_at"],
        channels=tuple(Channel(value) for value in json.loads(row["channels"])),
        levels=tuple(RuleAction.model_validate(item) for item in json.loads(row["levels"])),
        experiment_id=row["experiment_id"],
        stage_id=row["stage_id"],
        run_sheet_digest=row["run_sheet_digest"],
        operator=row["operator"],
        revoked_at=row["revoked_at"],
    )
