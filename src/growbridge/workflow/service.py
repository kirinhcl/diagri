"""Workflow service: the only owner of round and stage state (architecture doc §5.2, §7.7, App. B).

Every stage change is a ``Plan``: which state to enter, which write rights to hand over first,
which to grant afterwards, and what else to record. ``_apply`` awaits the hand-overs, re-reads
the stage, issues the new rights and then saves state, history and follow-up records in one
transaction. Nothing is awaited inside a transaction; a stale revision raises ``Denied("state")``.
"""

import logging
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from typing import Any, Literal, NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.ids import new_id
from growbridge.archive.models import (
    Approval,
    ResearchProtocol,
    RightKind,
    RunSheet,
)
from growbridge.planning.evidence_validity import past_review
from growbridge.planning.measurement_tasks import check_measurement_tasks
from growbridge.planning.treatment import check_treatment
from growbridge.planning.validate import safety_contradictions
from growbridge.planning.writes import has_automatic_irrigation, needs_device_writes
from growbridge.ports import (
    Actor,
    ControlPort,
    Denied,
    Difference,
    Finding,
    IdleRuntime,
    StageEvent,
    StageEventKind,
    StageRuntime,
)
from growbridge.vocab import Catalog, merged_catalog, packaged_catalog
from growbridge.vocab.checks import check_protocol
from growbridge.vocab.curie import taxon_problems
from growbridge.vocab.desk import CatalogDesk
from growbridge.vocab.proposals import CatalogProposals
from growbridge.workflow import denials, device_test_denials
from growbridge.workflow.access import Access, guard_project, guard_round, guard_sheet, guard_stage
from growbridge.workflow.auto_resume import (
    PUMP_OFF_CLEARED,
    Cleared,
    auto_resume_reason,
    pause_cause,
    pause_gap_seconds,
)
from growbridge.workflow.design_checks import DesignCheckRecorder, DesignCheckStore
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.permissions import require_kind, require_operator
from growbridge.workflow.recovery import StageRecovery
from growbridge.workflow.states import ROUND_TERMINAL, STAGE_TERMINAL, RoundState, StageState
from growbridge.workflow.store import (
    DuplicateEvent,
    Grant,
    Hook,
    Plan,
    RoundRow,
    StageRow,
    WorkflowStore,
    care_if_missing,
    end_actions_plan,
    expiry_plan,
    held,
    pause_plan,
    recovery_plan,
    right_scope,
)

S = StageState
K = StageEventKind


class Renewal(NamedTuple):
    """An approval outdated only by the device capabilities, and its renewal of the same sheet."""

    old: Approval
    new: Approval
    by: Actor  # the operator who confirmed it


def _renewed(renewal: Renewal | None) -> dict[str, Any]:
    """The transition detail naming a renewed approval's capability versions; empty without."""
    if renewal is None:
        return {}
    versions = {"from": renewal.old.capability_version, "to": renewal.new.capability_version}
    return {"renewed_approval": versions}


def _chain(*hooks: Hook | None) -> Hook | None:
    """One transition hook running the given ones in order; None when there are none."""
    present = [hook for hook in hooks if hook is not None]
    if not present:
        return None

    def run(row: StageRow) -> None:
        for hook in present:
            hook(row)

    return run


DESIGNERS = ("operator", "workflow")
DRAFTERS = ("operator", "workflow", "model")
MODEL_DRAFTER = "planner"  # the one model role that files run sheets (``agents/roles.py``)
PAUSE_KINDS = frozenset(
    {
        K.DISCONNECT_AFFECTS,
        K.READINGS_STALE,
        K.EXTERNAL_CHANGE,
        K.CLOCK_ANOMALY,
        K.RESULT_UNKNOWN,
        K.ALERT_PAUSE,
        K.RULE_PAUSE,
    }
)
UNCONFIRMED_KINDS = frozenset({K.PUMP_OFF_UNCONFIRMED, K.TRANSPORT_UNCONFIRMED})
AUTO_RESUME_ID = "auto-resume"  # the `by` of a resume the system made itself
log = logging.getLogger(__name__)
Choice = Literal["redo", "next", "verify", "abort"]


