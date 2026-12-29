"""Workflow service: the only owner of round and stage state (architecture doc §5.2, §7.7, App. B).

Every stage change is a ``Plan``: which state to enter, which write rights to hand over first,
which to grant afterwards, and what else to record. ``_apply`` awaits the hand-overs, re-reads
the stage, issues the new rights and then saves state, history and follow-up records in one
transaction. Nothing is awaited inside a transaction; a stale revision raises ``Denied("state")``.
"""

import logging
import sqlite3
from collections.abc import Callable, Sequence
from typing import Any, Literal, NamedTuple  # noqa: F401  # Literal: kept importable from here

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database, is_busy
from growbridge.archive.ids import new_id  # noqa: F401  # kept importable; users moved out
from growbridge.archive.models import (
    Approval,
    ResearchProtocol,  # noqa: F401  # kept importable from here; its users moved to service_design
    RightKind,
    RunSheet,
)
from growbridge.planning.evidence_validity import past_review  # noqa: F401  # kept importable
from growbridge.planning.measurement_tasks import check_measurement_tasks  # noqa: F401  # kept
from growbridge.planning.treatment import check_treatment  # noqa: F401  # kept importable
from growbridge.planning.validate import safety_contradictions  # noqa: F401  # kept importable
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
from growbridge.vocab.checks import check_protocol  # noqa: F401  # kept importable from here
from growbridge.vocab.curie import taxon_problems  # noqa: F401  # kept importable from here
from growbridge.vocab.desk import CatalogDesk
from growbridge.vocab.proposals import CatalogProposals
from growbridge.workflow import denials
from growbridge.workflow.access import (  # noqa: F401  # guard_project/round/sheet: kept
    Access,
    guard_project,
    guard_round,
    guard_sheet,
    guard_stage,
)
from growbridge.workflow.auto_resume import (
    PUMP_OFF_CLEARED,
    Cleared,
    auto_resume_reason,
    pause_cause,
    pause_gap_seconds,
)
from growbridge.workflow.design_checks import DesignCheckRecorder, DesignCheckStore
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.late_interventions import Late, LateRecords, said_once
from growbridge.workflow.permissions import require_kind, require_operator
from growbridge.workflow.recovery import EdgeStep, StageRecovery, to_its_end
from growbridge.workflow.service_approval import ApprovalSteps
from growbridge.workflow.service_design import (  # noqa: F401  # re-exported from here
    DESIGNERS,
    DRAFTERS,
    MODEL_DRAFTER,
    DesignSteps,
)
from growbridge.workflow.service_rounds import (  # noqa: F401  # Choice re-exported
    Choice,
    RoundSteps,
    withdraw,
)
from growbridge.workflow.service_start import StartSteps
from growbridge.workflow.stage_orders import StageOrders
from growbridge.workflow.states import (
    ROUND_TERMINAL,
    STAGE_TERMINAL,
    RoundState,
    StageState,
)
from growbridge.workflow.store import (
    DuplicateEvent,
    Grant,
    Hook,
    Plan,
    RoundRow,  # noqa: F401  # kept importable from here; its users moved to service_design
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


class WorkflowService(
    StageRecovery,
    LateRecords,
    DesignCheckRecorder,
    DesignSteps,
    ApprovalSteps,
    StartSteps,
    RoundSteps,
):
    """Implements ``ports.StagePort``. The recovery check is in ``workflow/recovery.py``, what a
    locked database keeps waiting in ``workflow/late_interventions.py``; the design, approval,
    start and round steps are in ``workflow/service_design.py``, ``workflow/service_approval.py``,
    ``workflow/service_start.py`` and ``workflow/service_rounds.py``."""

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
        self.orders = StageOrders(db, clock)  # orders to stop writing, noted before they wait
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
        self._controls: dict[str, ControlPort] = {}
        self._idle_cares: dict[str, IdleCare] = {}
        self._default_device_id: str | None = None
        self.device_tests: Any = None  # DeviceTests (multi-user), set at assembly when built
        self.hand_control: Any = None  # HandControl (multi-user), set at assembly when built
        self.autonomy: Any = None  # ProjectAutonomy, set at assembly with autonomy_enabled
        self._unsent: list[dict] = []  # saved in a transaction, not yet handed on
        self.late = Late()  # what waits for a program that holds the database

    # --- autonomy (workflow/autonomy.py) -------------------------------------------------------

    def autonomy_on(self, project_id: str) -> bool:
        """Whether models may fill gaps of this project's design now; no when in doubt."""
        return self.autonomy is not None and self.autonomy.is_on(project_id)

    def require_autonomy(self, project_id: str) -> None:
        """For a model's change, inside the transaction that stores the change, with no await
        between: a tool in a run's list is no permission, the switch may have ended meanwhile."""
        if not self.autonomy_on(project_id):
            raise denials.autonomy_off(project_id)

    # --- stage control -------------------------------------------------------------------------

    def _check_controls(self, sheet: RunSheet) -> None:
        control = self.control_for(sheet.device_id)
        if needs_device_writes(sheet) and not control.controls_enabled():
            raise denials.controls_disabled()
        if has_automatic_irrigation(sheet) and not control.auto_irrigation_enabled():
            raise denials.auto_irrigation_disabled()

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
        control = self.control_for(stage.device_id)
        if control.interlocked():
            raise denials.pump_unconfirmed(stage.device_id)
        if unsettled := await control.reconcile_unsettled():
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
        with self.orders.given([stage_id], "pause", actor.id):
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
        since the stage stopped running (it arrived while the stage could not act on it) or still
        waits in memory for a locked database, None after an order to stop writing that was not
        carried out, and None in a finished round, where only a person resumes."""
        rnd = self.store.round(self.store.stage(stage_id).round_id)
        if rnd.state in ROUND_TERMINAL or self._waits_in_memory(stage_id):
            return None
        if self.orders.left_open(stage_id):
            return None
        return self._outage_reason(stage_id, auto_resume_reason)

    def pause_cause_for(self, stage_id: str) -> str | None:
        """The outage that caused the latest pause, also once it reached its longest wait; the
        operator's resume and a restart's recovery may then put back what it changed."""
        return self._outage_reason(stage_id, pause_cause)

    def _outage_reason(
        self, stage_id: str, read: Callable[[Sequence[dict], Cleared], str | None]
    ) -> str | None:
        device_id = self.store.stage(stage_id).device_id
        history = self.store.history(stage_id)
        reason = read(history, lambda entry: self.pump_off_cleared(entry, device_id=device_id))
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
        control = self.control_for(stage.device_id)
        diffs = await control.differences(sheet.expected_levels(self.clock.now()))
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
        # an alert or an operator's order may have come in while the device was read; nothing is
        # awaited from here to the save, since a resume hands no right back
        stage_id = stage.stage_id
        if by is None and (
            self.orders.under_way(stage_id) or self.auto_resume_reason_for(stage_id) is None
        ):
            raise denials.not_auto_resumable(stage_id)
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
        with self.orders.given([stage_id], "stop", actor.id):
            row = await self._apply(stage, plan)
        await self.restore_care(stage.device_id)
        return self._runtime(self.store.stage(row.stage_id))

    async def takeover(
        self, stage_id: str, actor: Actor, at_edge: EdgeStep = to_its_end
    ) -> StageRuntime:
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is S.MANUAL:
            return self._runtime(stage)
        if stage.state not in (S.RUNNING, S.PAUSED):
            raise denials.stage_not_takeoverable(stage)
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
        with self.orders.given([stage_id], "takeover", actor.id):
            control = self.control_for(stage.device_id)
            await at_edge(control.reconcile_unsettled())  # what can be, before manual writes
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
        control = self.control_for(stage.device_id)
        # read first: if the device cannot be read the stage keeps its manual right
        diffs = await control.differences(sheet.expected_levels(self.clock.now()))
        self._require_unchanged(stage)  # stopped meanwhile: handing over would end irrigation
        self._require_writable()
        await control.handover(stage.manual_right, "handback")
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
        control = self.control_for(stage.device_id)
        if stage.recovery_number != control.recovery_number():
            message = "recovery number changed; the stage needs review"
            raise denials.approval_recovery_changed(stage.stage_id, message)
        blocking = [f for f in self._findings(sheet, stage.round_id) if f.blocking]
        if blocking:
            message = "the new run sheet has blocking findings"
            raise denials.approval_blocking_findings(stage.stage_id, message, len(blocking))
        if conflicts := control.safety_conflicts(sheet):
            raise denials.safety_conflict(stage.stage_id, conflicts)

    # --- events from the executor and the observer ---------------------------------------------

    def active_stage(
        self, device_id: str | None = None, *, include_released: bool = False
    ) -> StageRuntime | None:
        if device_id is None and len(self._controls) > 1:
            target = self._default_device_id
        else:
            target = device_id
        row = self.store.active(include_released, device_id=target)
        return None if row is None else self._runtime(row)

    def active_stages(self, include_released: bool = False) -> tuple[StageRuntime, ...]:
        return tuple(self._runtime(row) for row in self.store.active_all(include_released))

    def idle_runtime(self, device_id: str | None = None) -> IdleRuntime | None:
        idle = self.idle_care_for(device_id)
        return None if idle is None else idle.runtime()

    def _idle_right(self, device_id: str | None = None) -> int | None:
        idle = self.idle_care_for(device_id)
        return None if idle is None else idle.right

    async def report(self, event: StageEvent) -> None:
        """Raises while another program holds the database, and the reporter says it again; an
        event nobody would repeat is kept instead (``late_interventions.py``)."""
        try:
            await self._take(event)
        except sqlite3.OperationalError as error:
            if not (is_busy(error) and said_once(event)):
                raise
            self._keep_event(event)

    async def _take(self, event: StageEvent) -> None:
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
        control = self.control_for(stage.device_id)
        for number in plan.handover:
            self._require_unchanged(stage)  # a late hand-over would end the device's irrigation
            self._require_writable()  # what follows could not be saved: the right stays
            await control.handover(number, plan.reason or plan.event)
        numbers: dict[str, int] = {}
        try:
            updated = self._commit(stage, plan, event, numbers)
        except Exception:
            self._unsent.clear()
            # rights issued for a change that was not saved
            await withdraw(control, numbers.values(), "state change rolled back")
            raise
        self._hand_on_interventions()
        return updated

    def _right_to_hand_back(self, round_id: str, handed: set[int]) -> tuple[StageRow, int] | None:
        """Each hand-over of an abort asks for the next right here: none is handed back while the
        abort could not be saved."""
        self._require_writable()
        return super()._right_to_hand_back(round_id, handed)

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
        self._require_writable()  # before a right is granted that could not be saved
        for grant in plan.grants:
            self._grant(fresh, sheet, grant, numbers)
        now = self.clock.now()
        changes: dict[str, Any] = {**plan.updates, **numbers, "state": plan.state}
        if plan.state is not fresh.state:
            changes["state_at"] = now
        with self.db.transaction():
            if plan.check is not None:
                plan.check()
            if event is not None:
                args = (event.event_id, fresh.stage_id, fresh.round_id, event.kind.value, event.at)
                self.store.record_event(*args, "applied", self.clock.now())
            updated = self.store.update_stage(fresh, **changes)
            if plan.state is S.RUNNING and fresh.state is not S.RUNNING:
                self.orders.clear(fresh.stage_id)  # a person decided that it goes on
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
            control = self.control_for(stage.device_id)
            numbers[grant.column] = control.grant(grant.kind, scope, grant.operator)
