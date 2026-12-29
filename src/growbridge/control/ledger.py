"""Durable state of the control service: host registration, rights, action ledger, safety.

Everything here is synchronous SQLite behind ``Database``; callers never ``await`` inside a
transaction. Rights and actions are never deleted: revoking and voiding write new facts onto
the same row, and every restart or hand-over leaves an event behind (spec 7.1, 7.9).
"""

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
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
    # simulated-chamber AI setpoint rights, takeover state, and write-ahead setpoint receipts
    "CREATE TABLE control_agent_rights(right_number INTEGER PRIMARY KEY,"
    " project_id TEXT NOT NULL, device_id TEXT NOT NULL, agent_role TEXT NOT NULL,"
    " run_id TEXT NOT NULL, authority_level TEXT NOT NULL, variables TEXT NOT NULL,"
    " soft_bounds TEXT NOT NULL, expires_at REAL NOT NULL, granted_at REAL NOT NULL,"
    " revoked_at REAL, revoke_reason TEXT, revoked_by TEXT)",
    "CREATE INDEX control_agent_rights_device ON control_agent_rights(device_id, revoked_at)",
    "CREATE TABLE control_chamber_takeover(device_id TEXT PRIMARY KEY,"
    " taken_over INTEGER NOT NULL DEFAULT 0, operator TEXT, taken_at REAL,"
    " reason TEXT NOT NULL DEFAULT '', handed_back_by TEXT, handed_back_at REAL)",
    "CREATE TABLE control_agent_writes(request_id TEXT PRIMARY KEY,"
    " model_action_id TEXT NOT NULL, right_number INTEGER NOT NULL, device_id TEXT NOT NULL,"
    " project_id TEXT NOT NULL, variable TEXT NOT NULL, previous_value REAL,"
    " requested_value REAL NOT NULL, applied_value REAL, state TEXT NOT NULL,"
    " authority_level TEXT NOT NULL DEFAULT 'L2', out_of_scope INTEGER NOT NULL DEFAULT 0,"
    " actor_kind TEXT NOT NULL, actor_id TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',"
    " created_at REAL NOT NULL, sent_at REAL, settled_at REAL, settled_unknown_at REAL,"
    " error TEXT, error_code TEXT)",
    "CREATE INDEX control_agent_writes_action ON control_agent_writes(model_action_id)",
    "CREATE INDEX control_agent_writes_state ON control_agent_writes(state)",
    "CREATE INDEX control_agent_writes_rate ON control_agent_writes"
    "(device_id, variable, settled_at)",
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


@dataclass(frozen=True)
class AgentWriteRecord:
    """Typed control-layer record for a simulated-chamber agent/undo/protection setpoint write."""

    request_id: str
    model_action_id: str
    right_number: int
    device_id: str
    project_id: str
    variable: str
    previous_value: float | None
    requested_value: float
    applied_value: float | None
    state: ActionState
    authority_level: str
    out_of_scope: bool
    actor_kind: str
    actor_id: str
    reason: str
    created_at: float
    sent_at: float | None
    settled_at: float | None
    settled_unknown_at: float | None
    error: str | None
    error_code: str | None


