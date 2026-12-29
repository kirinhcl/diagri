"""The round steps of the workflow service: the choice after a stop, aborting a round and the
marks that move a finished round through verification, analysis and delivery.

``WorkflowService`` inherits them; they read its store, clock, control and access rules.
"""

import asyncio
import logging
from collections.abc import Collection
from typing import Any, Literal

from growbridge.ports import Actor, ControlPort
from growbridge.workflow import denials
from growbridge.workflow.access import guard_round
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.states import ROUND_TERMINAL, STAGE_TERMINAL, RoundState
from growbridge.workflow.store import StageRow, held

Choice = Literal["redo", "next", "verify", "abort"]


log = logging.getLogger(__name__)


async def withdraw(control: ControlPort, numbers: Collection[int], reason: str) -> None:
    """Hand back every right, also when the caller is cancelled meanwhile: nobody will name these
    rights, and one left valid blocks the device. The cancel goes on once all are back. A
    hand-over that fails is logged and does not keep the others; the tick step ``rights``
    (``settle_rights.py``) takes that right back."""
    if not numbers:
        return
    work = asyncio.gather(
        *(control.handover(number, reason) for number in numbers), return_exceptions=True
    )
    cancelled: asyncio.CancelledError | None = None
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError as error:
            cancelled = error
    for number, result in zip(numbers, work.result(), strict=True):
        if isinstance(result, BaseException):
            log.error("write right %s could not be handed back", number, exc_info=result)
    if cancelled is not None:
        raise cancelled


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

    async def choose_after_stop(
        self, round_id: str, choice: Choice, actor: Actor, stage_id: str | None = None
    ) -> RoundState:
        """``stage_id`` is the stopped stage the operator answers about. When the round waits for
        another one by now, every choice but an abort is refused: it would skip or redo a stage
        the operator was not asked about."""
        require_operator(actor, self.clock.now())
        guard_round(self.access, actor, self.store, round_id)
        rnd = self.store.round(round_id)
        if rnd.awaiting_choice is None or rnd.state in ROUND_TERMINAL:
            raise denials.no_choice_pending(round_id)
        if choice == "abort":
            return await self.abort_round(round_id, actor)
        if stage_id is not None and stage_id != rnd.awaiting_choice:
            raise denials.round_choice_stage_changed(round_id, rnd.awaiting_choice)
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
        stages = self.store.stages_of_round(round_id)
        open_ones = [stage.stage_id for stage in stages if stage.state not in STAGE_TERMINAL]
        with self.orders.given(open_ones, "abort", actor.id):
            return await self._abort(round_id, actor)

    async def _abort(self, round_id: str, actor: Actor) -> RoundState:
        cared: list[tuple[str, int]] = []  # finished stages whose care was handed back
        handed: set[int] = set()
        aborted = False
        try:
            # read again before each hand-over: a start or resume already on its way may save a
            # new right while this waits. Each turn hands back one right it has not handed back
            # yet, so it ends once no such request is left; nothing is awaited after the last look
            while due := self._right_to_hand_back(round_id, handed):
                stage, number = due
                await self.control_for(stage.device_id).handover(number, "round aborted")
                handed.add(number)
                if stage.state in STAGE_TERMINAL and number == stage.care_right:
                    cared.append((stage.stage_id, number))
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

    def _right_to_hand_back(self, round_id: str, handed: set[int]) -> tuple[StageRow, int] | None:
        """A right a stage of the round holds now and that is not in ``handed``, if any."""
        for stage in self.store.stages_of_round(round_id):
            for number in held(stage.right_number, stage.manual_right, stage.care_right):
                if number not in handed:
                    return stage, number
        return None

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
