"""A compute attempt's record and how it ends: the charge, the operator's settlement, and what is
stopped and deleted on the cluster.

``ComputeService`` inherits ``Settlement``; it reads the service's database, clock and backend.
"""

import json
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, TypeVar

from growbridge.archive.db import Database, when_free, write_once
from growbridge.archive.models import Model
from growbridge.compute import refusals
from growbridge.compute.backend import (
    REMOTE_TERMINAL,
    ComputeBackend,
    JobNotListed,
    RemoteJob,
)
from growbridge.compute.errors import coded
from growbridge.compute.overview import JOB_LEFT_CODES, LEFTOVER_CODES, UNFETCHED_FAILURE
from growbridge.compute.phases import LIVE, PHASE_STATE, Phase
from growbridge.workflow.states import TaskState

T = TypeVar("T")
MAX_REASON_CHARS = 500  # of a reason repeated in the error text (the whole one has its column)
IN_FLIGHT = "its submit had not been answered yet: a job may still run"
LATE_NOT_LISTED = (
    "ended while its submit was under way, and the cluster does not list the job: it may still run"
)
CANCEL_UNKNOWN = "cancel requested; the remote state is unknown"


class Attempt(Model):
    id: str
    task_id: str
    submitter: str
    csc_user: str
    template_id: str
    template_version: int
    params: dict[str, Any]
    inputs: dict[str, str]
    phase: Phase
    remote_job_id: str | None = None
    reserved_cpu: float
    reserved_storage: float
    used_cpu: float = 0.0
    used_storage: float = 0.0
    analysis_version: int = 1
    parent_id: str | None = None
    root_id: str
    checksums: dict[str, str] = {}
    error: str = ""
    error_code: str = ""  # a compute_error code for ``error``; '' on an attempt from before codes
    error_params: dict[str, Any] = {}
    settled_by: str | None = None  # the operator who settled it by hand, if one did
    settle_reason: str = ""
    storage_limit_gb: float | None = None  # the template's max_storage_gb when it was reserved
    created_at: float
    updated_at: float

    @property
    def task_state(self) -> TaskState:
        return PHASE_STATE[self.phase]

    @property
    def job_name(self) -> str:
        return f"gb-{self.id}"


def _describe(error: BaseException) -> str:
    """For a record kept on an attempt. A backend's own errors never carry a credential."""
    return f"{type(error).__name__}: {error}"[:300]


def _clip(reason: str) -> str:
    return reason[:MAX_REASON_CHARS]


def _settled_text(attempt: Attempt) -> str:
    return f"settled by an operator: {_clip(attempt.settle_reason)}"


def _pending(text: str, cancel: bool, in_flight: bool) -> dict[str, str]:
    """The error columns of a settlement whose remote steps are not done yet."""
    note = IN_FLIGHT if in_flight else "the cleanup on the cluster is not confirmed"
    code = coded("cancel_failed") if cancel else coded("cleanup_failed")
    return {"error": f"{text}; {note}", **code}