class Ledger:
    def __init__(self, db: Database):
        self.db = db
        db.migrate(NAMESPACE, STEPS)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Several writes as one step."""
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
        self.db.execute(
            "UPDATE control_agent_rights SET revoked_at = ?,"
            " revoke_reason = COALESCE(revoke_reason, 'revoked')"
            " WHERE right_number = ? AND revoked_at IS NULL",
            (at, number),
        )

    def revoke_all(self, at: float) -> None:
        self.db.execute("UPDATE control_rights SET revoked_at = ? WHERE revoked_at IS NULL", (at,))
        self.db.execute(
            "UPDATE control_agent_rights SET revoked_at = ?,"
            " revoke_reason = COALESCE(revoke_reason, 'revoke_all')"
            " WHERE revoked_at IS NULL",
            (at,),
        )

    # --- simulated-chamber agent rights, human takeover, and agent write ledger ---------------

    def add_agent_right(
        self,
        *,
        device_id: str,
        recovery_number: int,
        granted_at: float,
        project_id: str,
        agent_role: str,
        run_id: str,
        authority_level: str,
        variables: tuple[str, ...],
        soft_bounds: dict[str, dict[str, Any]],
        expires_at: float,
    ) -> int:
        """Persist a ``RightKind.AGENT`` row in ``control_rights`` and its metadata side table."""
        right = WriteRight(
            number=0,
            kind=RightKind.AGENT,
            device_id=device_id,
            recovery_number=recovery_number,
            granted_at=granted_at,
            operator=agent_role,
        )
        number = self.add_right(right)
        self.db.execute(
            "INSERT INTO control_agent_rights(right_number, project_id, device_id, agent_role,"
            " run_id, authority_level, variables, soft_bounds, expires_at, granted_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                number,
                project_id,
                device_id,
                agent_role,
                run_id,
                authority_level,
                json.dumps(list(variables)),
                json.dumps(soft_bounds, sort_keys=True),
                expires_at,
                granted_at,
            ),
        )
        return number

    def agent_right_meta(self, number: int) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM control_agent_rights WHERE right_number = ?", (number,))
        if row is None:
            return None
        return _agent_right_meta(row)

    def active_agent_rights(
        self, device_id: str, recovery: int
    ) -> list[tuple[WriteRight, dict[str, Any]]]:
        rows = self.db.query(
            "SELECT r.*, a.project_id, a.agent_role, a.run_id, a.authority_level,"
            " a.variables, a.soft_bounds, a.expires_at, a.revoke_reason, a.revoked_by"
            " FROM control_rights r"
            " JOIN control_agent_rights a ON a.right_number = r.number"
            " WHERE r.device_id = ? AND r.recovery_number = ? AND r.kind = ?"
            " AND r.revoked_at IS NULL AND a.revoked_at IS NULL"
            " ORDER BY r.number",
            (device_id, recovery, RightKind.AGENT.value),
        )
        return [(_right(row), _agent_right_meta(row)) for row in rows]

    def revoke_agent_right(
        self,
        number: int,
        at: float,
        *,
        reason: str = "revoked",
        revoked_by: str | None = None,
    ) -> None:
        self.db.execute(
            "UPDATE control_rights SET revoked_at = ? WHERE number = ? AND revoked_at IS NULL",
            (at, number),
        )
        self.db.execute(
            "UPDATE control_agent_rights SET revoked_at = ?, revoke_reason = ?, revoked_by = ?"
            " WHERE right_number = ? AND revoked_at IS NULL",
            (at, reason, revoked_by, number),
        )

    def revoke_agent_rights_for_takeover(
        self,
        device_id: str,
        operator: str,
        at: float,
        *,
        reason: str = "human_takeover",
    ) -> list[int]:
        """Atomically (inside caller's transaction) revoke every active ``RightKind.AGENT`` right
        on ``device_id``, void pending agent writes, and lock the chamber until explicit operator
        handback (D-sim-ai-setpoint-autonomy rule 4)."""
        rows = self.db.query(
            "SELECT number FROM control_rights"
            " WHERE device_id = ? AND kind = ? AND revoked_at IS NULL",
            (device_id, RightKind.AGENT.value),
        )
        revoked_ids = [int(row["number"]) for row in rows]
        if revoked_ids:
            marks = ", ".join("?" for _ in revoked_ids)
            self.db.execute(
                f"UPDATE control_rights SET revoked_at = ? WHERE number IN ({marks})",
                (at, *revoked_ids),
            )
            self.db.execute(
                "UPDATE control_agent_rights SET revoked_at = ?, revoke_reason = ?, revoked_by = ?"
                f" WHERE right_number IN ({marks}) AND revoked_at IS NULL",
                (at, reason, operator, *revoked_ids),
            )
            self.db.execute(
                "UPDATE control_agent_writes SET state = ?, settled_at = ?,"
                " error = ?, error_code = ?"
                f" WHERE right_number IN ({marks}) AND state = ?",
                (
                    ActionState.VOID.value,
                    at,
                    f"voided by human takeover ({operator})",
                    "void_takeover",
                    *revoked_ids,
                    ActionState.PENDING.value,
                ),
            )
        self.db.execute(
            "INSERT INTO control_chamber_takeover(device_id, taken_over, operator, taken_at,"
            " reason, handed_back_by, handed_back_at) VALUES (?, 1, ?, ?, ?, NULL, NULL)"
            " ON CONFLICT(device_id) DO UPDATE SET taken_over = 1, operator = excluded.operator,"
            " taken_at = excluded.taken_at, reason = excluded.reason,"
            " handed_back_by = NULL, handed_back_at = NULL",
            (device_id, operator, at, reason),
        )
        self.event(
            "agent_takeover_revoked",
            {
                "device_id": device_id,
                "operator": operator,
                "reason": reason,
                "revoked_rights": revoked_ids,
            },
            at,
        )
        return revoked_ids

    def chamber_takeover_state(self, device_id: str) -> dict[str, Any] | None:
        row = self.db.one(
            "SELECT * FROM control_chamber_takeover WHERE device_id = ?", (device_id,)
        )
        if row is None:
            return None
        return {
            "device_id": str(row["device_id"]),
            "taken_over": bool(row["taken_over"]),
            "operator": row["operator"],
            "taken_at": row["taken_at"],
            "reason": str(row["reason"]),
            "handed_back_by": row["handed_back_by"],
            "handed_back_at": row["handed_back_at"],
        }

    def handback_chamber_to_agent(self, device_id: str, operator: str, at: float) -> None:
        """Explicit human authorization restoring agent eligibility after takeover (never timed)."""
        self.db.execute(
            "INSERT INTO control_chamber_takeover(device_id, taken_over, operator, taken_at,"
            " reason, handed_back_by, handed_back_at) VALUES (?, 0, NULL, NULL, '', ?, ?)"
            " ON CONFLICT(device_id) DO UPDATE SET taken_over = 0,"
            " handed_back_by = excluded.handed_back_by,"
            " handed_back_at = excluded.handed_back_at",
            (device_id, operator, at),
        )
        self.event(
            "agent_takeover_handback",
            {"device_id": device_id, "operator": operator},
            at,
        )

    def insert_agent_write(
        self,
        *,
        request_id: str,
        model_action_id: str,
        right_number: int,
        device_id: str,
        project_id: str,
        variable: str,
        previous_value: float | None,
        requested_value: float,
        state: ActionState,
        actor_kind: str,
        actor_id: str,
        created_at: float,
        authority_level: str = "L2",
        out_of_scope: bool = False,
        reason: str = "",
    ) -> None:
        self.db.execute(
            "INSERT INTO control_agent_writes(request_id, model_action_id, right_number,"
            " device_id, project_id, variable, previous_value, requested_value, applied_value,"
            " state, authority_level, out_of_scope, actor_kind, actor_id, reason, created_at,"
            " sent_at, settled_at, settled_unknown_at, error, error_code)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL,"
            " NULL, NULL)",
            (
                request_id,
                model_action_id,
                right_number,
                device_id,
                project_id,
                variable,
                previous_value,
                requested_value,
                state.value,
                authority_level,
                int(out_of_scope),
                actor_kind,
                actor_id,
                reason,
                created_at,
            ),
        )

    def update_agent_write(
        self,
        request_id: str,
        *,
        state: ActionState,
        previous_value: float | None = None,
        applied_value: float | None = None,
        out_of_scope: bool | None = None,
        sent_at: float | None = None,
        settled_at: float | None = None,
        settled_unknown_at: float | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> None:
        out_val = None if out_of_scope is None else int(out_of_scope)
        self.db.execute(
            "UPDATE control_agent_writes SET state = ?,"
            " previous_value = COALESCE(?, previous_value),"
            " applied_value = COALESCE(?, applied_value),"
            " out_of_scope = COALESCE(?, out_of_scope),"
            " sent_at = COALESCE(?, sent_at),"
            " settled_at = COALESCE(?, settled_at),"
            " settled_unknown_at = COALESCE(?, settled_unknown_at),"
            " error = COALESCE(?, error),"
            " error_code = COALESCE(?, error_code)"
            " WHERE request_id = ?",
            (
                state.value,
                previous_value,
                applied_value,
                out_val,
                sent_at,
                settled_at,
                settled_unknown_at,
                error,
                error_code,
                request_id,
            ),
        )

    def agent_write(self, request_id: str) -> AgentWriteRecord | None:
        row = self.db.one("SELECT * FROM control_agent_writes WHERE request_id = ?", (request_id,))
        return None if row is None else _agent_write(row)

    def agent_write_by_action(self, model_action_id: str) -> AgentWriteRecord | None:
        row = self.db.one(
            "SELECT * FROM control_agent_writes WHERE model_action_id = ?"
            " ORDER BY rowid DESC LIMIT 1",
            (model_action_id,),
        )
        return None if row is None else _agent_write(row)

    def agent_writes_in(
        self, *states: ActionState, device_id: str | None = None
    ) -> list[AgentWriteRecord]:
        marks = ", ".join("?" for _ in states)
        rows = self.db.query(
            f"SELECT * FROM control_agent_writes WHERE state IN ({marks})"
            " AND (? IS NULL OR device_id = ?) ORDER BY rowid",
            (*(s.value for s in states), device_id, device_id),
        )
        return [_agent_write(row) for row in rows]

    def unsettled_agent_writes(self, device_id: str | None = None) -> list[AgentWriteRecord]:
        """Unsettled simulated-chamber writes: ``MAYBE_SENT`` or ``UNKNOWN`` without explicit
        settlement. Blocks subsequent AI writes until settled."""
        rows = self.db.query(
            "SELECT * FROM control_agent_writes"
            " WHERE (state = ? OR (state = ? AND settled_unknown_at IS NULL))"
            " AND (? IS NULL OR device_id = ?) ORDER BY rowid",
            (ActionState.MAYBE_SENT.value, ActionState.UNKNOWN.value, device_id, device_id),
        )
        return [_agent_write(row) for row in rows]

    def settle_unknown_agent_writes(self, device_id: str, at: float) -> list[AgentWriteRecord]:
        """Mark unsettled ``UNKNOWN`` simulated writes on ``device_id`` as operator-settled."""
        open_rows = [
            rec
            for rec in self.unsettled_agent_writes(device_id)
            if rec.state is ActionState.UNKNOWN
        ]
        for rec in open_rows:
            self.update_agent_write(
                rec.request_id, state=ActionState.UNKNOWN, settled_unknown_at=at
            )
        return [self.agent_write(rec.request_id) or rec for rec in open_rows]

    def confirmed_agent_writes_since(
        self, device_id: str, variable: str, since_wall: float
    ) -> list[AgentWriteRecord]:
        """Confirmed model-initiated setpoint writes for ``(device_id, variable)`` after
        ``since_wall`` (used to enforce persistent rolling 1-hour rate and count caps)."""
        rows = self.db.query(
            "SELECT * FROM control_agent_writes"
            " WHERE device_id = ? AND variable = ? AND state = ? AND actor_kind = 'model'"
            " AND settled_at IS NOT NULL AND settled_at > ? ORDER BY settled_at, rowid",
            (device_id, variable, ActionState.CONFIRMED.value, float(since_wall)),
        )
        return [_agent_write(row) for row in rows]

    def close_unfinished_agent_writes(self, at: float) -> list[AgentWriteRecord]:
        """Restart recovery inside caller's transaction: ``MAYBE_SENT`` -> ``UNKNOWN`` (never
        replayed) and ``PENDING`` -> ``VOID``."""
        changed: list[AgentWriteRecord] = []
        for rec in self.agent_writes_in(ActionState.MAYBE_SENT):
            self.update_agent_write(
                rec.request_id,
                state=ActionState.UNKNOWN,
                settled_at=at,
                error="process stopped before receipt was stored; not replayed",
                error_code="lost_receipt",
            )
            updated = self.agent_write(rec.request_id)
            if updated is not None:
                changed.append(updated)
        for rec in self.agent_writes_in(ActionState.PENDING):
            self.update_agent_write(
                rec.request_id,
                state=ActionState.VOID,
                settled_at=at,
                error="process stopped before action was sent",
                error_code="void_restart",
            )
            updated = self.agent_write(rec.request_id)
            if updated is not None:
                changed.append(updated)
        return changed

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


def _agent_right_meta(row: Any) -> dict[str, Any]:
    return {
        "right_number": int(row["right_number"] if "right_number" in row.keys() else row["number"]),
        "project_id": str(row["project_id"]),
        "device_id": str(row["device_id"]),
        "agent_role": str(row["agent_role"]),
        "run_id": str(row["run_id"]),
        "authority_level": str(row["authority_level"]),
        "variables": tuple(json.loads(row["variables"])),
        "soft_bounds": json.loads(row["soft_bounds"]),
        "expires_at": float(row["expires_at"]),
        "granted_at": float(row["granted_at"]),
        "revoked_at": row["revoked_at"],
        "revoke_reason": row["revoke_reason"],
        "revoked_by": row["revoked_by"],
    }


def _agent_write(row: Any) -> AgentWriteRecord:
    return AgentWriteRecord(
        request_id=str(row["request_id"]),
        model_action_id=str(row["model_action_id"]),
        right_number=int(row["right_number"]),
        device_id=str(row["device_id"]),
        project_id=str(row["project_id"]),
        variable=str(row["variable"]),
        previous_value=row["previous_value"],
        requested_value=float(row["requested_value"]),
        applied_value=row["applied_value"],
        state=ActionState(row["state"]),
        authority_level=str(row["authority_level"]),
        out_of_scope=bool(row["out_of_scope"]),
        actor_kind=str(row["actor_kind"]),
        actor_id=str(row["actor_id"]),
        reason=str(row["reason"]),
        created_at=float(row["created_at"]),
        sent_at=row["sent_at"],
        settled_at=row["settled_at"],
        settled_unknown_at=row["settled_unknown_at"],
        error=row["error"],
        error_code=row["error_code"],
    )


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
