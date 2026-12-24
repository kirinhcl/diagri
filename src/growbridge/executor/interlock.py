"""How often the executor sends the interlock's pump-off.

The interlock can outlive a confirmed pump-off: while the old write path is not confirmed stopped,
an old switch-on may still be queued, and while another program holds the control ledger's lock,
the interlock cannot be cleared. The pump-off is then repeated every ``REPEAT_SECONDS``
instead of on every tick, and only while everything still speaks for the pump being off. Whatever
is unknown, unreadable or new sends it at once. Leaving one out is never evidence of anything: it
confirms nothing, clears nothing and reports nothing.
"""

import logging
from typing import Any, NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.models import ActionState
from growbridge.ports import ControlPort, Denied

log = logging.getLogger(__name__)

REPEAT_SECONDS = 30.0  # counted from when the confirmed pump-off was sent
# The status that shows the pump off may be at most this old: it bounds how long a pump switched
# on by an old queued write could go unseen, whatever the pace at which the device reports.
SEEN_SECONDS = 5.0


class _Confirmed(NamedTuple):
    """The last pump-off sent from here, confirmed, and what it rests on."""

    at: float  # monotonic time it was sent
    request_id: str
    link: Any  # the link it went over
    cycle_end: float | None  # the last pump run that had ended before it was sent


class InterlockPumpOff:
    def __init__(self, control: ControlPort, clock: Clock):
        self._control = control
        self._clock = clock
        self._last: _Confirmed | None = None  # None: the next step sends it

    def forget(self) -> None:
        """Something spoke against the last pump-off: the next step sends it again."""
        self._last = None

    def due(self) -> bool:
        """Whether the interlock asks for the pump-off now. Raises when the interlock itself
        cannot be read, and then remembers nothing: the next one is sent without waiting."""
        last, self._last = self._last, None
        if not self._control.interlocked():
            return False
        self._last = last
        try:
            return not self._stands()
        except Exception:  # a check that fails never holds the pump-off back
            log.exception("could not tell whether the last pump-off still stands; sending it")
            return True

    async def send(self) -> bool:
        """Send the pump-off: True when it was confirmed. One that raises was not confirmed."""
        self._last = None  # also when the call below raises
        before = self._before()
        try:
            confirmed = await self._control.pump_off()
        except Denied:
            return False
        if confirmed and before is not None:
            try:
                self._remember(*before)
            except Exception:
                log.exception("could not note the confirmed pump-off; the next tick sends it again")
        return confirmed

    def _before(self) -> tuple[float, Any, float | None] | None:
        """The time, the link and the last run's end, taken before the pump-off is sent: what
        changes while it is under way counts as new. None when they cannot be read."""
        control = self._control
        try:
            return self._clock.monotonic(), control.pump_reading().link, control.last_cycle_end()
        except Exception:
            log.exception("could not note what the pump-off rests on; the next tick sends it again")
            return None

    def _remember(self, at: float, link: Any, cycle_end: float | None) -> None:
        request_id = self._control.last_pump_off_id()
        record = None if request_id is None else self._control.receipt(request_id)
        if record is None or record.state is not ActionState.CONFIRMED:
            return  # another pump-off came after it, not confirmed (yet)
        self._last = _Confirmed(at, record.request_id, link, cycle_end)

    def _stands(self) -> bool:
        """Whether the last pump-off was confirmed a short while ago and nothing has spoken
        against it since."""
        last, control, now = self._last, self._control, self._clock.monotonic()
        if last is None or now - last.at >= REPEAT_SECONDS:
            return False
        if control.transport_stopped() and not control.ledger_locked():
            return False  # the next confirmed pump-off clears the interlock
        if not control.connected() or control.irrigating():
            return False
        if control.last_pump_off_id() != last.request_id:
            return False
        if control.last_cycle_end() != last.cycle_end:
            return False  # a pump run ended since: it may have set the interlock again
        reading = control.pump_reading()
        if reading.link is None or reading.link is not last.link:
            return False  # the link was lost and made again
        return reading.on is False and now - reading.mono <= SEEN_SECONDS
