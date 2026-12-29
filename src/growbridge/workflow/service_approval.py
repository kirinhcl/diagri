"""The approval steps of the workflow service: approving, revoking and checking an approval.

``WorkflowService`` inherits them; they read its store, clock, control, access rules and
design-check recorder, and commit through its ``_commit``.
"""

from growbridge.archive.ids import new_id
from growbridge.archive.models import Approval, RunSheet
from growbridge.planning.evidence_validity import past_review
from growbridge.ports import Actor, Denied
from growbridge.workflow import denials
from growbridge.workflow.access import guard_stage
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.states import StageState
from growbridge.workflow.store import Hook, Plan, StageRow

S = StageState


class ApprovalSteps:
    def approve(self, stage_id: str, actor: Actor, expected_digest: str | None = None) -> Approval:
        """Approve the stage's run sheet; when the caller names the digest it reviewed, only that
        sheet is approved."""
        now = self.clock.now()
        require_operator(actor, now, recent=True)
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is not S.PENDING_REVIEW:
            message = f"stage {stage_id} is {stage.state.value}; nothing to approve"
            raise denials.stage_not_awaiting_approval(stage, message)
        self._require_round_open(stage.round_id)
        sheet = self._sheet(stage)
        if expected_digest is not None and expected_digest != sheet.digest():
            raise denials.run_sheet_changed_since_review(stage_id, expected_digest, sheet.digest())
        found = self._approval_findings(sheet, stage_id, stage.round_id)  # blocking: refused
        approval = self._approval_for(sheet, actor, now)
        with self.db.transaction():
            self._require_round_open(stage.round_id)  # again, in one step with the write
            self.store.void_approvals(stage_id, now)
            self._add_approval_checked(approval, sheet, found)
            self.store.update_stage(stage, recovery_number=approval.recovery_number)
        return approval

    def _approval_for(self, sheet: RunSheet, actor: Actor, now: float) -> Approval:
        control = self.control_for(sheet.device_id)
        return Approval(
            id=new_id("approval"),
            run_sheet_id=sheet.id,
            run_sheet_version=sheet.version,
            run_sheet_digest=sheet.digest(),
            project_id=sheet.project_id,
            experiment_id=sheet.experiment_id,
            stage_id=sheet.stage_id,
            device_id=sheet.device_id,
            capability_version=control.capabilities().version,
            recovery_number=control.recovery_number(),
            operator=actor.id,
            approved_at=now,
        )

    def revoke_approval(self, stage_id: str, actor: Actor) -> None:
        """Revoking stops a stage that has not started. A running stage goes through stop_stage,
        which has to hand over its write rights first."""
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is not S.PENDING_REVIEW:
            message = f"stage {stage_id} is {stage.state.value}; stop it instead"
            raise denials.stage_not_awaiting_approval(stage, message)
        plan = Plan(
            S.STOPPED, "revoke_approval", round_effect="stopped", extra=self._voider(stage_id)
        )
        self._commit(stage, plan, None, {})

    def _voider(self, stage_id: str) -> Hook:
        return lambda _row: self.store.void_approvals(stage_id, self.clock.now())

    def _approval_problem(
        self, approval: Approval, stage: StageRow, sheet: RunSheet
    ) -> Denied | None:
        """Why the approval no longer fits this stage; None when it still does."""
        control = self.control_for(stage.device_id)
        capability = control.capabilities().version
        changed, other = denials.approval_run_sheet_changed, denials.approval_other_target
        checks = (
            (approval.run_sheet_digest != sheet.digest(), changed, "run sheet content changed"),
            (approval.run_sheet_version != sheet.version, changed, "run sheet version changed"),
            (approval.stage_id != stage.stage_id, other, "approved for another stage"),
            (
                approval.experiment_id != stage.experiment_id,
                other,
                "approved for another experiment",
            ),
            (approval.device_id != sheet.device_id, other, "approved for another device"),
            (
                approval.capability_version != capability,
                denials.capabilities_changed,
                "device capabilities changed",
            ),
            (
                approval.recovery_number != control.recovery_number(),
                denials.approval_recovery_changed,
                "recovery number changed",
            ),
        )
        return next(
            (make(stage.stage_id, message) for broken, make, message in checks if broken), None
        )

    def current_approval(self, stage_id: str) -> Approval | None:
        """The stage's valid approval when ``start`` would still accept it (same check, no writes);
        None when there is none or it no longer fits the stage, run sheet or device."""
        stage = self.store.stage(stage_id)
        approval = self.store.valid_approval(stage_id)
        if approval is None or self._approval_problem(approval, stage, self._sheet(stage)):
            return None
        return approval

    def renewable_approval(self, stage_id: str) -> Approval | None:
        """The stage's last approval when only the device capabilities changed since it was given:
        a started stage (paused or manual) may then go on with the same run sheet once an operator
        confirms a new approval of it (design 2026-12-01-renew-approval). None otherwise."""
        stage = self.store.stage(stage_id)
        approvals = self.store.approvals(stage_id)
        if stage.state not in (S.PAUSED, S.MANUAL) or not approvals:
            return None
        control = self.control_for(stage.device_id)
        last, sheet = approvals[-1], self._sheet(stage)
        same_sheet = (
            (last.run_sheet_digest, last.run_sheet_version) == (sheet.digest(), sheet.version)
            and (last.stage_id, last.experiment_id) == (stage.stage_id, stage.experiment_id)
            and last.device_id == sheet.device_id
            and last.recovery_number == control.recovery_number()
        )
        if not same_sheet or last.capability_version == control.capabilities().version:
            return None
        found = past_review(self._findings(sheet, stage.round_id))  # as its review counts them
        return None if any(finding.blocking for finding in found) else last

    def _check_approval(self, stage: StageRow, sheet: RunSheet) -> None:
        approval = self.store.valid_approval(stage.stage_id)
        if approval is None:
            raise denials.approval_none_valid(stage.stage_id)
        problem = self._approval_problem(approval, stage, sheet)
        if problem:
            with self.db.transaction():
                self.store.void_approvals(stage.stage_id, self.clock.now())
            raise problem
