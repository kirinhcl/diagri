"""Sending one accepted action to the device and recording what came of it.

``ControlService`` inherits these; they use its device, clock, ledger and cooldown. A person's
pump-off that ends unconfirmed, or is cut off, sets the interlock: the executor then sends its own
until that one is confirmed.
"""

from typing import Any

from growbridge.archive.models import ActionRecord, ActionState, Channel
from growbridge.control import refusals, rights
from growbridge.control.device import Outcome, guarded
from growbridge.control.late_facts import stops_water
from growbridge.control.late_ledger import NotRecorded
from growbridge.control.priority_gate import URGENT
from growbridge.control.pump_off import Held
from growbridge.ports import Denied


class ActionSending:
    def _mark_sent(self, record: ActionRecord, starts_pump: bool = False) -> ActionRecord:
        """Store "maybe sent", the last thing before the bytes leave; a pump run's start counts for
        the cooldown in the same step. When neither ledger may take it nothing is sent, so the
        action is void."""
        sent = self._as_sent(record)
        try:
            if starts_pump:
                with self.ledger.transaction():
                    self.cooldown.store(self.clock.now())
                    self.ledger.update_action(sent)
                self.cooldown.began()  # only now: a step that failed is no start
            else:
                self.ledger.update_action(sent)
        except (Denied, NotRecorded) as error:
            refused = error if isinstance(error, Denied) else None
            refused = refused or refusals.ledger_refusal(error.__cause__)
            self._void_denied(record, refused or refusals.ledger_unwritable())
            raise
        self._publish([sent])
        return sent

    def _as_sent(self, record: ActionRecord) -> ActionRecord:
        update = {"state": ActionState.MAYBE_SENT, "sent_at": self.clock.now()}
        return record.model_copy(update=update)

    async def _send(self, record: ActionRecord, held: Held | None = None) -> ActionRecord:
        """``held``: the errors a pump-off has met on its way here; they are raised after it."""
        held = held or Held()
        if stops_water(record):  # not even a mistake of the program holds it back
            sent = held.run(lambda: self._mark_sent(record)) or self._as_sent(record)
        else:
            sent = self._mark_sent(record)
        pump_off = sent.channel is Channel.PUMP and sent.planned_level == 0
        confirmed = False
        try:
            outcome = await self._write(sent.channel, sent.planned_level, sent.outlet)
            settled = self._settle(sent, outcome)
            confirmed = settled.state is ActionState.CONFIRMED
            held.raise_first()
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

    async def writes_ended(self) -> None:
        """Return once no write is under way or queued: the gate is held through a write and its
        read-back. Cancelling the waiter leaves the writes alone."""
        while self.gate.locked():
            async with self.gate.acquire(URGENT):  # passed on at once, to the next in the queue
                pass

    def ledger_locked(self) -> bool:
        """The control ledger cannot be written now: another program holds it, the disk is full or
        the file is damaged. Asking writes what waits for it."""
        return not self.ledger.catch_up()
