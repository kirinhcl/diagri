"""How often the executor sends the interlock's pump-off.

The interlock can outlive a confirmed pump-off: while the old write path is not confirmed stopped,
an old switch-on may still be queued. The pump-off is then repeated every ``REPEAT_SECONDS``
instead of on every tick, and only while everything still speaks for the pump being off. Whatever
is unknown, unreadable or new sends it at once. Leaving one out is never evidence of anything: it
confirms nothing, clears nothing and reports nothing.
"""

from typing import Any, NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.models import ActionState
from growbridge.ports import ControlPort, Denied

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

    async def step(self) -> bool | None:
        """Send the pump-off when the interlock asks for it: True when it was confirmed, False
        when it was not, None when none was sent."""
        control = self._control
        if not control.interlocked():
            self._last = None
            return None
        if self._stands():
            return None
        self._last = None  # also when the call below raises
        # taken before it is sent: what changes while it is under way counts as new
        at, link = self._clock.monotonic(), control.pump_reading().link
        cycle_end = control.last_cycle_end()
        try:
            confirmed = await control.pump_off()
        except Denied:
            return False
        if confirmed:
            self._remember(at, link, cycle_end)
        return confirmed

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
        if control.transport_stopped():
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
