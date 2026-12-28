"""Compute submission service (architecture doc §9.4).

Sends registered job templates to a ``ComputeBackend`` after checking membership, parameters and
three quotas (task budget, service cap, last recorded project balance). The attempt id is stored
before submission and becomes the remote job name ``gb-<attempt_id>``, so a lost receipt can be
reconciled by name instead of resubmitting.

Accounting: compute (cpu hours) and storage (GB) are separate quotas. The project balance is a
compute balance only; the backend exposes no storage balance. A backend that cannot report a
balance (FirecREST) leaves it to an operator (``record_balance``); a missing balance is never read
as zero or as unlimited. Usage a backend does not report is charged as the whole reservation.

A job the cluster does not list has not failed: its attempt stays open and keeps its reservation.
A job's remote directory is deleted in two cases only: its results were fetched, verified and
recorded here first, or an operator settled the attempt.

Inputs are references under ``input_root`` (``<snapshot id>/<path>``). The service resolves them to
local paths and hands those to the backend, but only after ``input_guard(task_id, ref)`` has
accepted each one; with a root and no guard, inputs are refused (fail closed).

No write waits for another program's lock on the database (``Database.never_wait``). One that comes
before a remote step, or records only a remote state that can be read again, fails at once. One that
records what was done on the cluster is tried until it is stored (``when_free``).
"""

import asyncio
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from growbridge.archive.db import Database, is_busy, is_free
from growbridge.archive.ids import file_digest, new_id
from growbridge.compute import refusals
from growbridge.compute.backend import (
    BackendError,
    BackendUnavailable,
    ComputeBackend,
    JobNotListed,
    JobTemplate,
    OutputTooLarge,
    RemoteJob,
    SubmitRejected,
)
from growbridge.compute.errors import (
    CLEARED,
    MISSING_SINCE,
    Problem,
    coded,
    is_output_limit,
)
from growbridge.compute.overview import LEFTOVER_CODES, UNCONFIRMED, build_overview
from growbridge.compute.params import require_amount, validate_inputs, validate_params
from growbridge.compute.phases import (
    FETCHABLE,
    LIVE,
    POLL_AFTER_SECONDS,
    POLLED,
    RECONCILE_AFTER_SECONDS,
    TICK_BATCH,
    TICK_EVERY_SECONDS,
)
from growbridge.compute.settlement import (
    CANCEL_UNKNOWN,
    IN_FLIGHT,
    Attempt,
    Settlement,
    _describe,
)

REMOTE_PHASE = {
    "queued": "queued", "running": "running", "completed": "fetching",
    "failed": "failed", "cancelled": "cancelled",
}  # fmt: skip
BYTES_PER_GB = 10**9  # storage is reserved in decimal gigabytes
NOT_LISTED = (
    "outcome unknown: the job is not in the cluster's job list; it may have run or still be"
    " running, so its reservation and its files are kept"
)
STEPS = [
    "CREATE TABLE compute_attempts(id TEXT PRIMARY KEY, task_id TEXT NOT NULL,"
    " submitter TEXT NOT NULL, csc_user TEXT NOT NULL, template_id TEXT NOT NULL,"
    " template_version INTEGER NOT NULL, params TEXT NOT NULL, inputs TEXT NOT NULL,"
    " phase TEXT NOT NULL, remote_job_id TEXT, reserved_cpu REAL NOT NULL,"
    " reserved_storage REAL NOT NULL, used_cpu REAL NOT NULL DEFAULT 0,"
    " used_storage REAL NOT NULL DEFAULT 0, analysis_version INTEGER NOT NULL,"
    " parent_id TEXT, root_id TEXT NOT NULL, checksums TEXT NOT NULL DEFAULT '{}',"
    " error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,"
    " settled_at REAL)",
    "CREATE TABLE compute_task_budgets(task_id TEXT PRIMARY KEY, cpu_hours REAL NOT NULL,"
    " storage_gb REAL NOT NULL)",
    "CREATE TABLE compute_balances(id INTEGER PRIMARY KEY AUTOINCREMENT, balance REAL NOT NULL,"
    " recorded_at REAL NOT NULL)",
    "ALTER TABLE compute_balances ADD COLUMN entered_by TEXT NOT NULL DEFAULT 'backend'",
    "ALTER TABLE compute_balances ADD COLUMN note TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE compute_attempts ADD COLUMN settled_by TEXT",
    "ALTER TABLE compute_attempts ADD COLUMN settle_reason TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE compute_attempts ADD COLUMN storage_limit_gb REAL",
    "ALTER TABLE compute_attempts ADD COLUMN error_code TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE compute_attempts ADD COLUMN error_params TEXT NOT NULL DEFAULT '{}'",
]


