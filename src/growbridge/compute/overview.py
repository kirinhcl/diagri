"""What the workbench shows of the compute service: balance, budgets, usage, open and stuck jobs."""

import json
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.compute.errors import MISSING_SINCE
from growbridge.compute.phases import (
    LIVE,
    PHASE_STATE,
    POLLED,
    RECONCILE_AFTER_SECONDS,
    STUCK_AFTER_SECONDS,
)

UNCONFIRMED = ("prepared", "reconcile")  # nobody has confirmed the submit yet
# A finished attempt left something on the cluster: a job that may still run (its directory too),
# or only the directory.
JOB_LEFT_CODES = ("cancel_failed", "cancel_unknown", "orphan_not_cancelled")
LEFTOVER_CODES = ("cleanup_failed", *JOB_LEFT_CODES)
# A failed job whose files were never fetched: nothing but an operator deletes its directory.
UNFETCHED_FAILURE = (
    "phase = 'failed' AND settled_by IS NULL AND remote_job_id IS NOT NULL AND checksums = '{}'"
)


def build_overview(
    db: Database, clock: Clock, cpu_cap: float, storage_cap: float
) -> dict[str, Any]:
    return {
        "balance": _balance(db),
        "tasks": _task_usage(db),
        "service": _service_usage(db, cpu_cap, storage_cap),
        "jobs": _open_jobs(db),
        "stuck": _stuck(db, clock.now()),
    }


def _balance(db: Database) -> dict[str, Any] | None:
    record = db.one("SELECT * FROM compute_balances ORDER BY id DESC LIMIT 1")
    if record is None:
        return None
    return {
        "cpu_hours": record["balance"],
        "entered_by": record["entered_by"],
        "note": record["note"],
        "recorded_at": record["recorded_at"],
    }


def _task_usage(db: Database) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT b.task_id, b.cpu_hours, b.storage_gb, COALESCE(SUM(a.used_cpu), 0) AS uc,"
        " COALESCE(SUM(a.used_storage), 0) AS us, COALESCE(SUM(a.reserved_cpu), 0) AS rc,"
        " COALESCE(SUM(a.reserved_storage), 0) AS rs FROM compute_task_budgets b"
        " LEFT JOIN compute_attempts a ON a.task_id = b.task_id"
        " GROUP BY b.task_id ORDER BY b.task_id"
    )
    return [
        {
            "task_id": row["task_id"],
            "cpu_hours_budget": row["cpu_hours"],
            "storage_gb_budget": row["storage_gb"],
            "cpu_hours_used": row["uc"],
            "storage_gb_used": row["us"],
            "cpu_hours_reserved": row["rc"],
            "storage_gb_reserved": row["rs"],
        }
        for row in rows
    ]


def _service_usage(db: Database, cpu_cap: float, storage_cap: float) -> dict[str, float]:
    row = db.one(
        "SELECT COALESCE(SUM(reserved_cpu + used_cpu), 0) AS c,"
        " COALESCE(SUM(reserved_storage + used_storage), 0) AS s FROM compute_attempts"
    )
    return {
        "cpu_hours_cap": cpu_cap,
        "storage_gb_cap": storage_cap,
        "cpu_hours_committed": row["c"],
        "storage_gb_committed": row["s"],
    }


def _open_jobs(db: Database) -> list[dict[str, Any]]:
    phases = (*LIVE, "fetching")
    rows = db.query(
        "SELECT id, task_id, template_id, phase, remote_job_id, created_at FROM"
        f" compute_attempts WHERE phase IN ({', '.join('?' * len(phases))})"
        " ORDER BY created_at, id",
        phases,
    )
    return [
        {
            "attempt_id": row["id"],
            "task_id": row["task_id"],
            "template_id": row["template_id"],
            "phase": row["phase"],
            "task_state": PHASE_STATE[row["phase"]].value,
            "remote_job_id": row["remote_job_id"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _since(row: Any) -> float:
    """When the wait began. Every look at an open attempt updates the row, so the wait of an
    unconfirmed submit is counted from the submit, and that of a job that is not listed from the
    first look that missed it."""
    if row["phase"] in UNCONFIRMED:
        return row["created_at"]
    if row["phase"] in POLLED and row["error_code"] == "outcome_unknown":
        return json.loads(row["error_params"]).get(MISSING_SINCE, row["updated_at"])
    return row["updated_at"]


def _why_stuck(row: Any, now: float) -> tuple[str, str, dict[str, int]] | None:
    """Why an attempt needs a person, as (English text, code, params); None while it is on its
    way. The code is a ``compute_stuck`` code."""
    age = now - _since(row)
    if row["phase"] in UNCONFIRMED and row["error_code"] != "outcome_unknown":
        if age > RECONCILE_AFTER_SECONDS:  # its error only says why it is waiting
            text = "waiting for reconciliation: the outcome of the submit is unknown"
            return text, "reconcile_wait", {"age_seconds": int(age)}
        return None
    unfetched = row["phase"] == "failed" and row["error_code"] not in LEFTOVER_CODES
    if unfetched and age <= STUCK_AFTER_SECONDS:  # its files may still be fetched
        return None
    if row["error"]:
        return f"error: {row['error']}", "error", {}
    if row["phase"] in POLLED and age > STUCK_AFTER_SECONDS:
        return f"not refreshed for {int(age)} seconds", "not_refreshed", {"age_seconds": int(age)}
    if unfetched or (row["phase"] == "fetching" and age > STUCK_AFTER_SECONDS):
        return f"not fetched for {int(age)} seconds", "not_fetched", {"age_seconds": int(age)}
    return None


def _stuck(db: Database, now: float) -> list[dict[str, Any]]:
    """Open attempts that need a person, and finished ones that left a job or directory behind."""
    phases = (*LIVE, "fetching", "needs_review")
    phase_marks, code_marks = ("?, " * len(phases))[:-2], ("?, " * len(LEFTOVER_CODES))[:-2]
    rows = db.query(
        "SELECT id, task_id, phase, error, error_code, error_params, created_at, updated_at"
        f" FROM compute_attempts WHERE phase IN ({phase_marks})"
        f" OR (phase IN ('done', 'failed') AND error_code IN ({code_marks}))"
        f" OR ({UNFETCHED_FAILURE})",
        (*phases, *LEFTOVER_CODES),
    )
    found = []
    for row in sorted(rows, key=lambda row: (_since(row), row["id"])):
        why = _why_stuck(row, now)
        if why is None:
            continue
        reason, code, params = why
        entry = {
            "attempt_id": row["id"],
            "task_id": row["task_id"],
            "phase": row["phase"],
            "reason": reason,
            "reason_code": code,
            "reason_params": params,
            "since": _since(row),
        }
        if code == "error":  # the attempt's own error, as coded ('' on an old attempt)
            entry["error_code"] = row["error_code"]
            params = json.loads(row["error_params"])
            entry["error_params"] = {k: v for k, v in params.items() if k != MISSING_SINCE}
        found.append(entry)
    return found
