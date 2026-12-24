"""The stored calibrations: runs, steps, pump amounts, results and marks (namespace
``calibration``).

Rows are only added. The one exception is a run's own row, where its end is filled in once. The
tables are made when a store is opened.

Steps, pump entries and results may be stored again after a lock: while the run is open, the same
content once more does nothing. ``start_run`` and ``add_mark`` add a row at every call, and
``end_run`` refuses a run that has ended.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import canonical_json, new_id
from growbridge.calibration.models import (
    CalibrationResult,
    CalibrationRun,
    Conditions,
    Constant,
    ExhaustData,
    LightData,
    Mark,
    NewRun,
    Part,
    PumpData,
    PumpEntry,
    RunStatus,
    Step,
    StepDone,
    StepPlan,
    StopReason,
    StoredMark,
)
from growbridge.calibration.settle import METHOD_VERSION

NAMESPACE = "calibration"
STEPS = (
    "CREATE TABLE calibration_runs(seq INTEGER PRIMARY KEY AUTOINCREMENT,"
    " run_id TEXT NOT NULL UNIQUE, device_id TEXT NOT NULL, body TEXT NOT NULL,"
    " status TEXT NOT NULL CHECK (status IN ('running', 'finished', 'stopped')),"
    " stop_reason TEXT, ended_at REAL)",
    "CREATE INDEX calibration_runs_by_device ON calibration_runs(device_id, seq)",
    "CREATE TABLE calibration_steps("
    "run_id TEXT NOT NULL REFERENCES calibration_runs(run_id), step INTEGER NOT NULL,"
    " event TEXT NOT NULL CHECK (event IN ('planned', 'done')), body TEXT NOT NULL,"
    " PRIMARY KEY (run_id, step, event))",
    "CREATE TABLE calibration_pump_entries(seq INTEGER PRIMARY KEY AUTOINCREMENT,"
    " entry_id TEXT NOT NULL UNIQUE,"
    " run_id TEXT NOT NULL REFERENCES calibration_runs(run_id), request_id TEXT NOT NULL,"
    " corrects TEXT UNIQUE REFERENCES calibration_pump_entries(entry_id), body TEXT NOT NULL)",
    # a pump run has one amount; another number for it is a correction
    "CREATE UNIQUE INDEX calibration_pump_run_once ON calibration_pump_entries(request_id)"
    " WHERE corrects IS NULL",
    "CREATE INDEX calibration_pump_entries_by_run ON calibration_pump_entries(run_id, seq)",
    "CREATE TABLE calibration_results(device_id TEXT NOT NULL, part TEXT NOT NULL,"
    " version INTEGER NOT NULL, run_id TEXT NOT NULL REFERENCES calibration_runs(run_id),"
    " body TEXT NOT NULL, PRIMARY KEY (device_id, part, version), UNIQUE (run_id, part))",
    "CREATE TABLE calibration_marks(seq INTEGER PRIMARY KEY AUTOINCREMENT,"
    " device_id TEXT NOT NULL, body TEXT NOT NULL)",
    "CREATE INDEX calibration_marks_by_device ON calibration_marks(device_id, seq)",
)
RUN_END = {"status", "stop_reason", "ended_at"}  # what a run's row keeps outside its body
GIVEN_BY_STORE = {"version", "supersedes", "recorded_at"}


def _body(model: BaseModel, exclude: set[str] | None = None) -> str:
    return canonical_json(model.model_dump(mode="json", exclude=exclude))


def _run(row: Any) -> CalibrationRun:
    fields = CalibrationRun.model_validate_json(row["body"])
    end = {"status": row["status"], "stop_reason": row["stop_reason"], "ended_at": row["ended_at"]}
    return fields.model_copy(update=end)


class CalibrationStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock
        db.migrate(NAMESPACE, STEPS)

    # --- runs ----------------------------------------------------------------------------------

    def start_run(self, new: NewRun) -> CalibrationRun:
        with self.db.transaction():
            newest = self.db.one("SELECT COALESCE(MAX(seq), 0) AS seq FROM calibration_marks")
            run = CalibrationRun(
                **new.model_dump(),
                run_id=new_id("calibration"),
                started_at=self.clock.now(),
                marks_before=newest["seq"] if newest else 0,
            )
            self.db.execute(
                "INSERT INTO calibration_runs(run_id, device_id, body, status) VALUES (?, ?, ?, ?)",
                (run.run_id, run.device_id, _body(run, RUN_END), run.status),
            )
        return run

    def end_run(
        self, run_id: str, status: RunStatus, reason: StopReason | None = None
    ) -> CalibrationRun:
        if status == "running" or (status == "stopped") != (reason is not None):
            raise ValueError("a run ends finished, or stopped with a reason")
        with self.db.transaction():
            self._running(run_id)
            self.db.execute(
                "UPDATE calibration_runs SET status = ?, stop_reason = ?, ended_at = ?"
                " WHERE run_id = ?",
                (status, reason, self.clock.now(), run_id),
            )
            return self.run(run_id)

    def run(self, run_id: str) -> CalibrationRun:
        row = self.db.one("SELECT * FROM calibration_runs WHERE run_id = ?", (run_id,))
        if row is None:
            raise KeyError(run_id)
        return _run(row)

    def runs(self, device_id: str) -> tuple[CalibrationRun, ...]:
        rows = self.db.query(
            "SELECT * FROM calibration_runs WHERE device_id = ? ORDER BY seq", (device_id,)
        )
        return tuple(_run(row) for row in rows)

    def _running(self, run_id: str) -> CalibrationRun:
        run = self.run(run_id)
        if run.status != "running":
            raise ValueError(f"calibration {run_id} has ended")
        return run

    # --- steps ---------------------------------------------------------------------------------

    def plan_step(self, plan: StepPlan) -> None:
        with self.db.transaction():
            if plan.part not in self._running(plan.run_id).parts:
                raise ValueError(f"{plan.part} is not a part of calibration {plan.run_id}")
            self._add_step(plan, "planned")

    def finish_step(self, done: StepDone) -> None:
        with self.db.transaction():
            self._running(done.run_id)
            if self._step_body(done.run_id, done.step, "planned") is None:
                raise ValueError(f"step {done.step} was not planned")
            self._add_step(done, "done")

    def _step_body(self, run_id: str, step: int, event: str) -> str | None:
        row = self.db.one(
            "SELECT body FROM calibration_steps WHERE run_id = ? AND step = ? AND event = ?",
            (run_id, step, event),
        )
        return None if row is None else row["body"]

    def _add_step(self, record: StepPlan | StepDone, event: str) -> None:
        body = _body(record)
        stored = self._step_body(record.run_id, record.step, event)
        if stored is None:
            self.db.execute(
                "INSERT INTO calibration_steps VALUES (?, ?, ?, ?)",
                (record.run_id, record.step, event, body),
            )
        elif stored != body:
            raise ValueError(f"step {record.step} is already stored with different content")

    def steps(self, run_id: str, part: Part | None = None) -> tuple[Step, ...]:
        rows = self.db.query(
            "SELECT p.body AS plan, d.body AS done FROM calibration_steps p"
            " LEFT JOIN calibration_steps d"
            " ON d.run_id = p.run_id AND d.step = p.step AND d.event = 'done'"
            " WHERE p.run_id = ? AND p.event = 'planned' ORDER BY p.step",
            (run_id,),
        )
        steps = tuple(
            Step(
                plan=StepPlan.model_validate_json(row["plan"]),
                done=StepDone.model_validate_json(row["done"]) if row["done"] else None,
            )
            for row in rows
        )
        return tuple(step for step in steps if part is None or step.plan.part == part)

    # --- pump amounts --------------------------------------------------------------------------

    def add_pump_entry(self, entry: PumpEntry) -> None:
        """An amount, or the correction of one, while the series is open and has no result yet: a
        result would go on showing the old amount."""
        with self.db.transaction():
            run = self._running(entry.run_id)
            stored = self.db.one(
                "SELECT body FROM calibration_pump_entries WHERE entry_id = ?", (entry.entry_id,)
            )
            if stored is not None:
                if stored["body"] != _body(entry):
                    raise ValueError(f"{entry.entry_id} is already stored with different content")
                return
            if self._result_of(entry.run_id, "pump") is not None:
                raise ValueError(f"calibration {entry.run_id} has a result: no more amounts")
            if entry.seconds not in (run.pump_seconds or ()):
                raise ValueError("not a duration of this series")
            if entry.corrects is None:
                self._check_first(entry)
            else:
                self._check_correction(entry)
            self.db.execute(
                "INSERT INTO calibration_pump_entries(entry_id, run_id, request_id, corrects,"
                " body) VALUES (?, ?, ?, ?, ?)",
                (entry.entry_id, entry.run_id, entry.request_id, entry.corrects, _body(entry)),
            )

    def _check_first(self, entry: PumpEntry) -> None:
        sql = "SELECT 1 FROM calibration_pump_entries WHERE request_id = ?"
        if self.db.one(sql, (entry.request_id,)) is not None:
            raise ValueError(f"pump run {entry.request_id} already has an amount")

    def _check_correction(self, entry: PumpEntry) -> None:
        entries = {known.entry_id: known for known in self.pump_entries(entry.run_id)}
        known = entries.get(entry.corrects or "")
        if known is None:
            raise ValueError(f"unknown entry {entry.corrects}")
        if any(other.corrects == entry.corrects for other in entries.values()):
            raise ValueError(f"{entry.corrects} is already corrected; correct the newer entry")
        if (entry.request_id, entry.seconds, entry.ran_seconds) != (
            known.request_id,
            known.seconds,
            known.ran_seconds,
        ):
            raise ValueError(f"{entry.corrects} is of another pump run")

    def pump_entries(self, run_id: str) -> tuple[PumpEntry, ...]:
        """Every entry in the order it was made, corrected ones included."""
        rows = self.db.query(
            "SELECT body FROM calibration_pump_entries WHERE run_id = ? ORDER BY seq", (run_id,)
        )
        return tuple(PumpEntry.model_validate_json(row["body"]) for row in rows)

    # --- results -------------------------------------------------------------------------------

    def add_result(
        self,
        run_id: str,
        *,
        data: LightData | ExhaustData | PumpData,
        measured_at: float,
        constants: Mapping[str, Constant],
        steps: Sequence[int],
        conditions: Conditions | None = None,
    ) -> CalibrationResult:
        """The next version for the run's device and the part; a run gives one for each part.
        Call it in the transaction that read the amounts."""
        with self.db.transaction():
            run = self.run(run_id)
            if data.part not in run.parts:
                raise ValueError(f"{data.part} is not a part of calibration {run_id}")
            last = self.latest(run.device_id, data.part)
            result = CalibrationResult(
                greenhouse_id=run.greenhouse_id,
                device_id=run.device_id,
                version=last.version + 1 if last else 1,
                supersedes=last.version if last else None,
                run_id=run_id,
                measured_at=measured_at,
                recorded_at=self.clock.now(),
                method_version=METHOD_VERSION,
                constants=dict(constants),
                capabilities_version=run.capabilities_version,
                sensor_position=run.sensor_position,
                marks_before=run.marks_before,
                conditions=conditions,
                steps=tuple(steps),
                data=data,
            )
            known = self._result_of(run_id, data.part)
            if known is not None:
                if _body(known, GIVEN_BY_STORE) != _body(result, GIVEN_BY_STORE):
                    raise ValueError(f"{run_id} already has a different {data.part} result")
                return known
            self.db.execute(
                "INSERT INTO calibration_results VALUES (?, ?, ?, ?, ?)",
                (run.device_id, data.part, result.version, run_id, _body(result)),
            )
        return result

    def _result_of(self, run_id: str, part: Part) -> CalibrationResult | None:
        row = self.db.one(
            "SELECT body FROM calibration_results WHERE run_id = ? AND part = ?", (run_id, part)
        )
        return None if row is None else CalibrationResult.model_validate_json(row["body"])

    def results(self, device_id: str, part: Part) -> tuple[CalibrationResult, ...]:
        """Every version, the first one first."""
        rows = self.db.query(
            "SELECT body FROM calibration_results WHERE device_id = ? AND part = ?"
            " ORDER BY version",
            (device_id, part),
        )
        return tuple(CalibrationResult.model_validate_json(row["body"]) for row in rows)

    def latest(self, device_id: str, part: Part) -> CalibrationResult | None:
        row = self.db.one(
            "SELECT body FROM calibration_results WHERE device_id = ? AND part = ?"
            " ORDER BY version DESC LIMIT 1",
            (device_id, part),
        )
        return None if row is None else CalibrationResult.model_validate_json(row["body"])

    # --- marks ---------------------------------------------------------------------------------

    def add_mark(self, mark: Mark) -> StoredMark:
        cursor = self.db.execute(
            "INSERT INTO calibration_marks(device_id, body) VALUES (?, ?)",
            (mark.device_id, _body(mark)),
        )
        return StoredMark(**mark.model_dump(), seq=cursor.lastrowid)

    def marks(self, device_id: str, after: int = 0) -> tuple[StoredMark, ...]:
        """The device's marks, or those made after the mark ``after``, in the order made."""
        rows = self.db.query(
            "SELECT seq, body FROM calibration_marks WHERE device_id = ? AND seq > ? ORDER BY seq",
            (device_id, after),
        )
        return tuple(
            StoredMark(**Mark.model_validate_json(row["body"]).model_dump(), seq=row["seq"])
            for row in rows
        )
