"""Sending one accepted action to the device and recording what came of it; and the operator's
pump-off, which needs no write right (design 2026-12-22-operator-pump-off-always).

``ControlService`` inherits these; they use its device, clock, ledger, gate, pump runs and checks.
A person's pump-off that ends unconfirmed, or is cut off, sets the interlock: the executor then
sends its own until that one is confirmed.
"""

import logging
from typing import Any

from growbridge.archive.ids import content_digest
from growbridge.archive.models import ActionRecord, ActionState, Channel
from growbridge.control import refusals, rights
from growbridge.control.device import Outcome, guarded
from growbridge.control.late_ledger import NotRecorded
from growbridge.control.ledger import (
    FLAG_INTERLOCK,
    # the end code of a pump run that a pump-off ended, and the event an operator's leaves
    PUMP_OFF_COMMAND,
)
from growbridge.control.priority_gate import URGENT
from growbridge.ports import Denied, PumpOffRequest

log = logging.getLogger(__name__)


class ActionSending:
    async def operator_pump_off(self, request: PumpOffRequest) -> ActionRecord:
        """An operator's pump-off (``ControlPort``). Urgent: it waits only for the write already on
        its way, so what is read back is the state after it."""
        rights.check_pump_off_operator(request)
        fingerprint = content_digest(  # not the stage or the trigger: they may change by a retry
            {"operator_pump_off": request.request_id, "operator": request.operator}
        )
        known = self._known(request.request_id, fingerprint)
        if known is not None:
            return known
        self._check_operator_pump_off()
        follows = self._pump_action_to_follow()
        accepted = list(self._runs)
        why = f"pump off: {request.trigger}"
        self._end_cycle(why, code=PUMP_OFF_COMMAND, waiting=True)
        self._note_press(request, accepted)
        if not self.bridge.connected:  # no write, but no accepted run may switch the pump on
            raise refusals.no_live_link(self.device_id)
        record = rights.pump_off_intent(request, follows, self.clock.now())
        self._save(record, fingerprint)
        async with self.gate.acquire(URGENT):
            self._recheck_operator_pump_off(record)
            return await self._send(record)

    def _note_press(self, request: PumpOffRequest, runs: list[str]) -> None:
        """Keep when an operator pressed, and which accepted runs that ended: an automatic
        irrigation that is due starts no more, accepted already or not. A press without a link
        leaves no other trace, nor does a run the edge then refuses to guard. Failing to keep it
        never holds the pump-off back; a voided run's own record still says it."""
        detail = {"request_id": request.request_id, "operator": request.operator, "runs": runs}
        try:
            self.ledger.event(PUMP_OFF_COMMAND, detail, self.clock.now())
        except Exception:
            log.exception("could not note an operator's pump-off and the pump runs it ended")

    def operator_pressed_pump_off(self, start: float, end: float) -> bool:
        presses = self.ledger.timed_events(PUMP_OFF_COMMAND)
        return any(start <= at <= end for at, _kind, _detail in presses)

    def ended_by_pump_off(self, request_id: str) -> bool:
        found = self.ledger.action(request_id)
        if found is not None and found[0].error_params.get("end_code") == PUMP_OFF_COMMAND:
            return True
        return any(request_id in event["runs"] for event in self.ledger.events(PUMP_OFF_COMMAND))

    def _pump_action_to_follow(self) -> str | None:
        """What a pump-off supersedes: the run whose pump is on, else the latest pump action with
        an unknown result. An interlock it sets still leads back to that run (``_run_of``)."""
        for run in self._runs.values():
            if run.ended is self._cycle:
                return str(run.request_id)
        pending = [item for item in self.ledger.unsettled() if item.channel is Channel.PUMP]
        return pending[-1].request_id if pending else None

    def _mark_sent(self, record: ActionRecord, starts_pump: bool = False) -> ActionRecord:
        """Store "maybe sent", the last thing before the bytes leave; a pump run's start counts for
        the cooldown in the same step. When neither ledger may take it nothing is sent, so the
        action is void."""
        now = self.clock.now()
        sent = record.model_copy(update={"state": ActionState.MAYBE_SENT, "sent_at": now})
        try:
            if starts_pump:
                with self.ledger.transaction():
                    self.cooldown.start(now)
                    self.ledger.update_action(sent)
            else:
                self.ledger.update_action(sent)
        except (Denied, NotRecorded) as error:
            refused = error if isinstance(error, Denied) else refusals.ledger_locked()
            self._void_denied(record, refused)
            raise
        self._publish([sent])
        return sent

    async def _send(self, record: ActionRecord) -> ActionRecord:
        sent = self._mark_sent(record)
        pump_off = sent.channel is Channel.PUMP and sent.planned_level == 0
        confirmed = False
        try:
            outcome = await self._write(sent.channel, sent.planned_level, sent.outlet)
            settled = self._settle(sent, outcome)
            confirmed = settled.state is ActionState.CONFIRMED
            return settled
        finally:  # also on a cancel, so nothing is awaited here
            if pump_off and not confirmed:
                self._last_pump_off_id = sent.request_id
                if rights.persons_pump_off_record(sent):  # the executor repeats it from now on
                    self._set_interlock(sent.request_id)

    async def _write(self, channel: Channel, level: int, outlet: int | None = None) -> Outcome:
        if outlet is not None:  # a power outlet switched by hand
            return await guarded(self.device.write_outlet(channel, outlet, level == 1))
        return await guarded(self.device.write(channel, level))

    def _settle(self, record: ActionRecord, outcome: Outcome) -> ActionRecord:
        update: dict[str, Any] = {
            "state": outcome.state,
            "error": outcome.error,
            "error_code": outcome.error_code,
            "error_params": dict(outcome.error_params),
        }
        if outcome.state is ActionState.CONFIRMED:
            update.update(confirmed_at=self.clock.now(), confirmed_level=record.planned_level)
        return self._save(record.model_copy(update=update))

    # --- the interlock and a locked ledger ------------------------------------------------------

    def ledger_locked(self) -> bool:
        """Another program holds the control ledger now. Asking writes what waits for it."""
        return not self.ledger.catch_up()

    def _clear_interlock(self) -> None:
        """The pump is confirmed off: settle its unknown actions and clear the interlock. With the
        ledger locked both stay as they are, until a pump-off confirmed after the lock."""
        try:
            with self.ledger.transaction():
                settled = self._settle_unknown(self.clock.now(), pump_only=True)
                self.ledger.set_flag(FLAG_INTERLOCK, False)
        except Denied:
            log.warning("the pump is off; the interlock stays while the control ledger is locked")
            return
        self._publish(settled)
