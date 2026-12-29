"""Recovery check of the workflow service (architecture doc App. B).

After a restart or a recovery number change every live stage enters ``recovery_check``. A stage
leaves it once the old write path is confirmed stopped, the pump interlock is off, no action has
an unknown result and the device matches the run sheet, or once an operator checked on site.

A restart's recovery, and a pump-off-unconfirmed one whose pump the interlock path read back as
off and the edge reported switched off (``ControlPort.pump_off_clearance``), may leave a running
stage, or one an outage paused, despite differences: the resume path puts them back. The
``recovery_exit`` row of a pump-off-unconfirmed recovery records that evidence (``clearance``).
The runtime takes the edge's reports after the recovery check, so a matching device usually
leaves on the read-back alone (``readback_only``); that pause looks at the evidence again each
time automatic resume is considered (``pump_off_cleared``), and resumes once it holds.

``StageRecovery`` is a mixin of ``WorkflowService``: it uses the service's ``store``, ``control``,
``orders`` and ``clock`` and its ``_apply``, ``_voider``, ``_sheet``, ``_grant``,
``_require_writable`` and ``_runtime`` helpers.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import replace
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database
from growbridge.archive.models import RightKind, RunSheet
from growbridge.ports import Actor, ControlPort, Denied, PumpOffClearance, StageRuntime
from growbridge.workflow.access import Access, guard_stage
from growbridge.workflow.auto_resume import (
    EDGE_CONFIRMED,
    PUMP_OFF_UNCONFIRMED,
    READBACK_ONLY,
    evidence_entry,
    recovery_entry,
    recovery_entry_event,
)
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.stage_orders import StageOrders
from growbridge.workflow.states import STAGE_TERMINAL, StageState
from growbridge.workflow.store import (
    Grant,
    Plan,
    StageRow,
    WorkflowStore,
    care_if_missing,
    pause_plan,
    recovery_plan,
)

S = StageState
RIGHT_LOST = "right_lost"  # the history event of a stage whose write right is no longer valid
# How an order awaits a step at the edge it can do without: ``workbench/kept.py`` ends the step,
# and only the step, once the order's request is gone
EdgeStep = Callable[[Awaitable[Any]], Awaitable[None]]


async def to_its_end(step: Awaitable[Any]) -> None:
    await step


class StageRecovery:
    db: Database
    store: WorkflowStore
    control: ControlPort
    clock: Clock
    orders: StageOrders
    access: Access | None
    idle_care: IdleCare | None
    _controls: dict[str, ControlPort]
    _idle_cares: dict[str, IdleCare]
    _default_device_id: str | None
    pause_cause_for: Callable[[str], str | None]

    def register_device(
        self,
        device_id: str,
        control: ControlPort,
        idle_care: IdleCare | None = None,
        *,
        default: bool = False,
    ) -> None:
        """Bind a device cell's control service and idle care to this shared workflow."""
        self._controls[device_id] = control
        if idle_care is not None:
            self._idle_cares[device_id] = idle_care
        if default or self._default_device_id is None:
            self._default_device_id = device_id

    def control_for(self, device_id: str | None = None) -> ControlPort:
        """The control service for ``device_id``, falling back to the primary ``self.control``."""
        if device_id is not None and device_id in self._controls:
            return self._controls[device_id]
        return self.control

    def idle_care_for(self, device_id: str | None = None) -> IdleCare | None:
        """The idle care for ``device_id``, falling back to the primary ``self.idle_care``."""
        if device_id is not None and device_id in self._idle_cares:
            return self._idle_cares[device_id]
        return self.idle_care

    async def on_restart(self, device_id: str | None = None) -> None:
        """Process start: every live stage needs checking and every old write right is void."""
        await self._enter_recovery("restart", void_approvals=False, device_id=device_id)

    async def on_recovery_bump(self, device_id: str | None = None) -> None:
        """Restore or host change: the approvals that were given for the old number are void."""
        await self._enter_recovery("recovery_bump", void_approvals=True, device_id=device_id)

    async def _enter_recovery(
        self, event: str, void_approvals: bool, device_id: str | None = None
    ) -> None:
        waiting = (S.PENDING_REVIEW, S.RUNNING, S.PAUSED, S.MANUAL, S.RECOVERY_CHECK)
        for stage in self.store.stages_in(waiting, device_id=device_id):
            prior = stage.prior_state if stage.state is S.RECOVERY_CHECK else stage.state
            updates = {"prior_state": prior, "right_number": None, "manual_right": None}
            updates |= {"care_right": None, "onsite_checked": False}
            void = self._voider(stage.stage_id) if void_approvals else None
            await self._apply(stage, Plan(S.RECOVERY_CHECK, event, updates, extra=void))
        for stage in self.store.stages_in((S.ENDED, S.STOPPED), device_id=device_id):
            if stage.care_right is not None:
                self.store.update_stage(stage, care_right=None)
        if device_id is not None:
            await self.restore_care(device_id=device_id)
        else:
            await self.restore_care()

    async def restore_care(self, device_id: str | None = None) -> None:
        """Re-issue the care right of the current stage when it lost it, once old writes are
        confirmed gone; with no current stage, the idle right instead."""
        if device_id is None and len(getattr(self, "_controls", {})) > 1:
            for dev_id in list(self._controls):
                self._restore_stage_care(dev_id)
                idle = self.idle_care_for(dev_id)
                if idle is not None:
                    idle.restore()
            return
        self._restore_stage_care(device_id)
        idle = self.idle_care_for(device_id)
        if idle is not None:
            idle.restore()

    def _restore_stage_care(self, device_id: str | None = None) -> None:
        stage = self.store.active(device_id=device_id)
        if stage is None or stage.care_right is not None or stage.care_released:
            return  # a released greenhouse keeps no care
        control = self.control_for(stage.device_id)
        if not self._care_due(stage) or stage.recovery_number != control.recovery_number():
            return
        if not control.transport_stopped() or control.interlocked():
            return
        numbers: dict[str, int] = {}
        with self.db.transaction():  # first: a lock leaves no right behind that nobody names
            self._grant(stage, self._sheet(stage), Grant(RightKind.CARE, "care_right"), numbers)
            if numbers:
                self.store.update_stage(stage, **numbers)

    def _care_due(self, stage: StageRow) -> bool:
        """Whether the stage's state goes with care. A running or paused one lacks it only after
        a refused operation; while one waits for a hand-over, saving care here would refuse it."""
        if stage.state in (S.RUNNING, S.PAUSED):
            return self.control_for(stage.device_id).rights_at_rest() is not None
        recovering = stage.state is S.RECOVERY_CHECK and stage.prior_state is not S.MANUAL
        return recovering or stage.state in STAGE_TERMINAL

    async def give_up_lost_rights(self, stage: StageRow, lost: Collection[int]) -> None:
        """The stage names rights in ``lost``, which are no longer valid (``settle_rights.py``).
        A running one pauses until a person decides; a manual one goes through the recovery
        check, whose exit gives its operator a new right; a lost care right is forgotten, and
        ``restore_care`` issues it again. Nothing is handed over or granted here, so nothing is
        awaited and it also works while the control ledger is locked."""
        if stage.state is S.RUNNING and stage.right_number in lost:
            plan = pause_plan(stage, RIGHT_LOST, self.clock.now())
            if stage.care_right in lost:
                plan = replace(plan, updates={**plan.updates, "care_right": None})
        elif stage.state is S.MANUAL and stage.manual_right in lost:
            plan = recovery_plan(stage, RIGHT_LOST)
        else:
            if stage.care_right in lost:
                self.store.drop_care(stage.stage_id, stage.care_right)
            return
        await self._apply(stage, replace(plan, handover=()))

    def recovering_stages(self, device_id: str | None = None) -> tuple[str, ...]:
        """Ids of every stage in recovery check, started or not (optionally for one device)."""
        stages = self.store.stages_in((S.RECOVERY_CHECK,), device_id=device_id)
        return tuple(stage.stage_id for stage in stages)

    async def try_exit_recovery(self, stage_id: str) -> StageRuntime:
        stage = self.store.stage(stage_id)
        if stage.state is not S.RECOVERY_CHECK:
            return self._runtime(stage)
        if len(getattr(self, "_controls", {})) > 1:
            await self.restore_care(stage.device_id)
        else:
            await self.restore_care()
        stage = self.store.stage(stage_id)
        clearance = self._pump_off_clearance(stage)
        if not await self._may_exit(stage, self._sheet(stage), clearance):
            return self._runtime(stage)
        plan = self._exit_plan(stage, clearance)
        if plan is None:
            return self._runtime(stage)
        return self._runtime(await self._apply(stage, plan))

    def pump_off_cleared(self, entry: Mapping[str, Any], *, device_id: str | None = None) -> bool:
        """For a pause a pump-off-unconfirmed recovery left on the read-back alone, asked each
        time automatic resume is considered: the edge's report of the run has come in since and
        the interlock is still off (``ControlPort.pump_off_clearance`` since ``entry``)."""
        clearance = self.control_for(device_id).pump_off_clearance(float(entry["at"]))
        return clearance is not None and clearance.edge_confirmed

    def awaits_pump_off_evidence(self, stage_id: str) -> bool:
        """The stage is paused, and whether its pause may end by itself depends on that
        evidence: the automatic resume asks about it again, it may still come."""
        if self.store.stage(stage_id).state is not S.PAUSED:
            return False
        return evidence_entry(self.store.history(stage_id)) is not None

    def pump_off_evidence(self, stage_id: str) -> dict[str, Any]:
        """What the ``auto_resume`` row records of the evidence its pause depended on (the
        fields of ``recovery_exit``); empty when the history alone decided."""
        stage = self.store.stage(stage_id)
        entry = evidence_entry(self.store.history(stage_id))
        control = self.control_for(stage.device_id)
        found = None if entry is None else control.pump_off_clearance(float(entry["at"]))
        return {} if found is None else _clearance_detail(found)

    def _pump_off_clearance(self, stage: StageRow) -> PumpOffClearance | None:
        """For a pump-off-unconfirmed recovery nobody checked on site: the control service's
        evidence that the pump is off, read back since the stage entered recovery."""
        if stage.onsite_checked:
            return None
        entry = recovery_entry(self.store.history(stage.stage_id))
        if entry is None or entry["event"] != PUMP_OFF_UNCONFIRMED:
            return None
        return self.control_for(stage.device_id).pump_off_clearance(float(entry["at"]))

    async def _may_exit(
        self, stage: StageRow, sheet: RunSheet, clearance: PumpOffClearance | None
    ) -> bool:
        if stage.onsite_checked:
            return True
        control = self.control_for(stage.device_id)
        if not control.transport_stopped() or control.interlocked():
            return False
        if await control.reconcile_unsettled():
            return False
        if stage.prior_state not in (S.RUNNING, S.PAUSED):
            return True
        try:
            differences = await control.differences(sheet.expected_levels(self.clock.now()))
        except Denied:
            return False  # an unreadable device state keeps the check open
        if self._auto_resumable(stage, clearance):
            return True  # what differs is put back later by the resume path
        return not differences

    def _auto_resumable(self, stage: StageRow, clearance: PumpOffClearance | None) -> bool:
        """Only a restart's recovery, or a pump-off-unconfirmed one the read-back and the edge's
        report cleared, may leave differences for the resume path to put back."""
        entry = recovery_entry_event(self.store.history(stage.stage_id))
        edge_cleared = clearance is not None and clearance.edge_confirmed
        if entry != "restart" and not (entry == PUMP_OFF_UNCONFIRMED and edge_cleared):
            return False
        if stage.prior_state is S.RUNNING:
            return True
        return stage.prior_state is S.PAUSED and self.pause_cause_for(stage.stage_id) is not None

    def _exit_plan(self, stage: StageRow, clearance: PumpOffClearance | None) -> Plan | None:
        plan = self._exit_target(stage)
        if plan is None:
            return None
        found = {} if clearance is None else _clearance_detail(clearance)
        order = self.orders.unfinished(stage.stage_id, self.store.history(stage.stage_id))
        if order is not None:  # the person who decides sees what was not carried out
            found = {**found, "unfinished_order": order}
        return replace(plan, detail={**plan.detail, **found})

    def _exit_target(self, stage: StageRow) -> Plan | None:
        updates: dict[str, Any] = {"prior_state": None, "onsite_checked": False}
        control = self.control_for(stage.device_id)
        if stage.recovery_number != control.recovery_number():
            safety = control.safety()
            if safety is None or safety.approved_by is None:
                return None  # the safety config has to be confirmed again first
            updates["end_pending"] = False  # the next start is a new run, not yet at its end
            return Plan(
                S.PENDING_REVIEW,
                "recovery_exit",
                updates,
                round_effect="to_review",
                extra=self._voider(stage.stage_id),
            )
        if stage.prior_state is S.MANUAL:
            grant = Grant(RightKind.MANUAL, "manual_right", stage.manual_operator or "unknown")
            return Plan(S.MANUAL, "recovery_exit", updates, grants=(grant,))
        if stage.prior_state is S.PENDING_REVIEW:
            return Plan(S.PENDING_REVIEW, "recovery_exit", updates)
        updates["paused_at"] = self.clock.now()
        return Plan(S.PAUSED, "recovery_exit", updates, grants=care_if_missing(stage))

    async def record_onsite_check(
        self, stage_id: str, actor: Actor, note: str, at_edge: EdgeStep = to_its_end
    ) -> StageRuntime:
        require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)  # before anything reaches the control service
        if stage.state not in (S.RECOVERY_CHECK, S.PAUSED, S.MANUAL):
            raise Denied(
                "state",
                f"stage {stage_id} is {stage.state.value}; no check is open",
                reason="onsite_check_not_open",
                params={"stage_id": stage_id, "state": stage.state.value},
            )
        self._require_writable()  # the check clears the interlock: only together with its record
        # it clears the interlock before its first wait, and only then has the edge drop a pump-off
        await at_edge(self.control_for(stage.device_id).onsite_check(actor.id, note))
        recovering = stage.state is S.RECOVERY_CHECK
        plan = Plan(
            stage.state,
            "onsite_check",
            updates={"onsite_checked": True} if recovering else {},
            detail={"note": note, "by": actor.id},
        )
        row = await self._apply(stage, plan)
        return await self.try_exit_recovery(stage_id) if recovering else self._runtime(row)


def _clearance_detail(clearance: PumpOffClearance) -> dict[str, Any]:
    """What ``recovery_exit`` records about how the pump was found off: the read-back alone
    (``readback_only``, a person still decides) or with the edge's report (``edge_confirmed``)."""
    detail: dict[str, Any] = {
        "clearance": EDGE_CONFIRMED if clearance.edge_confirmed else READBACK_ONLY,
        "pump_off_request_id": clearance.pump_off_request_id,
        "pump_off_at": clearance.pump_off_at,
        "run_request_id": clearance.run_request_id,
    }
    if clearance.edge_confirmed:
        detail |= {
            "edge_received_at": clearance.edge_received_at,
            "edge_off_at": clearance.edge_off_at,
        }
    return detail