class Settlement:
    db: Database
    clock: Any
    backend: ComputeBackend
    _inflight: set[str]  # the attempts whose submit has not been answered yet

    def _load(self, attempt_id: str) -> Attempt:
        row = self.db.one("SELECT * FROM compute_attempts WHERE id = ?", (attempt_id,))
        if row is None:
            raise refusals.attempt_not_found(attempt_id)
        data = dict(row)
        data.pop("settled_at")
        for key in ("params", "inputs", "checksums", "error_params"):
            data[key] = json.loads(data[key])
        return Attempt(**data)

    def _update(
        self,
        attempt_id: str,
        allowed: Sequence[str] | None = None,
        unsettled: bool = False,
        unsettled_by_hand: bool = False,
        **columns: Any,
    ) -> bool:
        """Write columns; with ``allowed``/``unsettled`` the write is a guarded transition.

        A late writer (a poll or submit that raced a cancel or reconcile) matches no row and
        returns False, so it cannot resurrect a settled attempt or settle it twice. With
        ``unsettled_by_hand`` an attempt an operator has settled is left as they left it.
        """
        columns["updated_at"] = self.clock.now()
        assignments = ", ".join(f"{name} = ?" for name in columns)
        sql, params = f"UPDATE compute_attempts SET {assignments} WHERE id = ?", [*columns.values()]
        params.append(attempt_id)
        if allowed is not None:
            sql += f" AND phase IN ({', '.join('?' * len(allowed))})"
            params.extend(allowed)
        if unsettled:
            sql += " AND settled_at IS NULL"
        if unsettled_by_hand:
            sql += " AND settled_by IS NULL"
        return self.db.execute(sql, params).rowcount == 1

    def _settle(
        self,
        attempt_id: str,
        phase: str,
        job: RemoteJob | None,
        error: str = "",
        allowed: Sequence[str] = LIVE,
        unknown: bool = False,
        **more: Any,
    ) -> bool:
        """Charge the attempt and release its reservation, once.

        The charge is the reported usage of ``job``, or the whole reservation where the backend
        reports none, or where the outcome is ``unknown`` (never zero then). Only an attempt that
        certainly never reached the scheduler (``job`` None, not ``unknown``) is charged nothing.
        """
        used_cpu, used_storage = self._usage(attempt_id, job, unknown)
        columns: dict[str, Any] = {
            "phase": phase,
            "reserved_cpu": 0.0,
            "reserved_storage": 0.0,
            "used_cpu": used_cpu,
            "used_storage": used_storage,
            "settled_at": self.clock.now(),
            "error": error,
            "error_code": "",
            "error_params": "{}",
            **more,
        }
        if job is not None:
            columns["remote_job_id"] = job.job_id
        return self._update(attempt_id, allowed=allowed, unsettled=True, **columns)

    def _usage(
        self, attempt_id: str, job: RemoteJob | None, unknown: bool = False
    ) -> tuple[float, float]:
        """What to charge: the reported usage, or the whole reservation where none is reported.

        The reservation only changes when the attempt is settled (a guarded write), so reading it
        here and writing the charge afterwards is safe.
        """
        if job is None and not unknown:
            return 0.0, 0.0
        row = self.db.one(
            "SELECT reserved_cpu, reserved_storage FROM compute_attempts WHERE id = ?",
            (attempt_id,),
        )
        cpu = None if job is None else job.cpu_hours_used
        storage = None if job is None else job.storage_gb_used
        return (
            row["reserved_cpu"] if cpu is None else cpu,
            row["reserved_storage"] if storage is None else storage,
        )

    # -- what is recorded after a remote step ----------------------------------------------
    async def _store(self, attempt_id: str, what: str, write: Callable[[], T]) -> T:
        """Record what has happened on the cluster, as soon as no other program holds the
        database: the backend is not asked again for it (``when_free``)."""
        return await when_free(self.db, write, f"{what} of compute attempt {attempt_id}")

    def _note_steps(self, attempt_id: str, columns: dict[str, str]) -> None:
        """What came of an operator's remote steps, tried once and never raised: without it the
        attempt still says that they are not confirmed, stays listed and can be settled again."""
        if columns:
            what = f"the end of the clean-up of compute attempt {attempt_id}"
            write_once(self.db, lambda: self._update(attempt_id, **columns), what)

    # -- a submit that answers after its attempt has ended --------------------------------
    async def _cancel_orphan(self, attempt: Attempt, job_id: str | None) -> None:
        """The attempt was ended while its submit was in flight: stop the late remote job. One
        that may still run keeps the attempt listed, and its directory where it is."""
        try:
            if job_id is None:
                found = await self.backend.find_by_name(attempt.job_name)
                job_id = found.job_id if found else None
            if job_id is not None:
                await self.backend.cancel(job_id)
        except Exception as error:  # noqa: BLE001  keep the evidence on the ended attempt
            state = "unknown" if job_id is None else await self._job_state(job_id)
            # the submitter's own cancel already went through: a job that left the list is gone
            stopped = state == "unlisted" and self._load(attempt.id).phase == "cancelled"
            if state == "unlisted" and not stopped:
                text = f"{LATE_NOT_LISTED} (its cancel: {_describe(error)})"
                await self._orphan_left(attempt.id, text, coded("cancel_unknown"), job_id)
                return
            if state != "ended" and not stopped:
                text = f"orphan remote job not cancelled: {_describe(error)}"
                await self._orphan_left(attempt.id, text, coded("orphan_not_cancelled"), job_id)
                return
        if job_id is None:
            await self._orphan_left(attempt.id, LATE_NOT_LISTED, coded("cancel_unknown"), None)
            return
        write = partial(self._update, attempt.id, remote_job_id=job_id)
        await self._store(attempt.id, "the late job", write)
        await self._end_late(attempt.id, "late remote job cancelled", coded("late_cancelled"))

    async def _orphan_left(
        self, attempt_id: str, text: str, code: dict[str, str], job_id: str | None
    ) -> None:
        known = {} if job_id is None else {"remote_job_id": job_id}

        def write() -> bool:
            now, columns = self._load(attempt_id), {"error": text, **code}
            if now.settled_by is not None:
                columns = {"error": f"{_settled_text(now)}; {text}", **coded("cancel_failed")}
            return self._update(attempt_id, phase="failed", **known, **columns)

        await self._store(attempt_id, "the late job that may still run", write)

    async def _end_late(self, attempt_id: str, text: str, code: dict[str, str]) -> None:
        """No job is left of a submit that answered late. A cancelled attempt is now known to be
        cancelled; one an operator settled has its directory removed once more, as the submit may
        have written it after the settlement did."""
        columns = {"phase": "cancelled", "error": text, **code}
        write = partial(self._update, attempt_id, unsettled_by_hand=True, **columns)
        if await self._store(attempt_id, "the end of the late submit", write):
            return
        settled = self._load(attempt_id)
        found = await self._remote_steps(settled, _settled_text(settled), cancel=False)
        if found:
            write = partial(self._update, attempt_id, **found)
            await self._store(attempt_id, "the clean-up after the late submit", write)

    # -- the remote steps of a settlement --------------------------------------------------
    async def _cancel_remote(self, attempt: Attempt) -> str:
        """Cancel the job, looked up by its name when its id is not known. A job that has ended or
        is not listed leaves nothing to cancel; any other doubt raises. Returns what is worth
        noting: the error of a cancel whose job is not listed, as that proves little."""
        job_id = attempt.remote_job_id
        if job_id is None:
            found = await self.backend.find_by_name(attempt.job_name)
            if found is not None and found.state not in REMOTE_TERMINAL:
                await self.backend.cancel(found.job_id)
            return ""
        try:
            await self.backend.cancel(job_id)
        except Exception as error:
            state = await self._job_state(job_id)
            if state == "unlisted":
                return f"the job is not listed; its cancel was answered with {_describe(error)}"
            if state != "ended":
                raise
        return ""

    async def _job_state(self, job_id: str) -> str:
        """After a cancel that failed: "ended", "unlisted", or "unknown" for any doubt, as then
        the cancel's own error is what is reported."""
        try:
            ended = (await self.backend.status(job_id)).state in REMOTE_TERMINAL
        except JobNotListed:
            return "unlisted"
        except Exception:  # noqa: BLE001
            return "unknown"
        return "ended" if ended else "unknown"

    async def _remote_steps(
        self, attempt: Attempt, text: str, cancel: bool, in_flight: bool = False
    ) -> dict[str, str]:
        """Best effort: stop the job and remove its directory. Returns the error columns to record
        for it: ``text`` and what came of it. The attempt must already be stored with a leftover
        code, so that a stop in between leaves it listed; only steps that worked clear that. While
        its submit is ``in_flight`` they prove nothing: the code then stays until the submit has
        answered, and there is nothing to record (empty)."""
        notes: list[str] = []
        failed: list[dict[str, str]] = []  # the first one says what to do again
        if cancel:
            try:
                note = await self._cancel_remote(attempt)
                notes += [note] if note else []
            except Exception as error:  # noqa: BLE001
                notes.append(f"remote cancel failed ({_describe(error)})")
                failed.append(coded("cancel_failed"))
        try:
            await self.backend.cleanup_by_name(attempt.job_name)
        except Exception as error:  # noqa: BLE001
            notes.append(f"cleanup failed ({_describe(error)})")
            failed.append(coded("cleanup_failed"))
        if in_flight:
            if not failed:
                return {}
            notes.append(IN_FLIGHT)
            failed = [coded("cancel_failed")]
        code = failed[0] if failed else coded("settled_by_operator")
        return {"error": "; ".join([text, *notes]), **code}

    async def _clean_again(self, attempt: Attempt, actor: str, reason: str) -> Attempt:
        """Repeat only the remote steps of a finished attempt that left something behind: its
        phase, charge and checksums stay, and so do the first operator and reason. The text says
        the first reason and the latest one, so it does not grow with every try."""
        if attempt.settled_by is None:
            who = {"settled_by": actor, "settle_reason": reason}
            text = f"settled by an operator: {_clip(reason)}"
        else:
            who = {}
            text = f"{_settled_text(attempt)}; cleaned up again by an operator: {_clip(reason)}"
        in_flight = attempt.id in self._inflight
        job_left = attempt.error_code in JOB_LEFT_CODES  # or, from before codes, by its text
        cancel = in_flight or job_left or attempt.error.startswith(CANCEL_UNKNOWN)
        self._update(attempt.id, **who, **_pending(text, cancel, in_flight))
        self._note_steps(attempt.id, await self._remote_steps(attempt, text, cancel, in_flight))
        return self._load(attempt.id)

    async def settle_attempt(self, attempt_id: str, actor: str, reason: str) -> Attempt:
        """An operator ends an attempt nobody can recover (a job that is gone, a fetch that can
        never finish). A live attempt is charged its whole reservation, as its outcome is not
        known; one whose usage is already charged keeps that charge. Who and why are recorded.
        On a finished attempt that left a job or a directory on the cluster, only the remote steps
        are done. An attempt is stored as not cleaned up before those steps, and as settled only
        when they worked."""
        reason = reason.strip()
        if not reason:
            raise refusals.param_required("reason", "a reason is required")
        attempt = self._load(attempt_id)
        if self._left_behind(attempt):
            return await self._clean_again(attempt, actor, reason)
        text = f"settled by an operator: {_clip(reason)}"
        live, in_flight = attempt.phase in LIVE, attempt_id in self._inflight
        columns = {
            "settled_by": actor,
            "settle_reason": reason,
            **_pending(text, live, in_flight),
        }
        if live:
            done = self._settle(attempt_id, "failed", None, unknown=True, **columns)
        elif attempt.phase in ("fetching", "needs_review"):
            allowed = ("fetching", "needs_review")
            done = self._update(attempt_id, allowed, phase="failed", **columns)
        else:
            raise refusals.attempt_already_final(attempt_id, attempt.phase)
        if not done:
            message = "the attempt was settled by someone else meanwhile"
            raise refusals.attempt_settled_by_operator(attempt_id, message)
        self._note_steps(attempt_id, await self._remote_steps(attempt, text, live, in_flight))
        return self._load(attempt_id)

    def _left_behind(self, attempt: Attempt) -> bool:
        """Whether a finished attempt still has something on the cluster for an operator."""
        if attempt.phase in ("done", "failed") and attempt.error_code in LEFTOVER_CODES:
            return True
        sql = f"SELECT 1 FROM compute_attempts WHERE id = ? AND {UNFETCHED_FAILURE}"
        return self.db.one(sql, (attempt.id,)) is not None