class ArtifactMismatch(RuntimeError):
    """Fetched artifacts failed verification; the remote files were kept."""


def _limit_columns(error: OutputTooLarge) -> dict[str, str]:
    """The code and params of a refused fetch, from the numbers the backend measured: too many
    files is counted in files, every other limit in bytes."""
    if error.limit_kind == "files":
        counts = {"file_count": error.file_count, "limit_count": error.limit_count}
        return coded("too_many_files", counts)
    params = {"limit_kind": error.limit_kind, "bytes": error.size, "limit": error.limit}
    return coded("output_limit", params)


class ComputeService(Settlement):
    def __init__(
        self,
        db: Database,
        clock: Any,
        backend: ComputeBackend,
        templates: Sequence[JobTemplate],
        members: Mapping[str, str],
        service_cpu_cap: float,
        service_storage_cap: float,
        input_root: Path | None = None,
    ) -> None:
        self.db, self.clock, self.backend = db, clock, backend
        self.input_root = input_root
        self.input_guard: Callable[[str, str], None] | None = None  # (task_id, input reference)
        self.members = dict(members)
        self.service_cpu_cap, self.service_storage_cap = service_cpu_cap, service_storage_cap
        self.templates: dict[str, JobTemplate] = {}
        for template in sorted(templates, key=lambda t: t.version):
            self.templates[template.id] = template  # newest version wins
        self._inflight: set[str] = set()
        self._fetching: set[str] = set()  # the attempts a fetch is running for
        self._last_tick: float | None = None
        db.migrate("compute", STEPS)

    # -- budgets --------------------------------------------------------------------------
    def set_task_budget(self, task_id: str, cpu_hours: float, storage_gb: float) -> None:
        for field, value in (("cpu_hours", cpu_hours), ("storage_gb", storage_gb)):
            require_amount(value, "a task budget", field)
        self.db.execute(
            "INSERT INTO compute_task_budgets VALUES (?, ?, ?) ON CONFLICT(task_id)"
            " DO UPDATE SET cpu_hours = excluded.cpu_hours, storage_gb = excluded.storage_gb",
            (task_id, cpu_hours, storage_gb),
        )

    def record_balance(self, cpu_hours: float, entered_by: str, note: str = "") -> None:
        """An operator's reading of the project's remaining cpu hours (appended, never edited)."""
        require_amount(cpu_hours, "a balance", "cpu_hours")
        self.db.execute(
            "INSERT INTO compute_balances(balance, recorded_at, entered_by, note)"
            " VALUES (?, ?, ?, ?)",
            (cpu_hours, self.clock.now(), entered_by, note),
        )

    async def refresh_balance(self) -> float | None:
        """Ask the backend; if it has no balance, keep the latest recorded one (or ``None``)."""
        try:
            value = await self.backend.balance()
        except BackendUnavailable:
            row = self.db.one("SELECT balance FROM compute_balances ORDER BY id DESC LIMIT 1")
            return None if row is None else row["balance"]
        self.record_balance(value, "backend")
        return value

    def _check_caps(self, task_id: str, template: JobTemplate) -> None:
        budget = self.db.one("SELECT * FROM compute_task_budgets WHERE task_id = ?", (task_id,))
        balance = self.db.one("SELECT * FROM compute_balances ORDER BY id DESC LIMIT 1")
        if budget is None or balance is None:
            raise refusals.quota_not_recorded(task_id)
        sums = "SUM(reserved_cpu + used_cpu) AS c, SUM(reserved_storage + used_storage) AS s"
        task = self.db.one(f"SELECT {sums} FROM compute_attempts WHERE task_id = ?", (task_id,))
        every = self.db.one(f"SELECT {sums} FROM compute_attempts")
        exposure = self.db.one(
            "SELECT SUM(reserved_cpu) + SUM(CASE WHEN settled_at >= ? THEN used_cpu ELSE 0 END)"
            " AS c FROM compute_attempts",
            (balance["recorded_at"],),
        )
        cpu, gb = template.max_cpu_hours, template.max_storage_gb
        left = {  # what each limit still allows, per resource
            "task": (budget["cpu_hours"] - (task["c"] or 0),
                     budget["storage_gb"] - (task["s"] or 0)),
            "cap": (self.service_cpu_cap - (every["c"] or 0),
                    self.service_storage_cap - (every["s"] or 0)),
            "balance": balance["balance"] - (exposure["c"] or 0),
        }  # fmt: skip
        over_task, over_cap = refusals.quota_over_task_budget, refusals.quota_over_service_cap
        checks = [
            (over_task, "cpu_hours", cpu, left["task"][0]),
            (over_task, "storage_gb", gb, left["task"][1]),
            (over_cap, "cpu_hours", cpu, left["cap"][0]),
            (over_cap, "storage_gb", gb, left["cap"][1]),
            (refusals.quota_over_balance, "cpu_hours", cpu, left["balance"]),
        ]  # fmt: skip
        for refuse, resource, need, available in checks:
            if need > available:
                raise refuse(resource, need, available)

    # -- lookup helpers -------------------------------------------------------------------
    def _member(self, submitter: str) -> str:
        if submitter not in self.members:
            raise refusals.member_unmapped(submitter)
        return self.members[submitter]

    def attempt_task(self, attempt_id: str, submitter: str) -> str:
        """The task an attempt was submitted under, read here without asking the backend."""
        return self._owned(attempt_id, submitter).task_id

    def _owned(self, attempt_id: str, submitter: str) -> Attempt:
        self._member(submitter)
        attempt = self._load(attempt_id)
        if attempt.submitter != submitter:
            raise refusals.attempt_other_submitter(attempt_id)
        return attempt

    def _require_writable(self) -> None:
        """Before a remote step: raises the lock's own error (``is_busy``) while another program
        holds the database."""
        with self.db.transaction(wait=False):
            pass

    def _apply_remote(self, attempt_id: str, job: RemoteJob) -> bool:
        phase = REMOTE_PHASE[job.state]
        if phase in POLLED:
            return self._update(  # a poll that works clears an error an earlier one left
                attempt_id, LIVE, unsettled=True, phase=phase, remote_job_id=job.job_id, **CLEARED
            )
        return self._settle(attempt_id, phase, job)

    # -- submission -----------------------------------------------------------------------
    async def submit_compute_job(
        self,
        task_id: str,
        submitter: str,
        template_id: str,
        params: Mapping[str, Any],
        inputs: Mapping[str, str],
    ) -> Attempt:
        csc_user = self._member(submitter)
        template = self.templates.get(template_id)
        if template is None:
            raise refusals.template_not_found(template_id)
        clean = validate_params(template, params)
        refs = validate_inputs(inputs)
        local = await self._check_inputs(task_id, refs)  # before anything is reserved
        attempt = self._reserve(task_id, submitter, csc_user, template, clean, refs)
        return await self._launch(attempt, template, local)

    async def _check_inputs(self, task_id: str, refs: Mapping[str, str]) -> dict[str, str]:
        """The local paths of ``refs``; the guard must have accepted each reference first.

        Once per submit or retry, not again at launch: a snapshot is immutable once frozen, so
        the check right before the reservation is as good as one right before the upload, and a
        second check would hash the whole snapshot again. The guard hashes, so it runs in a
        thread; the event loop (and the executor tick) keeps going meanwhile.
        """
        if not refs:
            return {}
        guard = self.input_guard
        if self.input_root is None or guard is None:
            raise refusals.inputs_unavailable()
        root, found = self.input_root.resolve(), {}
        for name, ref in refs.items():
            await asyncio.to_thread(guard, task_id, ref)
            path = (root / ref).resolve()  # follows links: one that leaves the snapshot is refused
            scope = (root / ref.partition("/")[0]).resolve()  # the snapshot the guard accepted
            if not path.is_relative_to(scope) or not path.exists():
                raise refusals.param_input_missing(name)
            found[name] = str(path)
        return found

    def _reserve(
        self,
        task_id: str,
        submitter: str,
        csc_user: str,
        template: JobTemplate,
        params: dict[str, Any],
        inputs: dict[str, str],
        parent: Attempt | None = None,
        analysis_version: int = 1,
    ) -> Attempt:
        """Check the three caps and insert the reservation in one transaction."""
        attempt_id, now = new_id("att"), self.clock.now()
        root_id = parent.root_id if parent else attempt_id
        with self.db.transaction():
            self._check_unresolved(task_id, template, params, inputs)
            if parent is not None:
                self._check_retry_limit(root_id, template)
            self._check_caps(task_id, template)
            self.db.execute(
                "INSERT INTO compute_attempts(id, task_id, submitter, csc_user, template_id,"
                " template_version, params, inputs, phase, reserved_cpu, reserved_storage,"
                " analysis_version, parent_id, root_id, created_at, updated_at, storage_limit_gb)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt_id, task_id, submitter, csc_user, template.id, template.version,
                    json.dumps(params), json.dumps(inputs), template.max_cpu_hours,
                    template.max_storage_gb, analysis_version, parent.id if parent else None,
                    root_id, now, now, template.max_storage_gb,
                ),
            )  # fmt: skip
        return self._load(attempt_id)

    def _check_unresolved(
        self, task_id: str, template: JobTemplate, params: dict[str, Any], inputs: dict[str, str]
    ) -> None:
        """Refuse exactly the work of an attempt that may have run: it would be computed twice. That
        is also one still ``prepared`` whose submit nobody waits for any more: the process or the
        run ended before the answer was recorded."""
        rows = self.db.query(
            "SELECT id, params, inputs FROM compute_attempts WHERE phase IN (?, ?)"
            " AND task_id = ? AND template_id = ? AND template_version = ? ORDER BY created_at, id",
            (*UNCONFIRMED, task_id, template.id, template.version),
        )
        for row in rows:
            if row["id"] in self._inflight:
                continue
            if (json.loads(row["params"]), json.loads(row["inputs"])) == (params, inputs):
                raise refusals.attempt_unresolved(row["id"])

    def _check_retry_limit(self, root_id: str, template: JobTemplate) -> None:
        row = self.db.one(
            "SELECT COUNT(*) AS n FROM compute_attempts WHERE root_id = ? AND id != ?",
            (root_id, root_id),
        )
        if row["n"] >= template.max_retries:
            raise refusals.quota_retry_limit(template.max_retries)

    async def _launch(
        self, attempt: Attempt, template: JobTemplate, local: Mapping[str, str]
    ) -> Attempt:
        """Submit once and record the answer. The attempt stays in flight until that is recorded,
        however long another program holds the database: nothing else looks at it, and the caller
        gets no error it would answer with a second submit."""
        self._inflight.add(attempt.id)
        try:
            job_id = await self.backend.submit(attempt.job_name, template, attempt.params, local)
        except SubmitRejected as error:
            write = partial(
                self._settle, attempt.id, "failed", None, error=str(error),
                allowed=("prepared",), **coded("submit_rejected"),
            )  # fmt: skip
            if not await self._store(attempt.id, "the refusal of the submit", write):
                # ended meanwhile: now it is certain that no job came of it
                text = "cancelled; the cluster refused the submit"
                await self._end_late(attempt.id, text, coded("cancelled_no_job"))
        except Exception as error:  # noqa: BLE001  receipt lost: the job may exist remotely
            write = partial(
                self._update, attempt.id, ("prepared",), phase="reconcile", error=repr(error),
                **coded("submit_failed"),
            )  # fmt: skip
            if not await self._store(attempt.id, "the failure of the submit", write):
                await self._cancel_orphan(attempt, None)
        else:
            write = partial(
                self._update, attempt.id, ("prepared",), unsettled=True, phase="queued",
                remote_job_id=job_id,
            )  # fmt: skip
            if not await self._store(attempt.id, "the job id", write):
                await self._cancel_orphan(attempt, job_id)
        finally:
            self._inflight.discard(attempt.id)
        return self._load(attempt.id)

    # -- query and reconcile --------------------------------------------------------------
    async def get_compute_job(self, attempt_id: str, submitter: str) -> Attempt:
        attempt = self._owned(attempt_id, submitter)
        if attempt.phase in POLLED and attempt.remote_job_id:
            self._require_writable()  # else the answer could not be recorded: ask again later
            self._apply_remote(attempt_id, await self.backend.status(attempt.remote_job_id))
            return self._load(attempt_id)
        return attempt

    async def reconcile(self, attempt_id: str) -> Attempt:
        attempt = self._load(attempt_id)
        if attempt_id in self._inflight:
            return attempt
        if attempt.phase in UNCONFIRMED:
            job = await self.backend.find_by_name(attempt.job_name)
            if job is None:  # no evidence either way: it stays open, and is looked up again
                self._update(attempt_id, UNCONFIRMED, unsettled=True, phase="reconcile",
                             error=NOT_LISTED, **coded("outcome_unknown"))  # fmt: skip
            else:
                self._apply_remote(attempt_id, job)
        elif attempt.phase in POLLED and attempt.remote_job_id:
            self._apply_remote(attempt_id, await self.backend.status(attempt.remote_job_id))
        return self._load(attempt_id)

    async def cancel(self, attempt_id: str, submitter: str) -> None:
        attempt = self._owned(attempt_id, submitter)
        if attempt.phase not in ("prepared", "reconcile", *POLLED):
            raise refusals.attempt_not_cancellable(attempt_id, attempt.phase)
        self._require_writable()
        job_id, in_flight = attempt.remote_job_id, attempt_id in self._inflight
        if job_id is None:
            found = await self.backend.find_by_name(attempt.job_name)
            # its submit may have been answered during the look-up
            job_id = found.job_id if found else self._load(attempt_id).remote_job_id
        # Without a job nothing was done on the cluster yet. These two writes do not wait for a
        # lock: a submit answered meanwhile would be recorded over, and its job left running.
        if job_id is None and in_flight:  # ``_cancel_orphan`` acts on an answer still to come
            self._settle(attempt_id, "failed", None, f"{CANCEL_UNKNOWN}; {IN_FLIGHT}",
                         unknown=True, **coded("cancel_unknown"))  # fmt: skip
            return
        if job_id is None:  # nothing to cancel was found: it may yet have run, so it is charged
            self._settle(attempt_id, "cancelled", None, "cancelled; no remote job was found",
                         unknown=True, **coded("cancelled_no_job"))  # fmt: skip
            return
        await self.backend.cancel(job_id)
        try:
            job = await self.backend.status(job_id)
        except Exception as error:  # noqa: BLE001  gone from the listing: the state is unknown
            write = partial(
                self._settle, attempt_id, "failed", None, f"{CANCEL_UNKNOWN} ({_describe(error)})",
                unknown=True, remote_job_id=job_id, **coded("cancel_unknown"),
            )  # fmt: skip
        else:
            write = partial(self._settle, attempt_id, "cancelled", job)
        await self._store(attempt_id, "the cancel", write)

    # -- recovery: the tick and the operator ----------------------------------------------
    async def tick(self) -> None:
        """Look again at attempts nobody has answered for, so none stays stuck with a held
        reservation: an unanswered submit is reconciled by name, a live job is polled.

        Rate-limited, a few attempts at a time, and an attempt that fails is recorded and skipped.
        The runtime runs this as a background job that the once-a-second tick starts and never
        waits for (``runtime_background``), and each backend call has its own time limit.

        While another program holds the database nothing is asked: the answer could not be
        recorded, and the remote state can be read again later. That is no failure, and the next
        tick looks whether the lock is over instead of waiting for its turn.
        """
        mono = self.clock.monotonic()
        if self._last_tick is not None and mono - self._last_tick < TICK_EVERY_SECONDS:
            return
        due = self._due()
        if due and not is_free(self.db):
            return
        self._last_tick = mono
        try:
            for attempt_id in due:
                await self._look_again(attempt_id)
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            self._last_tick = None

    async def _look_again(self, attempt_id: str) -> None:
        try:
            await self.reconcile(attempt_id)
        except JobNotListed:  # not a failure: it stays in its phase and is polled again
            self._note_missing(attempt_id)
        except Exception as error:  # noqa: BLE001  one bad attempt must not stop the rest
            if is_busy(error):
                raise
            columns = {**coded("backend_error"), **self._missing_since(attempt_id)}
            self._update(attempt_id, unsettled=True, error=_describe(error), **columns)

    def _note_missing(self, attempt_id: str) -> None:
        """The list lacks the job of a queued or running attempt."""
        first = {"error_params": json.dumps({MISSING_SINCE: self.clock.now()})}
        columns = {**coded("outcome_unknown"), **first, **self._missing_since(attempt_id)}
        self._update(attempt_id, POLLED, unsettled=True, error=NOT_LISTED, **columns)

    def _missing_since(self, attempt_id: str) -> dict[str, str]:
        """The column that keeps when the job was first missed, if it is missing. Only a look that
        finds the job clears it (``CLEARED``), not one that failed."""
        since = self._load(attempt_id).error_params.get(MISSING_SINCE)
        return {} if since is None else {"error_params": json.dumps({MISSING_SINCE: since})}

    def _due(self) -> list[str]:
        now = self.clock.now()
        rows = self.db.query(
            "SELECT id FROM compute_attempts WHERE (phase IN ('prepared', 'reconcile')"
            " AND updated_at <= ?) OR (phase IN ('queued', 'running') AND updated_at <= ?)"
            " ORDER BY updated_at, id LIMIT ?",
            (now - RECONCILE_AFTER_SECONDS, now - POLL_AFTER_SECONDS, TICK_BATCH),
        )
        return [row["id"] for row in rows]

    # -- artifacts and retry --------------------------------------------------------------
    async def fetch_compute_artifacts(
        self, attempt_id: str, submitter: str, out_dir: Path
    ) -> dict[str, str]:
        """Bring the outputs home, verified and recorded, then delete them on the cluster.

        One fetch of an attempt at a time, as two would write to the same files. The guard lives
        in this process only: the fetch ends with the process, so a restart leaves nothing set.
        """
        attempt = self._owned(attempt_id, submitter)
        if attempt_id in self._fetching:
            raise refusals.attempt_fetch_running(attempt_id)
        self._fetching.add(attempt_id)
        try:
            return await self._fetch(attempt, out_dir)
        finally:
            self._fetching.discard(attempt_id)

    async def _fetch(self, attempt: Attempt, out_dir: Path) -> dict[str, str]:
        attempt_id = attempt.id
        if attempt.phase not in FETCHABLE or not attempt.remote_job_id:
            raise refusals.attempt_nothing_to_fetch(attempt_id, attempt.phase)
        if attempt.settled_by:  # the operator's decision is final; a submitter cannot reopen it
            message = "an operator settled this attempt: it is final"
            raise refusals.attempt_settled_by_operator(attempt_id, message)
        # Half an output could pass for the whole: of a job that may still be writing, or of a
        # failed one whose files are stored here already and may be partly deleted there.
        if attempt.phase == "failed" and (
            attempt.error.startswith(CANCEL_UNKNOWN) or attempt.error_code in LEFTOVER_CODES
        ):
            raise refusals.attempt_nothing_to_fetch(attempt_id, attempt.phase)
        limit = self._output_limit(attempt)
        self._record_fetch(attempt_id)  # the wait for a fetch is counted from here again
        try:
            reported = await self.backend.fetch(attempt.job_name, out_dir, limit)
        except OutputTooLarge as error:  # visible (stuck) and final until an operator settles it
            await self._store_fetch(
                attempt_id, phase="needs_review", error=str(error), **_limit_columns(error)
            )
            raise
        except BackendError as error:  # visible too, but a retry may work
            await self._store_fetch(attempt_id, error=_describe(error), **coded("backend_error"))
            raise
        problems = await asyncio.to_thread(self._verify, out_dir, reported)  # hashes the files
        if problems:
            phase = "failed" if attempt.phase == "failed" else "needs_review"
            said = "; ".join(problem.text for problem in problems)
            await self._store_fetch(
                attempt_id, phase=phase, error=said, **coded(problems[0].code, problems[0].params)
            )
            raise ArtifactMismatch(said)
        phase = "failed" if attempt.phase == "failed" else "done"
        recorded = await self._store_fetch(  # before anything is deleted on the cluster
            attempt_id, phase=phase, checksums=json.dumps(reported),
            error="the cleanup on the cluster is not confirmed", **coded("cleanup_failed"),
        )  # fmt: skip
        if recorded:
            await self._clean_fetched(attempt, phase)
        elif self._load(attempt_id).settled_by:  # not a parallel fetch's win
            await self._discard(
                attempt_id, out_dir, reported
            )  # unrecorded files are not left behind
            message = "an operator settled this attempt during the fetch"
            raise refusals.attempt_settled_by_operator(attempt_id, message)
        return reported

    async def _clean_fetched(self, attempt: Attempt, phase: str) -> None:
        """Delete the remote directory of a recorded result. The attempt already says that the
        cleanup failed; only a cleanup that worked clears that, so a stop in between leaves it."""
        outcome = CLEARED
        try:
            await self.backend.cleanup_by_name(attempt.job_name)
        except Exception as error:  # noqa: BLE001  the results are safe here: shown, not raised
            outcome = {"error": f"cleanup failed ({_describe(error)})", **coded("cleanup_failed")}
        write = partial(self._update, attempt.id, (phase,), unsettled_by_hand=True, **outcome)
        await self._store(attempt.id, "the clean-up after the fetch", write)

    @staticmethod
    async def _discard(attempt_id: str, out_dir: Path, reported: Mapping[str, str]) -> None:
        """Remove exactly the files a fetch brought home; ``_verify`` has already confined
        every name to ``out_dir``, and anything else in the directory is left alone."""

        def remove() -> None:
            for name in reported:
                (out_dir / name).unlink(missing_ok=True)

        try:
            await asyncio.to_thread(remove)
        except OSError as error:
            message = f"settled during the fetch; the downloaded files remain ({error})"
            raise refusals.attempt_settled_by_operator(attempt_id, message) from error

    def _record_fetch(self, attempt_id: str, **columns: Any) -> bool:
        """Write a fetch's outcome, unless an operator settled the attempt meanwhile."""
        return self._update(attempt_id, FETCHABLE, unsettled_by_hand=True, **columns)

    async def _store_fetch(self, attempt_id: str, **columns: Any) -> bool:
        """``_record_fetch`` once the backend has answered: it waits for a locked database."""
        write = partial(self._record_fetch, attempt_id, **columns)
        return await self._store(attempt_id, "the outcome of the fetch", write)

    def _output_limit(self, attempt: Attempt) -> int:
        """The most bytes a fetch may bring home: the storage the attempt reserved."""
        if is_output_limit(attempt.error, attempt.error_code) and attempt.phase == "needs_review":
            raise refusals.attempt_outputs_over_limit(attempt.id)
        gigabytes = attempt.storage_limit_gb
        if gigabytes is None:  # an attempt from before the limit was stored
            template = self.templates.get(attempt.template_id)
            if template is None:
                raise refusals.attempt_no_storage_limit(attempt.id, attempt.template_id)
            gigabytes = template.max_storage_gb
        return int(gigabytes * BYTES_PER_GB)

    @staticmethod
    def _verify(out_dir: Path, reported: Mapping[str, str]) -> list[Problem]:
        if not reported:
            return [Problem("no artifacts returned", "no_artifacts", {})]
        root, problems = out_dir.resolve(), []
        for name, expected in reported.items():
            path = (out_dir / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                text = f"{name}: missing or outside the output directory"
                problems.append(Problem(text, "artifact_missing", {"name": name}))
            elif file_digest(path) != expected:
                problems.append(Problem(f"{name}: checksum mismatch", "artifact_mismatch",
                                        {"name": name}))  # fmt: skip
        return problems

    async def retry(self, attempt_id: str, adjustments: dict[str, Any]) -> tuple[Attempt, bool]:
        """Resubmit a failed attempt; returns (new attempt, new analysis version?)."""
        attempt = self._load(attempt_id)
        csc_user = self._member(attempt.submitter)
        if attempt.phase != "failed":
            raise refusals.attempt_not_retryable(attempt_id, attempt.phase)
        template = self.templates.get(attempt.template_id)
        if template is None or template.version != attempt.template_version:
            raise refusals.template_version_unregistered(
                attempt.template_id, attempt.template_version
            )
        params = validate_params(template, {**attempt.params, **adjustments})
        local = await self._check_inputs(attempt.task_id, attempt.inputs)  # still in scope?
        changed = any(
            name in template.result_changing and params[name] != attempt.params.get(name)
            for name in adjustments
        )
        version = attempt.analysis_version + (1 if changed else 0)
        new = self._reserve(
            attempt.task_id, attempt.submitter, csc_user, template, params, attempt.inputs,
            parent=attempt, analysis_version=version,
        )  # fmt: skip
        return await self._launch(new, template, local), changed

    # -- what the workbench shows ---------------------------------------------------------
    def overview(self) -> dict[str, Any]:
        """Balance, per-task budgets and usage, the service totals, open and stuck jobs."""
        caps = (self.service_cpu_cap, self.service_storage_cap)
        return build_overview(self.db, self.clock, *caps)