class WorkflowService(StageRecovery, DesignCheckRecorder):
    """Implements ``ports.StagePort``. The recovery check is in ``workflow/recovery.py``."""

    def __init__(
        self,
        db: Database,
        clock: Clock,
        control: ControlPort,
        validate: Callable[[RunSheet], Sequence[Finding]] | None = None,
        on_intervention: Callable[[dict], None] | None = None,
        check_treatments: bool = True,
        catalog: Catalog | None = None,
    ):
        self.db = db
        self.clock = clock
        self.control = control
        self.validate = validate
        # whether a sheet is checked against its round's protocol (it must apply the round's
        # treatment; a missing measurement task is a hint); off only in tests whose fixture
        # sheets ignore the fixture protocol's treatments
        self.check_treatments = check_treatments
        self.on_intervention = on_intervention  # hands each recorded intervention on, once saved
        self.store = WorkflowStore(db)
        self.checks = DesignCheckStore(db)  # which rulebook checked each design (append-only)
        self.base_catalog = catalog or packaged_catalog()
        self.catalog_proposals = CatalogProposals(db, clock)
        merge = merged_catalog(self.base_catalog, self.catalog_proposals.confirmed_entries())
        for conflict in merge.conflicts:
            used = (
                "the local definition stays in effect"
                if conflict.clash != "invalid"
                else "the local entry is left out of the catalog"
            )
            logging.getLogger(__name__).warning(
                "confirmed catalog entry %s: %s clash, %s (local digest %s, packaged digest %s)%s",
                conflict.variable_id,
                conflict.clash,
                used,
                conflict.local_digest,
                conflict.packaged_digest or "none",
                f": {conflict.detail}" if conflict.detail else "",
            )
        self.catalog = merge.catalog  # replaced whole when an entry is confirmed
        # The desk installs a confirmed entry's catalog by rebinding self.catalog. Confirms run on
        # the event loop (the workbench routes are async); never call one from a worker thread, or
        # a reader on the loop could see the catalog change in the middle of its work.
        self.catalog_desk = CatalogDesk(
            self.catalog_proposals, self.base_catalog, lambda c: setattr(self, "catalog", c)
        )
        self.access: Access | None = None  # multi-user rules; set once at assembly
        self.idle_care: IdleCare | None = None  # idle levels with no current stage; at assembly
        self.device_tests: Any = None  # DeviceTests (multi-user), set at assembly when built
        self.hand_control: Any = None  # HandControl (multi-user), set at assembly when built
        self._unsent: list[dict] = []  # saved in a transaction, not yet handed on

    # --- design --------------------------------------------------------------------------------

    def create_project(self, name: str, actor: Actor) -> str:
        require_kind(actor, DESIGNERS)
        if not name.strip():
            raise denials.project_name_required()
        project_id = new_id("project")
        owner = actor.id if actor.kind == "operator" else None
        self.store.add_project(project_id, name, self.clock.now(), owner)
        return project_id

    def save_protocol(self, protocol: ResearchProtocol, actor: Actor) -> ResearchProtocol:
        require_kind(actor, DESIGNERS)
        if not self.store.has_project(protocol.project_id):
            message = f"unknown project {protocol.project_id}"
            raise denials.record_not_found("project", protocol.project_id, message)
        # a project the caller may not see answers exactly as one that does not exist
        unknown = denials.record_not_found(
            "project", protocol.project_id, f"unknown project {protocol.project_id}"
        )
        guard_project(self.access, actor, protocol.project_id, lambda: unknown)
        saved = self.store.protocol(protocol.id, protocol.version)
        if saved is None:
            before = self.store.protocol_variables_before(protocol.id, protocol.version)
            problems = check_protocol(protocol, self.catalog, before)
            if problems:
                raise denials.protocol_variables_invalid(protocol.id, protocol.version, problems)
            if problems := taxon_problems(protocol.crop_taxon, protocol.cultivar):
                raise denials.protocol_crop_taxon_invalid(protocol.id, protocol.version, problems)
            self._put_protocol_checked(protocol)
            return protocol
        if saved.digest() != protocol.digest():
            raise denials.protocol_version_exists(protocol.id, protocol.version)
        return saved

    def create_round(self, project_id: str, protocol_id: str, actor: Actor) -> str:
        require_kind(actor, DESIGNERS)
        guard_project(
            self.access, actor, project_id, lambda: denials.unknown("project", project_id)
        )
        protocol = self.store.latest_protocol(protocol_id, project_id)
        if protocol is None:
            raise denials.protocol_not_found(protocol_id, project_id)
        round_id = new_id("round")
        row = RoundRow(
            id=round_id,
            project_id=project_id,
            protocol_id=protocol.id,
            protocol_version=protocol.version,
            state=RoundState.DESIGNING,
        )
        self.store.add_round(row, self.clock.now())
        return round_id

    def submit_run_sheet(
        self, round_id: str, run_sheet: RunSheet, actor: Actor
    ) -> tuple[Finding, ...]:
        require_kind(actor, DRAFTERS)
        if actor.kind == "model" and actor.id != MODEL_DRAFTER:
            raise denials.drafter_only(MODEL_DRAFTER)
        rnd = self.store.round(round_id)
        guard_round(self.access, actor, self.store, round_id)
        if rnd.state not in (RoundState.DESIGNING, RoundState.STAGE_REVIEW) or rnd.awaiting_choice:
            raise denials.round_not_accepting_run_sheets(rnd)
        owner = (run_sheet.project_id, run_sheet.protocol_id, run_sheet.protocol_version)
        if owner != (rnd.project_id, rnd.protocol_id, rnd.protocol_version):
            kind = "project" if run_sheet.project_id != rnd.project_id else "protocol"
            message = "run sheet does not belong to this round's project and protocol"
            raise denials.run_sheet_mismatch(run_sheet.id, kind, message)
        self._check_experiment_owner(run_sheet)
        findings = self._findings(run_sheet, round_id)
        if any(finding.blocking for finding in findings):
            return findings
        stage = self.store.find_stage(run_sheet.stage_id)
        with self.db.transaction():  # the lock check and the stage insert are one step
            guard_sheet(self.access, run_sheet.project_id, run_sheet.device_id)
            if stage is None:
                self._add_stage(rnd, run_sheet)
            else:
                self._replace_run_sheet(rnd, stage, run_sheet)
            if rnd.state is RoundState.DESIGNING:
                self.store.update_round(round_id, state=RoundState.STAGE_REVIEW)
            self._record_check("run_sheet_submitted", run_sheet, findings)
        return findings

    def _check_experiment_owner(self, sheet: RunSheet) -> None:
        """An experiment id belongs to one project; its data is scoped by that ownership."""
        for stage in self.store.stages_in(S):
            if stage.experiment_id == sheet.experiment_id and stage.project_id != sheet.project_id:
                raise denials.not_this_project(sheet.project_id, sheet.experiment_id)

    def _findings(self, run_sheet: RunSheet, round_id: str) -> tuple[Finding, ...]:
        """The program checks, whether the sheet applies the treatment of ``round_id``, and
        whether it has a measurement task for the protocol's hand-measured variables (a hint)."""
        own = tuple(self.validate(run_sheet)) if self.validate else ()
        if not self.check_treatments:
            return own
        rnd = self.store.round(round_id)  # the round's protocol, whatever the sheet names
        protocol = self.store.protocol(rnd.protocol_id, rnd.protocol_version)
        if protocol is None:  # a round is only created for a saved protocol
            message = f"protocol {rnd.protocol_id} is not saved"
            raise denials.record_not_found("protocol", rnd.protocol_id, message)
        number = self.store.round_number(round_id)
        measured = check_measurement_tasks(run_sheet, protocol, self.catalog)
        return (*own, *check_treatment(run_sheet, protocol, number, self.catalog), *measured)

    def _add_stage(self, rnd: RoundRow, sheet: RunSheet) -> None:
        if self.store.run_sheet_digest(sheet.id, sheet.version) is not None:
            raise denials.run_sheet_version_in_use(sheet.id, sheet.version)
        now = self.clock.now()
        self.store.put_run_sheet(sheet, rnd.id, now)
        self.store.add_stage(
            StageRow(
                stage_id=sheet.stage_id,
                round_id=rnd.id,
                project_id=sheet.project_id,
                experiment_id=sheet.experiment_id,
                device_id=sheet.device_id,
                run_sheet_id=sheet.id,
                run_sheet_version=sheet.version,
                state=S.PENDING_REVIEW,
                state_at=now,
                recovery_number=self.control.recovery_number(),
            )
        )

    def _replace_run_sheet(self, rnd: RoundRow, stage: StageRow, sheet: RunSheet) -> None:
        """A new version while waiting for review voids the approval of the old one (App. B)."""
        if stage.round_id != rnd.id:  # another round's stage: say nothing about it
            raise denials.stage_id_in_use(stage.stage_id)
        if stage.state is not S.PENDING_REVIEW:
            raise denials.run_sheet_needs_switch(stage)
        bound = (stage.project_id, stage.experiment_id, stage.device_id)
        if (sheet.project_id, sheet.experiment_id, sheet.device_id) != bound:
            # rights follow the sheet's device while checks read the stage row: keep them equal
            raise denials.run_sheet_rebinds_stage(stage.stage_id)
        current = self._sheet(stage)
        if sheet.version == current.version:
            if sheet.digest() != current.digest():
                raise denials.run_sheet_version_conflict(sheet.id, sheet.version)
            return
        if sheet.version < current.version:
            message = f"run sheet v{sheet.version} is older than v{current.version}"
            raise denials.run_sheet_too_old(sheet.id, sheet.version, current.version, message)
        if self.store.run_sheet_digest(sheet.id, sheet.version) is not None:
            raise denials.run_sheet_version_in_use(sheet.id, sheet.version)
        now = self.clock.now()
        self.store.put_run_sheet(sheet, rnd.id, now)
        self.store.void_approvals(stage.stage_id, now)
        self.store.update_stage(stage, run_sheet_id=sheet.id, run_sheet_version=sheet.version)

    def revalidate(self, stage_id: str) -> tuple[Finding, ...]:
        """Re-check a stage waiting for review; an approval that no longer fits is voided."""
        stage = self.store.stage(stage_id)
        if stage.state is not S.PENDING_REVIEW:
            message = f"stage {stage_id} is {stage.state.value}"
            raise denials.stage_not_awaiting_approval(stage, message)
        sheet = self._sheet(stage)
        findings = self._findings(sheet, stage.round_id)
        approval = self.store.valid_approval(stage_id)
        broken = any(finding.blocking for finding in findings)
        if approval is not None and (broken or self._approval_problem(approval, stage, sheet)):
            self.store.void_approvals(stage_id, self.clock.now())
        return findings

    # --- approval ------------------------------------------------------------------------------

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
        sheet = self._sheet(stage)
        if expected_digest is not None and expected_digest != sheet.digest():
            raise denials.run_sheet_changed_since_review(stage_id, expected_digest, sheet.digest())
        found = self._approval_findings(sheet, stage_id, stage.round_id)  # blocking: refused
        approval = self._approval_for(sheet, actor, now)
        with self.db.transaction():
            self.store.void_approvals(stage_id, now)
            self._add_approval_checked(approval, sheet, found)
            self.store.update_stage(stage, recovery_number=approval.recovery_number)
        return approval

    def _approval_for(self, sheet: RunSheet, actor: Actor, now: float) -> Approval:
        return Approval(
            id=new_id("approval"),
            run_sheet_id=sheet.id,
            run_sheet_version=sheet.version,
            run_sheet_digest=sheet.digest(),
            project_id=sheet.project_id,
            experiment_id=sheet.experiment_id,
            stage_id=sheet.stage_id,
            device_id=sheet.device_id,
            capability_version=self.control.capabilities().version,
            recovery_number=self.control.recovery_number(),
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
        capability = self.control.capabilities().version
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
                approval.recovery_number != self.control.recovery_number(),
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
        last, sheet = approvals[-1], self._sheet(stage)
        same_sheet = (
            (last.run_sheet_digest, last.run_sheet_version) == (sheet.digest(), sheet.version)
            and (last.stage_id, last.experiment_id) == (stage.stage_id, stage.experiment_id)
            and last.device_id == sheet.device_id
            and last.recovery_number == self.control.recovery_number()
        )
        if not same_sheet or last.capability_version == self.control.capabilities().version:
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

    # --- stage control -------------------------------------------------------------------------

    async def start_stage(self, stage_id: str, actor: Actor) -> StageRuntime:
        if actor.kind != "workflow":
            require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is S.RUNNING:
            return self._runtime(stage)
        if stage.state is not S.PENDING_REVIEW:
            raise denials.stage_not_startable(stage)
        sheet = self._sheet(stage)
        self._check_approval(stage, sheet)
        self._check_startable(stage, sheet)
        holders = self.store.other_care_holders(stage.device_id, stage_id)
        plan = Plan(
            S.RUNNING,
            "start",
            updates={"started_at": self.clock.now(), "right_number": None},
            handover=held(
                stage.care_right, *(holder.care_right for holder in holders), self._idle_right()
            ),
            grants=(Grant(RightKind.STAGE, "right_number"), Grant(RightKind.CARE, "care_right")),
            reason="next stage starts",
            round_effect="started",
            extra=lambda _row: self._release_care(holders),
        )
        with self.idle_care.held_back() if self.idle_care else nullcontext():
            return self._runtime(await self._apply_once(stage, plan, S.RUNNING))

    def _check_controls(self, sheet: RunSheet) -> None:
        if needs_device_writes(sheet) and not self.control.controls_enabled():
            raise denials.controls_disabled()
        if has_automatic_irrigation(sheet) and not self.control.auto_irrigation_enabled():
            raise denials.auto_irrigation_disabled()

    def _check_startable(self, stage: StageRow, sheet: RunSheet) -> None:
        self._check_controls(sheet)
        busy = self.device_tests and self.device_tests.open_test(stage.device_id)
        if busy:
            raise device_test_denials.unsettled(busy.greenhouse_id, busy.test_id)
        if self.hand_control is not None:
            self.hand_control.check_free(stage.device_id)
        if conflicts := self.control.safety_conflicts(sheet):
            raise denials.safety_conflict(stage.stage_id, conflicts)
        # the safety configuration in force may be newer than the sheet's review (spec 7.5)
        if found := safety_contradictions(sheet, self.control.safety()):
            raise denials.safety_conflict(stage.stage_id, [f.message for f in found])
        if self.control.interlocked():
            raise denials.pump_unconfirmed(stage.device_id)
        if other := self.store.live_stage_on(stage.device_id, stage.stage_id):
            raise denials.device_busy(stage, other)

    async def _check_returnable(
        self, stage: StageRow, sheet: RunSheet, actor: Actor | None, renew: bool = False
    ) -> Renewal | None:
        """What a stage needs before it returns to running (resume_stage, auto_resume_stage,
        handback): a valid approval, device control where the run sheet needs it, a clear pump
        interlock and no unsettled actions, checked in that order. An approval that only the
        device capabilities outdated is renewed when the operator asked (``renew``, with a recent
        re-authentication); the automatic path never asks, so it is refused like a plain resume.
        The transition records the renewal returned here, so a refusal before it leaves none."""
        renewal = None
        old = self.renewable_approval(stage.stage_id)
        if old is None:
            self._check_approval(stage, sheet)
        elif renew and actor is not None:
            now = self.clock.now()
            require_operator(actor, now, recent=True)
            renewal = Renewal(old, self._approval_for(sheet, actor, now), actor)
        else:
            with self.db.transaction():
                self.store.void_approvals(stage.stage_id, self.clock.now())
            message = "device capabilities changed; the run sheet can be renewed"
            raise denials.capabilities_changed(stage.stage_id, message, renewable=True)
        self._check_controls(sheet)
        if self.control.interlocked():
            raise denials.pump_unconfirmed(stage.device_id)
        if unsettled := await self.control.reconcile_unsettled():
            raise denials.unsettled_actions(stage.stage_id, len(unsettled))
        return renewal

    def _renewing(self, stage: StageRow, renewal: Renewal | None) -> Hook | None:
        """A renewal's record: the old approvals voided, the new one in, an intervention noted."""
        if renewal is None:
            return None

        def record(_row: StageRow) -> None:
            self.store.void_approvals(renewal.new.stage_id, renewal.new.approved_at)
            self.store.add_approval(renewal.new)

        noted = self._intervention(stage, "approval_renewed", renewal.by, _renewed(renewal))
        return _chain(record, noted)

    def _release_care(self, holders: tuple[StageRow, ...]) -> None:
        for holder in holders:
            self.store.update_stage(self.store.stage(holder.stage_id), care_right=None)

    async def pause_stage(self, stage_id: str, actor: Actor, reason: str) -> StageRuntime:
        require_kind(actor, ("operator", "observer"))
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage, emergency=True)
        if stage.state is S.PAUSED:
            return self._runtime(stage)
        if stage.state is not S.RUNNING:
            raise denials.stage_not_pausable(stage)
        plan = Plan(
            S.PAUSED,
            "pause",
            updates={"right_number": None, "paused_at": self.clock.now()},
            handover=held(stage.right_number),
            reason=reason,
            detail={"by": actor.id},
        )
        return self._runtime(await self._apply(stage, plan))

    async def resume_stage(
        self, stage_id: str, actor: Actor, renew_approval: bool = False
    ) -> StageRuntime:
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is S.RUNNING:
            return self._runtime(stage)
        return await self._resume(stage, actor, "resume", {"by": actor.id}, renew=renew_approval)

    def auto_resume_reason_for(self, stage_id: str) -> str | None:
        """The reason the latest pause may end by itself; None when a pause signal was dropped
        since the stage stopped running (it arrived while the stage could not act on it)."""
        return self._outage_reason(stage_id, auto_resume_reason)

    def pause_cause_for(self, stage_id: str) -> str | None:
        """The outage that caused the latest pause, also once it reached its longest wait; the
        operator's resume and a restart's recovery may then put back what it changed."""
        return self._outage_reason(stage_id, pause_cause)

    def _outage_reason(
        self, stage_id: str, read: Callable[[Sequence[dict], Cleared], str | None]
    ) -> str | None:
        history = self.store.history(stage_id)
        reason = read(history, self.pump_off_cleared)  # the evidence is looked at again
        if reason is None:
            return None
        left = next((r["at"] for r in reversed(history) if r["from"] == "running"), None)
        if left is None:
            return reason
        kinds = {kind.value for kind in PAUSE_KINDS}
        if reason == PUMP_OFF_CLEARED:  # its run's unknown result, dropped in recovery, was
            kinds.discard(K.RESULT_UNKNOWN.value)  # settled before the exit: none was left
            exits = [row["at"] for row in history if row["event"] == "recovery_exit"]
            left_recovery = exits[-1] if exits else left
            if self.store.dropped_events_since(stage_id, {K.RESULT_UNKNOWN.value}, left_recovery):
                return None
        if self.store.dropped_events_since(stage_id, kinds, left):
            return None
        return reason

    async def auto_resume_stage(self, stage_id: str, window_seconds: float) -> StageRuntime:
        """The system ends a pause an outage, stale readings or a restart caused, once the
        device is reachable again; any other pause is refused. Differences to the run sheet are
        put back and recorded as an outage_realign intervention without an operator."""
        stage = self.store.stage(stage_id)
        history = self.store.history(stage_id)
        reason = self.auto_resume_reason_for(stage_id) if stage.state is S.PAUSED else None
        if reason is None:
            raise denials.not_auto_resumable(stage_id)
        detail: dict[str, Any] = {
            "by": AUTO_RESUME_ID,
            "reason": reason,
            "window_seconds": window_seconds,
        }
        if (gap := pause_gap_seconds(history)) is not None:
            detail["gap_seconds"] = gap
        detail |= self.pump_off_evidence(stage_id)  # what a read-back-only pause resumed on
        return await self._resume(stage, None, "auto_resume", detail, reason)

    async def _resume(
        self,
        stage: StageRow,
        by: Actor | None,
        event: str,
        detail: dict[str, Any],
        auto_reason: str | None = None,
        renew: bool = False,
    ) -> StageRuntime:
        """Paused to running, for resume_stage (by an operator) and auto_resume_stage (by=None).
        After an outage-type pause the device is put back to the run sheet and the difference
        recorded; after any other pause a difference refuses. ``renew``: the operator renews an
        approval only the device capabilities outdated."""
        if stage.state is not S.PAUSED:
            raise denials.stage_not_resumable(stage)
        sheet = self._sheet(stage)
        renewal = await self._check_returnable(stage, sheet, by, renew)
        diffs = await self.control.differences(sheet.expected_levels(self.clock.now()))
        if auto_reason is None:
            auto_reason = self.pause_cause_for(stage.stage_id)
        if diffs and auto_reason is None:
            raise denials.device_differs_from_run_sheet(stage.stage_id, diffs)
        listed = [diff.model_dump(mode="json") for diff in diffs]
        kind = "realigned" if by is not None else "outage_realign"
        plan = Plan(
            S.RUNNING,
            event,
            updates={"paused_at": None},
            grants=(Grant(RightKind.STAGE, "right_number"), *care_if_missing(stage)),
            detail={**detail, "differences": listed, **_renewed(renewal)},
            extra=_chain(
                self._intervention(stage, kind, by, {"differences": listed}) if diffs else None,
                self._renewing(stage, renewal),
            ),
        )
        return self._runtime(await self._apply(stage, plan))

    async def stop_stage(self, stage_id: str, actor: Actor) -> StageRuntime:
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage, emergency=True)
        if stage.state in STAGE_TERMINAL:
            raise denials.stage_already_ended(stage)
        plan = Plan(
            S.STOPPED,
            "stop",
            updates={"right_number": None, "manual_right": None, "prior_state": None},
            handover=held(stage.right_number, stage.manual_right),
            reason="stopped by operator",
            detail={"by": actor.id},
            round_effect="stopped",
        )
        row = await self._apply(stage, plan)
        await self.restore_care()
        return self._runtime(self.store.stage(row.stage_id))

    async def takeover(self, stage_id: str, actor: Actor) -> StageRuntime:
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is S.MANUAL:
            return self._runtime(stage)
        if stage.state not in (S.RUNNING, S.PAUSED):
            raise denials.stage_not_takeoverable(stage)
        await self.control.reconcile_unsettled()  # settle what can be settled before manual writes
        plan = Plan(
            S.MANUAL,
            "takeover",
            updates={"right_number": None, "care_right": None, "manual_operator": actor.id},
            handover=held(stage.right_number, stage.care_right),
            grants=(Grant(RightKind.MANUAL, "manual_right", actor.id),),
            reason="operator takeover",
            detail={"by": actor.id},
            extra=self._intervention(stage, "takeover", actor, {}),
        )
        return self._runtime(await self._apply(stage, plan))

    async def handback(
        self,
        stage_id: str,
        actor: Actor,
        accept_as_intervention: bool,
        renew_approval: bool = False,
    ) -> tuple[StageRuntime, tuple[Difference, ...]]:
        """Return a manual stage to automation; the differences to the run sheet's target at
        this moment are listed, and recorded as an intervention when the operator accepts them.
        It makes resume_stage's checks first; a refusal leaves the stage manual, where the
        operator can still stop it."""
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is not S.MANUAL or stage.manual_right is None:
            raise denials.stage_not_in_manual(stage)
        sheet = self._sheet(stage)
        renewal = await self._check_returnable(stage, sheet, actor, renew_approval)
        # read first: if the device cannot be read the stage keeps its manual right
        diffs = await self.control.differences(sheet.expected_levels(self.clock.now()))
        self._require_unchanged(stage)  # stopped meanwhile: handing over would end irrigation
        await self.control.handover(stage.manual_right, "handback")
        detail = {"differences": [diff.model_dump(mode="json") for diff in diffs]}
        record = self._intervention(stage, "accepted", actor, detail)
        accepted_by = {"accepted": accept_as_intervention, "by": actor.id}
        plan = Plan(
            S.RUNNING,
            "handback",
            updates={"manual_right": None, "manual_operator": None, "paused_at": None},
            grants=(Grant(RightKind.STAGE, "right_number"), Grant(RightKind.CARE, "care_right")),
            detail={**detail, **accepted_by, **_renewed(renewal)},
            extra=_chain(
                record if accept_as_intervention and diffs else None, self._renewing(stage, renewal)
            ),
        )
        return self._runtime(await self._apply(stage, plan)), diffs

    def _intervention(
        self, stage: StageRow, kind: str, actor: Actor | None, detail: dict[str, Any]
    ) -> Hook:
        operator = actor.id if actor is not None else None

        def record(_row: StageRow) -> None:
            args = (stage.experiment_id, stage.stage_id, self.clock.now(), kind, operator)
            self.store.add_intervention(*args, detail)
            names = ("experiment_id", "stage_id", "at", "kind", "operator")
            self._unsent.append({**dict(zip(names, args, strict=True)), "detail": detail})

        return record

    def record_intervention(self, stage_id: str, kind: str, detail: dict[str, Any]) -> None:
        """A system intervention (no operator), e.g. the pump watchdog's; handed on after commit."""
        with self.db.transaction():
            stage = self.store.stage(stage_id)
            args = (stage.experiment_id, stage_id, self.clock.now(), kind, None)
            self.store.add_intervention(*args, detail)
            names = ("experiment_id", "stage_id", "at", "kind", "operator")
            self._unsent.append({**dict(zip(names, args, strict=True)), "detail": detail})
        self._hand_on_interventions()

    def _hand_on_interventions(self) -> None:
        """After the commit: a failing receiver is logged and never undoes the transition."""
        sent, self._unsent = self._unsent, []
        if self.on_intervention is None:
            return
        for item in sent:
            try:
                self.on_intervention(item)
            except Exception:
                log.exception("intervention %s could not be handed on", item["kind"])

    async def switch_run_sheet(
        self, stage_id: str, run_sheet: RunSheet, actor: Actor
    ) -> StageRuntime:
        """Operator approval of a new version of a live stage's run sheet (App. B, 执行中)."""
        now = self.clock.now()
        require_operator(actor, now, recent=True)
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state not in (S.RUNNING, S.PAUSED):
            raise denials.stage_not_switchable(stage)
        self._check_switch(stage, run_sheet)
        approval = self._approval_for(run_sheet, actor, now)

        def record(_row: StageRow) -> None:
            self.store.put_run_sheet(run_sheet, stage.round_id, now)
            self.store.void_approvals(stage_id, now)
            self.store.add_approval(approval)

        stage_right = (Grant(RightKind.STAGE, "right_number"),) if stage.state is S.RUNNING else ()
        plan = Plan(
            stage.state,
            "switch_run_sheet",
            updates={
                "run_sheet_id": run_sheet.id,
                "run_sheet_version": run_sheet.version,
                "right_number": None,
                "care_right": None,
            },
            handover=held(stage.right_number, stage.care_right),
            grants=(*stage_right, Grant(RightKind.CARE, "care_right")),
            reason="run sheet switched",
            detail={"version": run_sheet.version, "digest": run_sheet.digest(), "by": actor.id},
            sheet=run_sheet,
            extra=record,
        )
        return self._runtime(await self._apply(stage, plan))

    def _check_switch(self, stage: StageRow, sheet: RunSheet) -> None:
        owner = (sheet.stage_id, sheet.experiment_id, sheet.project_id, sheet.device_id)
        if owner != (stage.stage_id, stage.experiment_id, stage.project_id, stage.device_id):
            kind = "device" if sheet.device_id != stage.device_id else "stage"
            message = "the new run sheet belongs to another stage or device"
            raise denials.run_sheet_mismatch(sheet.id, kind, message)
        rnd = self.store.round(stage.round_id)
        if (sheet.protocol_id, sheet.protocol_version) != (rnd.protocol_id, rnd.protocol_version):
            message = "the new run sheet belongs to another protocol than the round"
            raise denials.run_sheet_mismatch(sheet.id, "protocol", message)
        if sheet.version <= stage.run_sheet_version:
            message = "the new run sheet needs a higher version"
            current = stage.run_sheet_version
            raise denials.run_sheet_too_old(sheet.id, sheet.version, current, message)
        if self.store.run_sheet_digest(sheet.id, sheet.version) is not None:
            raise denials.run_sheet_version_in_use(sheet.id, sheet.version)
        if stage.recovery_number != self.control.recovery_number():
            message = "recovery number changed; the stage needs review"
            raise denials.approval_recovery_changed(stage.stage_id, message)
        blocking = [f for f in self._findings(sheet, stage.round_id) if f.blocking]
        if blocking:
            message = "the new run sheet has blocking findings"
            raise denials.approval_blocking_findings(stage.stage_id, message, len(blocking))
        if conflicts := self.control.safety_conflicts(sheet):
            raise denials.safety_conflict(stage.stage_id, conflicts)

    # --- events from the executor and the observer ---------------------------------------------

    def active_stage(self, include_released: bool = False) -> StageRuntime | None:
        row = self.store.active(include_released)
        return None if row is None else self._runtime(row)

    def idle_runtime(self) -> IdleRuntime | None:
        return None if self.idle_care is None else self.idle_care.runtime()

    def _idle_right(self) -> int | None:
        return None if self.idle_care is None else self.idle_care.right

    async def report(self, event: StageEvent) -> None:
        stage = self.store.find_stage(event.stage_id)
        if stage is None or self.store.event_seen(event.event_id):
            return
        plan = self._plan_event(stage, event)
        if plan is None:
            self._drop(event, stage)
            return
        try:
            await self._apply(stage, plan, event)
        except DuplicateEvent:
            return
        except Denied as error:
            if error.code != "state":  # "state" means the stage moved on: the event is stale
                raise

    def _drop(self, event: StageEvent, stage: StageRow) -> None:
        args = (event.event_id, stage.stage_id, stage.round_id, event.kind.value, event.at)
        try:
            self.store.record_event(*args, "dropped", self.clock.now())
        except DuplicateEvent:
            return

    def _plan_event(self, stage: StageRow, event: StageEvent) -> Plan | None:
        claimed = event.detail.get("right_number")
        if claimed is not None and claimed != stage.right_number:
            return None  # observed under a write right the stage no longer holds: stale
        kind, state = event.kind, stage.state
        if kind in PAUSE_KINDS:
            return pause_plan(stage, kind.value, self.clock.now()) if state is S.RUNNING else None
        if kind in UNCONFIRMED_KINDS:
            live = state in (S.RUNNING, S.PAUSED, S.MANUAL)
            return recovery_plan(stage, kind.value) if live else None
        if kind is K.END_CONDITION_MET:
            running = state is S.RUNNING and not stage.end_pending
            return Plan(S.RUNNING, kind.value, updates={"end_pending": True}) if running else None
        if kind is K.END_ACTIONS:
            return end_actions_plan(stage, event)
        if kind is K.MAX_WAIT_EXPIRED and state is S.PAUSED:
            return expiry_plan(S.STOPPED if self._sheet(stage).on_expiry == "stop" else S.PAUSED)
        return None

    # --- rounds --------------------------------------------------------------------------------

    async def choose_after_stop(self, round_id: str, choice: Choice, actor: Actor) -> RoundState:
        require_operator(actor, self.clock.now())
        guard_round(self.access, actor, self.store, round_id)
        rnd = self.store.round(round_id)
        if rnd.awaiting_choice is None or rnd.state in ROUND_TERMINAL:
            raise denials.no_choice_pending(round_id)
        if choice == "abort":
            return await self.abort_round(round_id, actor)
        changes: dict[str, Any] = {"awaiting_choice": None, "state": RoundState.STAGE_REVIEW}
        if choice == "verify":
            changes["state"] = RoundState.DATA_VERIFICATION
        elif choice == "next":
            if rnd.stages_done + 1 >= self.store.stage_total(rnd):
                raise denials.no_next_stage(round_id)
            changes["stages_done"] = rnd.stages_done + 1
        elif choice != "redo":
            raise denials.unknown_choice(choice)
        with self.db.transaction():
            now = self.clock.now()
            self.store.add_choice(round_id, rnd.awaiting_choice, choice, actor.id, now)
            return self.store.update_round(round_id, **changes).state

    async def abort_round(self, round_id: str, actor: Actor) -> RoundState:
        require_operator(actor, self.clock.now())
        guard_round(self.access, actor, self.store, round_id)
        rnd = self.store.round(round_id)
        if rnd.state in ROUND_TERMINAL:
            raise denials.round_already_ended(round_id, rnd.state.value)
        cared: list[tuple[str, int]] = []  # finished stages whose care was handed back
        aborted = False
        try:
            for stage in self.store.stages_of_round(round_id):
                for number in held(stage.right_number, stage.manual_right, stage.care_right):
                    await self.control.handover(number, "round aborted")
                if stage.state in STAGE_TERMINAL and stage.care_right is not None:
                    cared.append((stage.stage_id, stage.care_right))
            with self.db.transaction():
                guard_round(self.access, actor, self.store, round_id)  # transferred meanwhile?
                fresh = self.store.round(round_id)
                if fresh.state in ROUND_TERMINAL:
                    raise denials.round_already_ended(round_id, fresh.state.value)
                now = self.clock.now()
                self.store.add_choice(round_id, fresh.awaiting_choice, "abort", actor.id, now)
                for stage in self.store.stages_of_round(round_id):
                    self.store.abort_stage(stage, now)
                changes = {"state": RoundState.ABORTED, "awaiting_choice": None}
                state = self.store.update_round(round_id, **changes).state
            aborted = True
            return state
        finally:
            if not aborted:
                # refused or failed after hand-backs. The refusals that reach the transaction are
                # an ownership transfer (it needs every stage of the project finished) and an abort
                # that won the race (it ends the stages itself), so only a finished stage's care
                # can be left naming a dead right; it comes back on the next restore_care
                for stage_id, number in cared:
                    self.store.drop_care(stage_id, number)

    def mark_snapshot_frozen(self, round_id: str, snapshot_id: str, event_id: str) -> RoundState:
        changes = {"snapshot_id": snapshot_id}
        args = (RoundState.DATA_VERIFICATION, RoundState.ANALYSIS)
        now = self.clock.now()
        return self.store.mark_round(round_id, event_id, "snapshot_frozen", args, changes, now)

    def mark_report_published(self, round_id: str, artifact_id: str, event_id: str) -> RoundState:
        changes = {"report_artifact_id": artifact_id}
        args = (RoundState.ANALYSIS, RoundState.DELIVERED)
        now = self.clock.now()
        return self.store.mark_round(round_id, event_id, "report_published", args, changes, now)

    # --- queries -------------------------------------------------------------------------------

    def stage(self, stage_id: str) -> StageRuntime:
        return self._runtime(self.store.stage(stage_id))

    def round_state(self, round_id: str) -> RoundState:
        return self.store.round(round_id).state

    def approvals(self, stage_id: str) -> tuple[Approval, ...]:
        return self.store.approvals(stage_id)

    def interventions(self, experiment_id: str) -> tuple[dict, ...]:
        return self.store.interventions(experiment_id)

    def history(self, stage_id: str) -> tuple[dict, ...]:
        return self.store.history(stage_id)

    def waiting_stages(self) -> tuple[dict, ...]:
        """Every stage that is paused or in recovery check, with the history entry that put it
        there: ``stage_id``, ``state``, and the entry's ``entry`` id, ``at``, ``event`` and
        ``detail``."""
        found = []
        for stage in self.store.stages_in((S.PAUSED, S.RECOVERY_CHECK)):
            entry = self.store.entered(stage.stage_id, stage.state)
            if entry is not None:
                found.append({"stage_id": stage.stage_id, "state": stage.state.value, **entry})
        return tuple(found)

    def _sheet(self, stage: StageRow) -> RunSheet:
        return self.store.run_sheet(stage.run_sheet_id, stage.run_sheet_version)

    def _runtime(self, stage: StageRow) -> StageRuntime:
        return StageRuntime(
            stage_id=stage.stage_id,
            experiment_id=stage.experiment_id,
            project_id=stage.project_id,
            state=stage.state,
            run_sheet=self._sheet(stage),
            prior_state=stage.prior_state,
            right_number=stage.right_number,
            care_right=stage.care_right,
            manual_right=stage.manual_right,
            started_at=stage.started_at,
            paused_at=stage.paused_at,
            end_pending=stage.end_pending,
            # a terminal state never changes, so its state_at is when the stage ended
            ended_at=stage.state_at if stage.state in STAGE_TERMINAL else None,
        )

    # --- applying a plan -----------------------------------------------------------------------

    async def _apply_once(self, stage: StageRow, plan: Plan, winner: StageState) -> StageRow:
        """Apply ``plan``; if a concurrent identical request got there first, return its result."""
        try:
            return await self._apply(stage, plan)
        except Denied as error:
            current = self.store.stage(stage.stage_id)
            if error.code == "state" and current.state is winner:
                return current
            raise

    async def _apply(
        self, stage: StageRow, plan: Plan, event: StageEvent | None = None
    ) -> StageRow:
        for number in plan.handover:
            self._require_unchanged(stage)  # a late hand-over would end the device's irrigation
            await self.control.handover(number, plan.reason or plan.event)
        numbers: dict[str, int] = {}
        try:
            updated = self._commit(stage, plan, event, numbers)
        except Exception:
            self._unsent.clear()
            for number in numbers.values():  # rights issued for a change that was not saved
                await self.control.handover(number, "state change rolled back")
            raise
        self._hand_on_interventions()
        return updated

    def _require_unchanged(self, stage: StageRow) -> StageRow:
        """The stage as stored, refused when it changed since ``stage`` was read."""
        fresh = self.store.stage(stage.stage_id)
        if fresh.rev != stage.rev:
            raise denials.stage_changed_concurrently(stage.stage_id)
        return fresh

    def _commit(
        self, stage: StageRow, plan: Plan, event: StageEvent | None, numbers: dict[str, int]
    ) -> StageRow:
        """No awaits from here to the end: the revision check and the save are one step."""
        fresh = self._require_unchanged(stage)
        sheet = plan.sheet or self._sheet(fresh)
        for grant in plan.grants:
            self._grant(fresh, sheet, grant, numbers)
        now = self.clock.now()
        changes: dict[str, Any] = {**plan.updates, **numbers, "state": plan.state}
        if plan.state is not fresh.state:
            changes["state_at"] = now
        with self.db.transaction():
            if event is not None:
                args = (event.event_id, fresh.stage_id, fresh.round_id, event.kind.value, event.at)
                self.store.record_event(*args, "applied", self.clock.now())
            updated = self.store.update_stage(fresh, **changes)
            # What the reporter saw (differences, reasons, request ids) is the only record of
            # why the stage changed. It never replaces what this service decided, except that
            # the reporter's own ``reason`` is more specific than the name of the event.
            seen = event.detail if event is not None else {}
            detail = {**seen, **plan.detail}
            reason = seen.get("reason") or plan.reason
            if reason:
                detail["reason"] = reason
            args = (fresh.stage_id, now, fresh.state.value, plan.state.value)
            self.store.add_history(*args, plan.event, detail)
            if plan.round_effect is not None:
                self.store.round_effect(updated, plan.round_effect)
            if plan.extra is not None:
                plan.extra(updated)
        return updated

    def _grant(
        self, stage: StageRow, sheet: RunSheet, grant: Grant, numbers: dict[str, int]
    ) -> None:
        scope = right_scope(stage, sheet, grant.kind)
        if scope is not None:
            numbers[grant.column] = self.control.grant(grant.kind, scope, grant.operator)
