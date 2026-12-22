"""Sending one accepted action to the device and recording what came of it.

``ControlService`` inherits these; they use its device, clock, ``_save``, ``_last_pump_off_id`` and
``_set_interlock``. A person's pump-off that ends unconfirmed, or is cut off, sets the interlock:
the executor then sends its own until that one is confirmed.
"""

from typing import Any

from growbridge.archive.models import ActionRecord, ActionState, Channel
from growbridge.control import rights
from growbridge.control.device import Outcome, guarded


class ActionSending:
    async def _send(self, record: ActionRecord) -> ActionRecord:
        update = {"state": ActionState.MAYBE_SENT, "sent_at": self.clock.now()}
        sent = self._save(record.model_copy(update=update))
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
