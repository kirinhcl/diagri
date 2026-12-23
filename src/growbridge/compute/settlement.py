"""A compute attempt's record and how it ends: the charge, the operator's settlement, and what is
stopped and deleted on the cluster.

``ComputeService`` inherits ``Settlement``; it reads the service's database, clock and backend.
"""

import json
from collections.abc import Sequence
from typing import Any

from growbridge.archive.db import Database
from growbridge.archive.models import Model
from growbridge.compute import refusals
from growbridge.compute.backend import (
    REMOTE_TERMINAL,
    ComputeBackend,
    JobNotListed,
    RemoteJob,
)
from growbridge.compute.errors import coded
from growbridge.compute.overview import LEFTOVER_CODES
from growbridge.compute.phases import LIVE, PHASE_STATE, Phase
from growbridge.workflow.states import TaskState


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


class Settlement:
    db: Database
    clock: Any
    backend: ComputeBackend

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

    async def _cancel_orphan(self, attempt: Attempt, job_id: str | None) -> None:
        """The attempt was cancelled while its submit was in flight: stop the late remote job."""
        try:
            if job_id is None:
                found = await self.backend.find_by_name(attempt.job_name)
                job_id = found.job_id if found else None
            if job_id is not None:
                await self.backend.cancel(job_id)
        except Exception as error:  # noqa: BLE001  keep the evidence on the cancelled attempt
            self._update(attempt.id, error=f"orphan remote job not cancelled: {error!r}",
                         **coded("orphan_not_cancelled"))  # fmt: skip
            return
        if job_id is not None:
            self._update(attempt.id, remote_job_id=job_id, error="late remote job cancelled",
                         **coded("late_cancelled"))  # fmt: skip

    async def _cancel_remote(self, attempt: Attempt) -> None:
        """Cancel the job, looked up by its name when its id is not known. A job that has ended or
        is not listed leaves nothing to cancel; any other doubt raises."""
        job_id = attempt.remote_job_id
        if job_id is None:
            found = await self.backend.find_by_name(attempt.job_name)
            if found is not None and found.state not in REMOTE_TERMINAL:
                await self.backend.cancel(found.job_id)
            return
        try:
            await self.backend.cancel(job_id)
        except Exception:
            if not await self._nothing_to_cancel(job_id):
                raise

    async def _nothing_to_cancel(self, job_id: str) -> bool:
        try:
            return (await self.backend.status(job_id)).state in REMOTE_TERMINAL
        except JobNotListed:
            return True
        except Exception:  # noqa: BLE001  not known: the cancel's own error is what is reported
            return False

    async def _remote_cleanup(self, attempt: Attempt, cancel: bool) -> bool:
        """Best effort: stop the job and remove its directory; what fails is written down.
        Returns whether nothing failed."""
        notes: list[str] = []
        columns: list[dict[str, str]] = []
        if cancel:
            try:
                await self._cancel_remote(attempt)
            except Exception as error:  # noqa: BLE001
                notes.append(f"remote cancel failed ({_describe(error)})")
                columns.append(coded("cancel_failed"))
        try:
            await self.backend.cleanup_by_name(attempt.job_name)
        except Exception as error:  # noqa: BLE001
            notes.append(f"cleanup failed ({_describe(error)})")
            columns.append(coded("cleanup_failed"))
        if notes:  # what needs an administrator wins over the code the attempt had
            self.db.execute(
                "UPDATE compute_attempts SET error = CASE WHEN error = '' THEN ?"
                " ELSE error || '; ' || ? END, error_code = ?, error_params = '{}' WHERE id = ?",
                ("; ".join(notes), "; ".join(notes), columns[0]["error_code"], attempt.id),
            )
        return not notes

    async def _clean_again(self, attempt: Attempt, actor: str, reason: str) -> Attempt:
        """Repeat only the remote steps of a finished attempt that left something behind: its
        phase, charge and checksums stay, and so do the first operator and reason."""
        if attempt.settled_by is None:
            self._update(attempt.id, settled_by=actor, settle_reason=reason)
        else:
            note = f"{attempt.error}; cleaned up again by an operator: {reason}"
            self._update(attempt.id, error=note)
        if await self._remote_cleanup(attempt, cancel=attempt.error_code == "cancel_failed"):
            self._update(attempt.id, **coded("settled_by_operator"))
        return self._load(attempt.id)

    async def settle_attempt(self, attempt_id: str, actor: str, reason: str) -> Attempt:
        """An operator ends an attempt nobody can recover (a job that is gone, a fetch that can
        never finish). A live attempt is charged its whole reservation, as its outcome is not
        known; one whose usage is already charged keeps that charge. Who and why are recorded.
        On a finished attempt whose cleanup or cancel failed, only those steps are repeated."""
        reason = reason.strip()
        if not reason:
            raise refusals.param_required("reason", "a reason is required")
        attempt = self._load(attempt_id)
        if attempt.phase in ("done", "failed") and attempt.error_code in LEFTOVER_CODES:
            return await self._clean_again(attempt, actor, reason)
        who = {"settled_by": actor, "settle_reason": reason}
        note = f"settled by an operator: {reason}"
        settled_code = coded("settled_by_operator")
        if attempt.phase in LIVE:
            done = self._settle(
                attempt_id,
                "failed",
                None,
                note,
                unknown=True,
                **who,
                **coded("settled_by_operator"),
            )
        elif attempt.phase in ("fetching", "needs_review"):
            done = self._update(
                attempt_id, ("fetching", "needs_review"), phase="failed", error=note, **who,
                **settled_code,
            )  # fmt: skip
        else:
            raise refusals.attempt_already_final(attempt_id, attempt.phase)
        if not done:
            message = "the attempt was settled by someone else meanwhile"
            raise refusals.attempt_settled_by_operator(attempt_id, message)
        await self._remote_cleanup(attempt, cancel=attempt.phase in LIVE)
        return self._load(attempt_id)
