"""Persistence of the workflow service: projects, protocols, rounds, stages, approvals, history.

Stage rows carry a revision number. Every update states the revision it was computed from, so
a slow caller that awaited a control call cannot overwrite a newer state (compare-and-set).
Raw records only append: approvals are voided, never deleted; history and interventions grow.
Column names in dynamic SQL come from model field names, never from caller input.
"""

import json
import sqlite3
from collections.abc import Callable, Collection, Iterable
from enum import Enum
from typing import Any

from growbridge.archive.db import Database
from growbridge.archive.models import STORED, Approval, ResearchProtocol, RunSheet
from growbridge.ports import Denied
from growbridge.workflow import stage_places
from growbridge.workflow.states import ROUND_TERMINAL, STAGE_TERMINAL, RoundState, StageState
from growbridge.workflow.store_active import LAST_STARTED_FIRST, START_INDEX, UNDER_WAY
from growbridge.workflow.store_plans import (  # noqa: F401 (re-exported for callers)
    Grant,
    Hook,
    Plan,
    care_if_missing,
    describe,
    end_actions_plan,
    expiry_plan,
    held,
    pause_plan,
    recovery_plan,
    right_scope,
)
from growbridge.workflow.store_rows import DuplicateEvent, RoundRow, StageRow

S = StageState

NAMESPACE = "workflow"
LIVE_STATES = (
    StageState.RUNNING,
    StageState.PAUSED,
    StageState.MANUAL,
    StageState.RECOVERY_CHECK,
)

STEPS = (
    "CREATE TABLE wf_projects(id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL)",
    "CREATE TABLE wf_protocols(id TEXT NOT NULL, version INTEGER NOT NULL,"
    " project_id TEXT NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,"
    " created_at REAL NOT NULL, PRIMARY KEY(id, version))",
    "CREATE TABLE wf_rounds(id TEXT PRIMARY KEY, project_id TEXT NOT NULL,"
    " protocol_id TEXT NOT NULL, protocol_version INTEGER NOT NULL, state TEXT NOT NULL,"
    " stages_done INTEGER NOT NULL, awaiting_choice TEXT, snapshot_id TEXT,"
    " report_artifact_id TEXT, created_at REAL NOT NULL)",
    "CREATE TABLE wf_run_sheets(id TEXT NOT NULL, version INTEGER NOT NULL,"
    " round_id TEXT NOT NULL, stage_id TEXT NOT NULL, digest TEXT NOT NULL,"
    " body TEXT NOT NULL, submitted_at REAL NOT NULL, PRIMARY KEY(id, version))",
    "CREATE TABLE wf_stages(stage_id TEXT PRIMARY KEY, round_id TEXT NOT NULL,"
    " project_id TEXT NOT NULL, experiment_id TEXT NOT NULL, device_id TEXT NOT NULL,"
    " run_sheet_id TEXT NOT NULL, run_sheet_version INTEGER NOT NULL, state TEXT NOT NULL,"
    " prior_state TEXT, right_number INTEGER, care_right INTEGER, manual_right INTEGER,"
    " manual_operator TEXT, started_at REAL, paused_at REAL, state_at REAL NOT NULL,"
    " end_pending INTEGER NOT NULL DEFAULT 0, onsite_checked INTEGER NOT NULL DEFAULT 0,"
    " recovery_number INTEGER NOT NULL, rev INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE wf_approvals(id TEXT PRIMARY KEY, stage_id TEXT NOT NULL,"
    " approved_at REAL NOT NULL, voided_at REAL, body TEXT NOT NULL)",
    "CREATE TABLE wf_events(event_id TEXT PRIMARY KEY, stage_id TEXT, round_id TEXT,"
    " kind TEXT NOT NULL, at REAL NOT NULL, outcome TEXT NOT NULL)",
    "CREATE TABLE wf_history(id INTEGER PRIMARY KEY AUTOINCREMENT, stage_id TEXT NOT NULL,"
    " at REAL NOT NULL, from_state TEXT NOT NULL, to_state TEXT NOT NULL,"
    " event TEXT NOT NULL, detail TEXT NOT NULL)",
    "CREATE TABLE wf_interventions(id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " experiment_id TEXT NOT NULL, stage_id TEXT NOT NULL, at REAL NOT NULL,"
    " kind TEXT NOT NULL, operator TEXT, detail TEXT NOT NULL)",
    "CREATE INDEX wf_stages_round ON wf_stages(round_id)",
    "CREATE INDEX wf_approvals_stage ON wf_approvals(stage_id)",
    # multi-user: who owns a project; whether a released greenhouse took a stage's care away
    "ALTER TABLE wf_projects ADD COLUMN owner TEXT",
    "ALTER TABLE wf_stages ADD COLUMN care_released INTEGER NOT NULL DEFAULT 0",
    "CREATE TABLE wf_project_owner_events(id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " project_id TEXT NOT NULL, from_owner TEXT, to_owner TEXT NOT NULL, actor TEXT NOT NULL,"
    " at REAL NOT NULL, note TEXT NOT NULL)",
    # memory: the choice made after a stage stopped, and who aborted a round
    "CREATE TABLE wf_round_choices(id INTEGER PRIMARY KEY AUTOINCREMENT, round_id TEXT NOT NULL,"
    " stage_id TEXT, choice TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL)",
    "CREATE INDEX wf_round_choices_round ON wf_round_choices(round_id)",
    # when the service recorded an event; ``wf_events.at`` is when the reporter saw it. A side
    # table, so wf_events keeps the shape older code inserts into by position.
    "CREATE TABLE wf_event_arrivals(event_id TEXT PRIMARY KEY, recorded_at REAL NOT NULL)",
    # which stage of the protocol each stage stands for; older ones only where it is provable
    stage_places.ADD_COLUMN,
    stage_places.FILL_PROVEN,
    START_INDEX,
)
FINISHED_STATES = (StageState.ENDED, StageState.STOPPED)


