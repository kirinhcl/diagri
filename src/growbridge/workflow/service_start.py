"""The start step of the workflow service: starting an approved stage, the checks before and in
the transaction of the start, and the care rights it takes over from earlier stages.

``WorkflowService`` inherits it; it reads its store, clock, control, access rules and idle care,
and commits through its ``_apply_once``.
"""

from contextlib import nullcontext

from growbridge.archive.models import RightKind, RunSheet
from growbridge.planning.validate import safety_contradictions
from growbridge.ports import Actor, StageRuntime
from growbridge.workflow import denials, device_test_denials
from growbridge.workflow.access import guard_stage
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.states import StageState
from growbridge.workflow.store import Grant, Plan, StageRow, held

S = StageState


class StartSteps:
    async def start_stage(self, stage_id: str, actor: Actor) -> StageRuntime:
        if actor.kind != "workflow":
            require_operator(actor, self.clock.now())
        stage = self.store.stage(stage_id)
        guard_stage(self.access, actor, stage)
        if stage.state is S.RUNNING:
            return self._runtime(stage)
        if stage.state is not S.PENDING_REVIEW:
            raise denials.stage_not_startable(stage)
        self._require_round_open(stage.round_id)
        sheet = self._sheet(stage)
        self._check_approval(stage, sheet)
        self._check_startable(stage, sheet)
        holders = self.store.other_care_holders(stage.device_id, stage_id)
        idle_care = self.idle_care_for(stage.device_id)
        plan = Plan(
            S.RUNNING,
            "start",
            updates={"started_at": self.clock.now(), "right_number": None},
            handover=held(
                stage.care_right,
                *(holder.care_right for holder in holders),
                self._idle_right(stage.device_id),
            ),
            grants=(Grant(RightKind.STAGE, "right_number"), Grant(RightKind.CARE, "care_right")),
            reason="next stage starts",
            round_effect="started",
            extra=lambda _row: self._release_care(holders),
            check=lambda: self._check_still_free(stage),
        )
        try:
            with idle_care.held_back() if idle_care else nullcontext():
                return self._runtime(await self._apply_once(stage, plan, S.RUNNING))
        except BaseException:  # a cancelled request too
            self._drop_dead_care(holders)
            raise

    def _check_still_free(self, stage: StageRow) -> None:
        """In the transaction of a start: its hand-overs waited, and the round may have moved on
        or a stage of another round started. A paused or recovering one holds no stage right, so
        the control service does not refuse the second. Only a start makes a stage live."""
        self._require_round_open(stage.round_id)
        self._require_device_free(stage)

    def _require_device_free(self, stage: StageRow) -> None:
        if other := self.store.live_stage_on(stage.device_id, stage.stage_id):
            raise denials.device_busy(stage, other)

    def _check_startable(self, stage: StageRow, sheet: RunSheet) -> None:
        self._check_controls(sheet)
        busy = self.device_tests and self.device_tests.open_test(stage.device_id)
        if busy:
            raise device_test_denials.unsettled(busy.greenhouse_id, busy.test_id)
        if self.hand_control is not None:
            self.hand_control.check_free(stage.device_id)
        control = self.control_for(stage.device_id)
        if conflicts := control.safety_conflicts(sheet):
            raise denials.safety_conflict(stage.stage_id, conflicts)
        # the safety configuration in force may be newer than the sheet's review (spec 7.5)
        if found := safety_contradictions(sheet, control.safety()):
            raise denials.safety_conflict(stage.stage_id, [f.message for f in found])
        if control.interlocked():
            raise denials.pump_unconfirmed(stage.device_id)
        self._require_device_free(stage)

    def _release_care(self, holders: tuple[StageRow, ...]) -> None:
        for holder in holders:
            self.store.update_stage(self.store.stage(holder.stage_id), care_right=None)

    def _drop_dead_care(self, holders: tuple[StageRow, ...]) -> None:
        """After a start that did not happen: forget the care rights it had already handed back,
        so the next ``restore_care`` issues care again. A right that is still valid stays."""
        for holder in holders:
            right = self.control_for(holder.device_id).right(holder.care_right)
            if right is None or right.revoked_at is not None:
                self.store.drop_care(holder.stage_id, holder.care_right)
