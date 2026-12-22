"""The round steps of the workflow service: the choice after a stop, aborting a round and the
marks that move a finished round through verification, analysis and delivery.

``WorkflowService`` inherits them; they read its store, clock, control and access rules.
"""

from typing import Any, Literal

from growbridge.ports import Actor
from growbridge.workflow import denials
from growbridge.workflow.access import guard_round
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.states import ROUND_TERMINAL, STAGE_TERMINAL, RoundState
from growbridge.workflow.store import held

Choice = Literal["redo", "next", "verify", "abort"]


class RoundSteps:
    def _require_round_open(self, round_id: str) -> None:
        """A stage is approved and started only while its round is in stage review and waits for
        no choice. Nothing else a person does to a started stage asks this: it must always be
        possible to govern and stop one."""
        rnd = self.store.round(round_id)
        if rnd.state in ROUND_TERMINAL:
            raise denials.round_already_ended(round_id, rnd.state.value)
        if rnd.awaiting_choice is not None:
            raise denials.round_awaiting_choice(round_id, rnd.awaiting_choice)
        if rnd.state is not RoundState.STAGE_REVIEW:
            raise denials.round_not_in_review(round_id, rnd.state.value)

    async def choose_after_stop(self, round_id: str, choice: Choice, actor: Actor) -> RoundState:
        require_operator(actor, self.clock.now())
        guard_round(self.access, actor, self.store, round_id)
        rnd = self.store.round(round_id)
        if rnd.awaiting_choice is None or rnd.state in ROUND_TERMINAL:
            raise denials.no_choice_pending(round_id)
        if choice == "abort":
            return await self.abort_round(round_id, actor)
        if live := self.store.live_in_round(round_id):  # it is never stopped for the operator
            raise denials.round_stage_live(live)
        changes: dict[str, Any] = {"awaiting_choice": None, "state": RoundState.STAGE_REVIEW}
        if choice == "redo":
            if rnd.stages_done >= max(self.store.stage_total(rnd), 1):
                raise denials.no_next_stage(round_id)  # the round could take no run sheet
        elif choice == "verify":
            changes["state"] = RoundState.DATA_VERIFICATION
        elif choice == "next":
            if rnd.stages_done + 1 >= self.store.stage_total(rnd):
                raise denials.no_next_stage(round_id)
            changes["stages_done"] = rnd.stages_done + 1
        else:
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