def _db_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bool):
        return int(value)
    return value


def _marks(count: int) -> str:
    return ", ".join("?" * count)


def _assignments(changes: dict[str, Any], allowed: Iterable[str]) -> tuple[str, list[Any]]:
    unknown = set(changes) - set(allowed)
    if unknown:
        raise ValueError(f"unknown columns {sorted(unknown)}")
    sets = ", ".join(f"{column} = ?" for column in changes)
    return sets, [_db_value(value) for value in changes.values()]


class WorkflowStore:
    def __init__(self, db: Database):
        self.db = db
        db.migrate(NAMESPACE, STEPS)

    # --- projects and protocols ----------------------------------------------------------------

    def add_project(self, project_id: str, name: str, now: float, owner: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO wf_projects(id, name, created_at, owner) VALUES (?, ?, ?, ?)",
            (project_id, name, now, owner),
        )

    def project_owner(self, project_id: str) -> str | None:
        row = self.db.one("SELECT owner FROM wf_projects WHERE id = ?", (project_id,))
        return None if row is None else row["owner"]

    def set_project_owner(
        self,
        project_id: str,
        owner: str,
        actor: str,
        note: str,
        now: float,
        eligible: Callable[[], None],
    ) -> None:
        """Give the project to ``owner``; ``eligible`` re-checks the transfer in the same step."""
        with self.db.transaction():
            eligible()
            previous = self.project_owner(project_id)
            self.db.execute("UPDATE wf_projects SET owner = ? WHERE id = ?", (owner, project_id))
            self.db.execute(
                "INSERT INTO wf_project_owner_events(project_id, from_owner, to_owner, actor, at,"
                " note) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, previous, owner, actor, now, note),
            )

    def owner_events(self, project_id: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM wf_project_owner_events WHERE project_id = ? ORDER BY id DESC",
            (project_id,),
        )
        return [dict(row) for row in rows]

    def has_project(self, project_id: str) -> bool:
        return self.db.one("SELECT 1 FROM wf_projects WHERE id = ?", (project_id,)) is not None

    def protocol(self, protocol_id: str, version: int) -> ResearchProtocol | None:
        row = self.db.one(
            "SELECT body FROM wf_protocols WHERE id = ? AND version = ?", (protocol_id, version)
        )
        return None if row is None else ResearchProtocol.model_validate_json(row["body"])

    def protocol_saved_at(self, protocol_id: str, version: int) -> float | None:
        """When a protocol version was saved; ``None`` for one that was not."""
        row = self.db.one(
            "SELECT created_at FROM wf_protocols WHERE id = ? AND version = ?",
            (protocol_id, version),
        )
        return None if row is None else row["created_at"]

    def protocol_variables_before(self, protocol_id: str, version: int) -> frozenset[str]:
        rows = self.db.query(
            "SELECT body FROM wf_protocols WHERE id = ? AND version < ?", (protocol_id, version)
        )
        declared: set[str] = set()
        for row in rows:
            declared.update(ResearchProtocol.model_validate_json(row["body"]).variables)
        return frozenset(declared)

    def project_protocols(self, project_id: str) -> tuple[tuple[str, int], ...]:
        """(id, version) of every protocol version of the project, in the order they were saved."""
        rows = self.db.query(
            "SELECT id, version FROM wf_protocols WHERE project_id = ? ORDER BY created_at, rowid",
            (project_id,),
        )
        return tuple((row["id"], row["version"]) for row in rows)

    def latest_protocol(self, protocol_id: str, project_id: str) -> ResearchProtocol | None:
        row = self.db.one(
            "SELECT body FROM wf_protocols WHERE id = ? AND project_id = ?"
            " ORDER BY version DESC LIMIT 1",
            (protocol_id, project_id),
        )
        return None if row is None else ResearchProtocol.model_validate_json(row["body"])

    def put_protocol(self, protocol: ResearchProtocol, now: float) -> None:
        self.db.execute(
            "INSERT INTO wf_protocols VALUES (?, ?, ?, ?, ?, ?)",
            (
                protocol.id,
                protocol.version,
                protocol.project_id,
                protocol.digest(),
                protocol.model_dump_json(),
                now,
            ),
        )

    # --- rounds --------------------------------------------------------------------------------

    def add_round(self, row: RoundRow, now: float) -> None:
        self.db.execute(
            "INSERT INTO wf_rounds VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.id,
                row.project_id,
                row.protocol_id,
                row.protocol_version,
                row.state.value,
                row.stages_done,
                row.awaiting_choice,
                row.snapshot_id,
                row.report_artifact_id,
                now,
            ),
        )

    def round(self, round_id: str) -> RoundRow:
        row = self.db.one("SELECT * FROM wf_rounds WHERE id = ?", (round_id,))
        if row is None:
            raise Denied(
                "state",
                f"unknown round {round_id}",
                reason="record_not_found",
                params={"record_kind": "round", "record_id": round_id},
            )
        return RoundRow(**{key: row[key] for key in RoundRow.model_fields})

    def round_number(self, round_id: str) -> int:
        """The round's place among its project's rounds of the same protocol, from 1, in the
        order they were created: the protocol's allocation round it runs. Aborted rounds keep
        their number (a make-up round gets a new one)."""
        row = self.round(round_id)
        found = self.db.one(
            "SELECT COUNT(*) AS n FROM wf_rounds WHERE project_id = ? AND protocol_id = ?"
            " AND rowid <= (SELECT rowid FROM wf_rounds WHERE id = ?)",
            (row.project_id, row.protocol_id, round_id),
        )
        return int(found["n"])

    def started_round_numbers(self, project_id: str, protocol_id: str) -> frozenset[int]:
        """The ``round_number`` of each of the project's rounds of this protocol that has a stage
        that has started: the rounds whose data should exist, whether or not a report cites it."""
        rows = self.db.query(
            "SELECT EXISTS(SELECT 1 FROM wf_stages s WHERE s.round_id = r.id"
            " AND s.started_at IS NOT NULL) AS started FROM wf_rounds r"
            " WHERE r.project_id = ? AND r.protocol_id = ? ORDER BY r.rowid",
            (project_id, protocol_id),
        )
        return frozenset(number for number, row in enumerate(rows, 1) if row["started"])

    def update_round(self, round_id: str, **changes: Any) -> RoundRow:
        sets, values = _assignments(changes, set(RoundRow.model_fields) - {"id"})
        self.db.execute(f"UPDATE wf_rounds SET {sets} WHERE id = ?", (*values, round_id))
        return self.round(round_id)

    def add_choice(
        self, round_id: str, stage_id: str | None, choice: str, actor: str, at: float
    ) -> None:
        self.db.execute(
            "INSERT INTO wf_round_choices(round_id, stage_id, choice, actor, at)"
            " VALUES (?, ?, ?, ?, ?)",
            (round_id, stage_id, choice, actor, at),
        )

    def choices(self, round_id: str) -> tuple[dict, ...]:
        rows = self.db.query(
            "SELECT * FROM wf_round_choices WHERE round_id = ? ORDER BY id", (round_id,)
        )
        return tuple(
            {"at": r["at"], "stage_id": r["stage_id"], "choice": r["choice"], "by": r["actor"]}
            for r in rows
        )

    # --- run sheets ----------------------------------------------------------------------------

    def run_sheet(self, sheet_id: str, version: int) -> RunSheet:
        row = self.db.one(
            "SELECT body FROM wf_run_sheets WHERE id = ? AND version = ?", (sheet_id, version)
        )
        if row is None:
            raise Denied(
                "state",
                f"unknown run sheet {sheet_id} v{version}",
                reason="record_not_found",
                params={"record_kind": "run_sheet", "record_id": sheet_id},
            )
        return RunSheet.model_validate_json(row["body"], context=STORED)

    def experiment_timezone(self, experiment_id: str) -> str | None:
        """The timezone of the run sheet of the experiment's first stage (None: no stage)."""
        row = self.db.one(
            "SELECT run_sheet_id, run_sheet_version FROM wf_stages WHERE experiment_id = ?"
            " ORDER BY rowid LIMIT 1",
            (experiment_id,),
        )
        if row is None:
            return None
        return self.run_sheet(row["run_sheet_id"], row["run_sheet_version"]).timezone

    def run_sheet_digest(self, sheet_id: str, version: int) -> str | None:
        row = self.db.one(
            "SELECT digest FROM wf_run_sheets WHERE id = ? AND version = ?", (sheet_id, version)
        )
        return None if row is None else row["digest"]

    def put_run_sheet(self, sheet: RunSheet, round_id: str, now: float) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO wf_run_sheets VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                sheet.id,
                sheet.version,
                round_id,
                sheet.stage_id,
                sheet.digest(),
                sheet.model_dump_json(),
                now,
            ),
        )

    # --- stages --------------------------------------------------------------------------------

    @staticmethod
    def _stage_row(row: sqlite3.Row) -> StageRow:
        data = {key: row[key] for key in StageRow.model_fields}
        data["end_pending"] = bool(data["end_pending"])
        data["onsite_checked"] = bool(data["onsite_checked"])
        data["care_released"] = bool(data["care_released"])
        return StageRow(**data)

    def add_stage(self, row: StageRow) -> None:
        columns = list(StageRow.model_fields)
        values = [_db_value(getattr(row, column)) for column in columns]
        self.db.execute(
            f"INSERT INTO wf_stages({', '.join(columns)}) VALUES ({_marks(len(columns))})",
            values,
        )

    def find_stage(self, stage_id: str) -> StageRow | None:
        row = self.db.one("SELECT * FROM wf_stages WHERE stage_id = ?", (stage_id,))
        return None if row is None else self._stage_row(row)

    def stage(self, stage_id: str) -> StageRow:
        row = self.find_stage(stage_id)
        if row is None:
            raise Denied(
                "state",
                f"unknown stage {stage_id}",
                reason="record_not_found",
                params={"record_kind": "stage", "record_id": stage_id},
            )
        return row

    def update_stage(self, row: StageRow, **changes: Any) -> StageRow:
        """Compare-and-set on ``row.rev``: a stale caller gets ``Denied("state")``."""
        fixed = {"stage_id", "rev", "protocol_stage"}  # the place is written once, at filing
        sets, values = _assignments(changes, set(StageRow.model_fields) - fixed)
        cursor = self.db.execute(
            f"UPDATE wf_stages SET {sets}, rev = rev + 1 WHERE stage_id = ? AND rev = ?",
            (*values, row.stage_id, row.rev),
        )
        if cursor.rowcount != 1:
            raise Denied(
                "state",
                f"stage {row.stage_id} changed while the request was running",
                reason="stage_changed_concurrently",
                params={"stage_id": row.stage_id},
            )
        return self.stage(row.stage_id)

    def stages_of_round(self, round_id: str) -> tuple[StageRow, ...]:
        rows = self.db.query(
            "SELECT * FROM wf_stages WHERE round_id = ? ORDER BY rowid", (round_id,)
        )
        return tuple(self._stage_row(row) for row in rows)

    def stages_in(
        self, states: Iterable[StageState], device_id: str | None = None
    ) -> tuple[StageRow, ...]:
        wanted = [state.value for state in states]
        if device_id is None:
            rows = self.db.query(
                f"SELECT * FROM wf_stages WHERE state IN ({_marks(len(wanted))}) ORDER BY rowid",
                wanted,
            )
        else:
            rows = self.db.query(
                f"SELECT * FROM wf_stages WHERE device_id = ? AND state IN ({_marks(len(wanted))})"
                " ORDER BY rowid",
                (device_id, *wanted),
            )
        return tuple(self._stage_row(row) for row in rows)

    def stages_naming_rights(self, device_id: str | None = None) -> tuple[StageRow, ...]:
        if device_id is None:
            rows = self.db.query(
                "SELECT * FROM wf_stages WHERE COALESCE(right_number, care_right, manual_right)"
                " IS NOT NULL ORDER BY rowid"
            )
        else:
            rows = self.db.query(
                "SELECT * FROM wf_stages WHERE device_id = ?"
                " AND COALESCE(right_number, care_right, manual_right) IS NOT NULL ORDER BY rowid",
                (device_id,),
            )
        return tuple(self._stage_row(row) for row in rows)

    def other_care_holders(self, device_id: str, stage_id: str) -> tuple[StageRow, ...]:
        rows = self.db.query(
            "SELECT * FROM wf_stages WHERE device_id = ? AND stage_id != ?"
            " AND care_right IS NOT NULL",
            (device_id, stage_id),
        )
        return tuple(self._stage_row(row) for row in rows)

    def _unfinished(self, column: str, value: str) -> bool:
        done = [state.value for state in FINISHED_STATES]
        row = self.db.one(
            f"SELECT 1 FROM wf_stages WHERE {column} = ? AND state NOT IN ({_marks(len(done))})",
            (value, *done),
        )
        return row is not None

    def device_unfinished(self, device_id: str) -> bool:
        """Whether any stage on the device has not ended or stopped (pending ones included)."""
        return self._unfinished("device_id", device_id)

    def project_unfinished(self, project_id: str) -> bool:
        return self._unfinished("project_id", project_id)

    def unfinished_stages_of_owner(self, owner: str) -> int:
        done = [state.value for state in FINISHED_STATES]
        row = self.db.one(
            "SELECT COUNT(*) AS n FROM wf_stages s JOIN wf_projects p ON p.id = s.project_id"
            f" WHERE p.owner = ? AND s.state NOT IN ({_marks(len(done))})",
            (owner, *done),
        )
        return row["n"] if row else 0

    def release_care_of_device(self, device_id: str) -> None:
        """No finished stage of the device holds or gets care again (a greenhouse release)."""
        done = [state.value for state in FINISHED_STATES]
        self.db.execute(
            "UPDATE wf_stages SET care_right = NULL, care_released = 1, rev = rev + 1"
            f" WHERE device_id = ? AND state IN ({_marks(len(done))})",
            (device_id, *done),
        )

    def drop_care(self, stage_id: str, care_right: int) -> None:
        """Forget a care right a command handed back and was then refused for, so the next
        ``restore_care`` issues care again; a stage whose care changed meanwhile keeps it."""
        self.db.execute(
            "UPDATE wf_stages SET care_right = NULL, rev = rev + 1"
            " WHERE stage_id = ? AND care_right = ?",
            (stage_id, care_right),
        )

    def care_holder(self, device_id: str) -> StageRow | None:
        row = self.db.one(
            "SELECT * FROM wf_stages WHERE device_id = ? AND care_right IS NOT NULL"
            " ORDER BY rowid DESC LIMIT 1",
            (device_id,),
        )
        return None if row is None else self._stage_row(row)

    def last_started_on(self, device_id: str) -> StageRow | None:
        """The device's stage under way, else the one started last, whatever its round's state."""
        row = self.db.one(
            "SELECT s.* FROM wf_stages s WHERE s.device_id = ? AND s.started_at IS NOT NULL"
            f" ORDER BY {LAST_STARTED_FIRST} LIMIT 1",
            (device_id,),
        )
        return None if row is None else self._stage_row(row)

    def live_stage_on(self, device_id: str, stage_id: str) -> str | None:
        """The id of another stage still live or being checked on this device, if any."""
        states = [state.value for state in LIVE_STATES]
        row = self.db.one(
            "SELECT stage_id FROM wf_stages WHERE device_id = ? AND stage_id != ?"
            f" AND state IN ({_marks(len(states))})",
            (device_id, stage_id, *states),
        )
        return None if row is None else str(row["stage_id"])

    def live_in_round(self, round_id: str) -> StageRow | None:
        """A stage of the round that is under way (``UNDER_WAY``), if any."""
        row = self.db.one(
            f"SELECT s.* FROM wf_stages s WHERE s.round_id = ? AND {UNDER_WAY}"
            " ORDER BY s.rowid LIMIT 1",
            (round_id,),
        )
        return None if row is None else self._stage_row(row)

    def active(
        self, include_released: bool = False, *, device_id: str | None = None
    ) -> StageRow | None:
        """The stage under way, whatever became of its round: one that may still write is always
        governed. Without one, the stage started last (``LAST_STARTED_FIRST``: by the history, not
        a clock) of the rounds not yet delivered or aborted; ``None`` when a greenhouse release
        ended it, unless ``include_released`` (design 2026-11-24, 5.2)."""
        if device_id is None:
            row = self.db.one(
                "SELECT s.* FROM wf_stages s JOIN wf_rounds r ON r.id = s.round_id"
                f" WHERE s.started_at IS NOT NULL AND ({UNDER_WAY} OR r.state NOT IN (?, ?))"
                f" ORDER BY {LAST_STARTED_FIRST} LIMIT 1",
                (RoundState.DELIVERED.value, RoundState.ABORTED.value),
            )
        else:
            row = self.db.one(
                "SELECT s.* FROM wf_stages s JOIN wf_rounds r ON r.id = s.round_id"
                " WHERE s.device_id = ? AND s.started_at IS NOT NULL"
                f" AND ({UNDER_WAY} OR r.state NOT IN (?, ?))"
                f" ORDER BY {LAST_STARTED_FIRST} LIMIT 1",
                (device_id, RoundState.DELIVERED.value, RoundState.ABORTED.value),
            )
        stage = None if row is None else self._stage_row(row)
        return None if stage and stage.care_released and not include_released else stage

    def active_all(self, include_released: bool = False) -> tuple[StageRow, ...]:
        """The active stage of each device that currently has one, ordered by ``device_id``."""
        rows = self.db.query(
            "SELECT DISTINCT device_id FROM wf_stages WHERE started_at IS NOT NULL"
            " ORDER BY device_id"
        )
        found: list[StageRow] = []
        for row in rows:
            stage = self.active(include_released, device_id=str(row["device_id"]))
            if stage is not None:
                found.append(stage)
        return tuple(found)

    def receiving_stage(self, device_id: str) -> tuple[str, str] | None:
        """(experiment, stage) a reading of the device received now belongs to: the stage under
        way, else the one started last by the order of the history, never by a clock, until its
        round is delivered or aborted or a release ended it. Never an earlier stage."""
        live = self.db.query(
            "SELECT s.experiment_id, s.stage_id FROM wf_stages s"
            f" WHERE s.device_id = ? AND s.started_at IS NOT NULL AND {UNDER_WAY}",
            (device_id,),
        )
        if len(live) == 1:
            return live[0]["experiment_id"], live[0]["stage_id"]
        last = self.db.one(  # CROSS JOIN: the history first, newest entry first
            "SELECT s.experiment_id, s.stage_id, s.care_released, r.state AS round_state"
            " FROM wf_history h CROSS JOIN wf_stages s ON s.stage_id = h.stage_id"
            " JOIN wf_rounds r ON r.id = s.round_id"
            " WHERE h.event = 'start' AND s.device_id = ? ORDER BY h.id DESC LIMIT 1",
            (device_id,),
        )
        if last is None or last["care_released"] or last["round_state"] in ROUND_TERMINAL:
            return None
        return last["experiment_id"], last["stage_id"]

    def protocol_started(self, protocol_id: str, version: int) -> bool:
        """Whether any stage of any round that runs this protocol version has ever started."""
        row = self.db.one(
            "SELECT 1 FROM wf_stages s JOIN wf_rounds r ON r.id = s.round_id"
            " WHERE r.protocol_id = ? AND r.protocol_version = ? AND s.started_at IS NOT NULL"
            " LIMIT 1",
            (protocol_id, version),
        )
        return row is not None

    def experiments_under(self, protocol_id: str, version: int) -> tuple[str, ...]:
        """The experiments of the stages of the rounds that run this protocol version."""
        rows = self.db.query(
            "SELECT DISTINCT s.experiment_id FROM wf_stages s JOIN wf_rounds r ON r.id = s.round_id"
            " WHERE r.protocol_id = ? AND r.protocol_version = ? ORDER BY s.experiment_id",
            (protocol_id, version),
        )
        return tuple(row["experiment_id"] for row in rows)

    def stage_starts(self, experiment_id: str) -> tuple[float | None, ...]:
        """The start time of every stage that runs this experiment (None: not started yet)."""
        rows = self.db.query(
            "SELECT started_at FROM wf_stages WHERE experiment_id = ? ORDER BY rowid",
            (experiment_id,),
        )
        return tuple(row["started_at"] for row in rows)

    def projects_of_experiment(self, experiment_id: str) -> tuple[str, ...]:
        """The projects whose stages run this experiment (none: no stage owns it)."""
        rows = self.db.query(
            "SELECT DISTINCT project_id FROM wf_stages WHERE experiment_id = ? ORDER BY project_id",
            (experiment_id,),
        )
        return tuple(row["project_id"] for row in rows)

    def round_ids_of_experiment(self, experiment_id: str) -> tuple[str, ...]:
        """The distinct rounds that have a stage for this experiment, in stage creation order."""
        rows = self.db.query(
            "SELECT round_id FROM wf_stages WHERE experiment_id = ? GROUP BY round_id"
            " ORDER BY MIN(rowid)",
            (experiment_id,),
        )
        return tuple(row["round_id"] for row in rows)

    def protocol_versions_of(self, experiment_id: str) -> tuple[tuple[str, int], ...]:
        """The (protocol id, version) of every round that has a stage for this experiment."""
        rows = self.db.query(
            "SELECT DISTINCT r.protocol_id, r.protocol_version FROM wf_stages s"
            " JOIN wf_rounds r ON r.id = s.round_id WHERE s.experiment_id = ?"
            " ORDER BY r.protocol_id, r.protocol_version",
            (experiment_id,),
        )
        return tuple((row["protocol_id"], row["protocol_version"]) for row in rows)

    def declared_variables(self, experiment_id: str) -> frozenset[str]:
        """The union of the variables of every protocol version a stage of this experiment runs
        under (none: no stage runs it). A round's protocol version is always saved before the
        round; were one missing, its variables would simply not count, which refuses more."""
        declared: set[str] = set()
        for protocol_id, version in self.protocol_versions_of(experiment_id):
            protocol = self.protocol(protocol_id, version)
            if protocol is not None:
                declared.update(protocol.variables)
        return frozenset(declared)

    # --- approvals -----------------------------------------------------------------------------

    def add_approval(self, approval: Approval) -> None:
        self.db.execute(
            "INSERT INTO wf_approvals VALUES (?, ?, ?, NULL, ?)",
            (approval.id, approval.stage_id, approval.approved_at, approval.model_dump_json()),
        )

    def approvals(self, stage_id: str) -> tuple[Approval, ...]:
        rows = self.db.query(
            "SELECT body, voided_at FROM wf_approvals WHERE stage_id = ? ORDER BY rowid",
            (stage_id,),
        )
        return tuple(
            Approval.model_validate_json(row["body"]).model_copy(
                update={"voided_at": row["voided_at"]}
            )
            for row in rows
        )

    def valid_approval(self, stage_id: str) -> Approval | None:
        live = [approval for approval in self.approvals(stage_id) if approval.voided_at is None]
        return live[-1] if live else None

    def void_approvals(self, stage_id: str, now: float) -> None:
        self.db.execute(
            "UPDATE wf_approvals SET voided_at = ? WHERE stage_id = ? AND voided_at IS NULL",
            (now, stage_id),
        )

    # --- events, history, interventions --------------------------------------------------------

    def event_seen(self, event_id: str) -> bool:
        return self.db.one("SELECT 1 FROM wf_events WHERE event_id = ?", (event_id,)) is not None

    def dropped_events_since(
        self, stage_id: str, kinds: Collection[str], since: float
    ) -> tuple[str, ...]:
        """Kinds of this stage's dropped events in `kinds` that reached the service at or after
        `since`, oldest first. Rows from before arrival was dated count by the reporter's time."""
        wanted = tuple(kinds)
        rows = self.db.query(
            "SELECT e.kind FROM wf_events e"
            " LEFT JOIN wf_event_arrivals a ON a.event_id = e.event_id"
            " WHERE e.stage_id = ? AND e.outcome = 'dropped'"
            f" AND e.kind IN ({_marks(len(wanted))}) AND COALESCE(a.recorded_at, e.at) >= ?"
            " ORDER BY COALESCE(a.recorded_at, e.at), e.rowid",
            (stage_id, *wanted, since),
        )
        return tuple(row["kind"] for row in rows)

    def record_event(
        self,
        event_id: str,
        stage_id: str | None,
        round_id: str | None,
        kind: str,
        at: float,
        outcome: str,
        recorded_at: float | None = None,
    ) -> None:
        try:
            with self.db.transaction():
                self.db.execute(
                    "INSERT INTO wf_events(event_id, stage_id, round_id, kind, at, outcome)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (event_id, stage_id, round_id, kind, at, outcome),
                )
                if recorded_at is not None:
                    self.db.execute(
                        "INSERT INTO wf_event_arrivals(event_id, recorded_at) VALUES (?, ?)",
                        (event_id, recorded_at),
                    )
        except sqlite3.IntegrityError as error:
            raise DuplicateEvent(event_id) from error

    def add_history(
        self, stage_id: str, at: float, before: str, after: str, event: str, detail: dict
    ) -> None:
        self.db.execute(
            "INSERT INTO wf_history(stage_id, at, from_state, to_state, event, detail)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (stage_id, at, before, after, event, json.dumps(detail, sort_keys=True)),
        )

    def history(self, stage_id: str) -> tuple[dict, ...]:
        rows = self.db.query("SELECT * FROM wf_history WHERE stage_id = ? ORDER BY id", (stage_id,))
        return tuple(
            {
                "at": row["at"],
                "from": row["from_state"],
                "to": row["to_state"],
                "event": row["event"],
                "detail": json.loads(row["detail"]),
            }
            for row in rows
        )

    def entered(self, stage_id: str, state: StageState) -> dict | None:
        """The latest history entry that moved the stage into ``state`` from another state."""
        row = self.db.one(
            "SELECT * FROM wf_history WHERE stage_id = ? AND to_state = ?"
            " AND from_state != to_state ORDER BY id DESC LIMIT 1",
            (stage_id, state.value),
        )
        if row is None:
            return None
        detail = json.loads(row["detail"])
        return {"entry": row["id"], "at": row["at"], "event": row["event"], "detail": detail}

    def add_intervention(
        self,
        experiment_id: str,
        stage_id: str,
        at: float,
        kind: str,
        operator: str | None,
        detail: dict,
    ) -> None:
        self.db.execute(
            "INSERT INTO wf_interventions(experiment_id, stage_id, at, kind, operator, detail)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (experiment_id, stage_id, at, kind, operator, json.dumps(detail, sort_keys=True)),
        )

    def interventions(self, experiment_id: str) -> tuple[dict, ...]:
        rows = self.db.query(
            "SELECT * FROM wf_interventions WHERE experiment_id = ? ORDER BY id", (experiment_id,)
        )
        return tuple(
            {
                "stage_id": row["stage_id"],
                "at": row["at"],
                "kind": row["kind"],
                "operator": row["operator"],
                **json.loads(row["detail"]),
            }
            for row in rows
        )

    # --- round state ---------------------------------------------------------------------------

    def stage_total(self, rnd: RoundRow) -> int:
        protocol = self.protocol(rnd.protocol_id, rnd.protocol_version)
        return len(protocol.stages) if protocol is not None else 0

    def round_effect(self, stage: StageRow, effect: str) -> None:
        """What a stage change does to its round (App. B, round table)."""
        rnd = self.round(stage.round_id)
        if rnd.state in ROUND_TERMINAL:
            return
        if effect == "started" and rnd.state is RoundState.STAGE_REVIEW:
            self.update_round(rnd.id, state=RoundState.STAGE_RUNNING)
        elif effect == "to_review" and rnd.state is RoundState.STAGE_RUNNING:
            if self.live_in_round(rnd.id) is None:  # another stage may still be under way
                self.update_round(rnd.id, state=RoundState.STAGE_REVIEW)
        elif effect == "stopped":
            self.update_round(rnd.id, awaiting_choice=stage.stage_id)
        elif effect == "ended" and rnd.state is RoundState.STAGE_RUNNING:
            done = rnd.stages_done + 1
            more = done < self.stage_total(rnd)
            target = RoundState.STAGE_REVIEW if more else RoundState.DATA_VERIFICATION
            self.update_round(rnd.id, state=target, stages_done=done)

    def abort_stage(self, stage: StageRow, now: float) -> None:
        cleared = {"right_number": None, "manual_right": None, "care_right": None}
        if stage.state in STAGE_TERMINAL:
            self.update_stage(stage, **cleared)
            return
        self.void_approvals(stage.stage_id, now)
        self.update_stage(stage, state=S.STOPPED, prior_state=None, state_at=now, **cleared)
        args = (stage.stage_id, now, stage.state.value, S.STOPPED.value)
        self.add_history(*args, "round_aborted", {})

    def mark_round(
        self,
        round_id: str,
        event_id: str,
        kind: str,
        move: tuple[RoundState, RoundState],
        changes: dict[str, Any],
        now: float,
    ) -> RoundState:
        """Advance once per event id; an event that arrives in the wrong state, or while a stage
        of the round is under way, is dropped. It never stops a stage."""
        expected, target = move
        if self.event_seen(event_id):
            return self.round(round_id).state
        try:
            with self.db.transaction():
                in_state = self.round(round_id).state is expected
                applies = in_state and self.live_in_round(round_id) is None
                outcome = "applied" if applies else "dropped"
                self.record_event(event_id, None, round_id, kind, now, outcome, now)
                if applies:
                    return self.update_round(round_id, state=target, **changes).state
        except DuplicateEvent:
            pass
        return self.round(round_id).state
