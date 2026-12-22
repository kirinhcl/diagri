"""Clock trust and link outages for the executor (spec 7.7).

``ClockTrust`` decides whether wall time may drive calendar actions; when it may not, the last
trusted wall time plus elapsed monotonic time stands in for it. ``LinkWatch`` measures how long
the BLE link was down, and ``outage_reasons`` applies the four conditions that make an outage
affect the run.
"""

from collections.abc import Sequence

from growbridge.archive.clock import Clock
from growbridge.archive.models import Model, RunSheet
from growbridge.ports import StageRuntime

CLOCK_JUMP_SECONDS = 5.0  # wall time may differ this much from monotonic time between ticks


class ClockTrust:
    """Wall time is trusted while the host says it is synchronised and it has not stepped."""

    def __init__(self, clock: Clock):
        self._clock = clock
        self._anchor: tuple[float, float] | None = None  # (wall, monotonic) of the last trust
        self._last: tuple[float, float] | None = None
        self._was_synced = clock.synced
        self._suspect = False
        self.trusted = False

    def observe(self) -> bool:
        """Call once per tick, before using ``now``."""
        wall, mono, synced = self._clock.now(), self._clock.monotonic(), self._clock.synced
        if synced and not self._was_synced:
            self._suspect = False  # the host reports a fresh synchronisation
        self._was_synced = synced
        if synced and self._last is not None:
            drift = (wall - self._last[0]) - (mono - self._last[1])
            self._suspect = self._suspect or abs(drift) > CLOCK_JUMP_SECONDS
        self._last = (wall, mono)
        self.trusted = synced and not self._suspect
        if self.trusted:
            self._anchor = (wall, mono)
        return self.trusted

    def accept(self) -> None:
        """An operator has checked the host clock: forget the step seen earlier.

        The last observation is kept, so a step since the previous tick is still noticed, and
        the host's own ``synced`` flag is not overridden.
        """
        self._suspect = False

    def now(self) -> float | None:
        """Best known UTC time, or ``None`` when no trusted time has ever been seen."""
        if self.trusted:
            return self._clock.now()
        return self.carried()

    def carried(self) -> float | None:
        """The last trusted time plus the time elapsed since. Unlike ``now`` it is also safe in a
        tick that did not call ``observe``: a clock step nobody noticed yet does not enter it."""
        if self._anchor is None:
            return None
        return self._anchor[0] + (self._clock.monotonic() - self._anchor[1])


class Outage(Model):
    start_mono: float
    started_at: float | None  # trusted UTC time when the drop was noticed
    seconds: float
    ended_at: float | None  # trusted UTC time when the link was seen up again


class LinkWatch:
    """Notices drops and reconnections; every outage is measured on the monotonic clock.

    It is told the link state in every tick, also in one that fails, and keeps each finished
    outage until a tick has handled it (``settle``).
    """

    def __init__(self) -> None:
        self._down: tuple[float, float | None] | None = None
        self._unknown: tuple[float, float | None] | None = None  # unreadable since, link was up
        self.ended: tuple[Outage, ...] = ()  # finished and not handled yet, oldest first

    def observe(self, connected: bool | None, mono: float, trusted_now: float | None) -> None:
        """``None``: the state could not be read. That alone is no outage, but next to one it
        counts as down: the outage starts at the first such tick and ends when the link is seen
        up, so it is measured too long rather than too short."""
        if connected is None:
            if self._down is None and self._unknown is None:
                self._unknown = (mono, trusted_now)
            return
        if not connected:
            self._down = self._down or self._unknown or (mono, trusted_now)
        elif self._down is not None:
            start, at = self._down
            outage = Outage(
                start_mono=start, started_at=at, seconds=mono - start, ended_at=trusted_now
            )
            self.ended, self._down = (*self.ended, outage), None
        self._unknown = None

    def ended_during(
        self, stage: StageRuntime, seen_mono: float, clock_trusted: bool
    ) -> tuple[Outage, ...]:
        """The finished outages without those that were surely over before the stage started.
        ``seen_mono``: when the executor first saw the stage as it is now. An unknown time or an
        untrusted clock proves nothing: the outage then counts."""
        started = stage.started_at
        if started is None or not clock_trusted:
            return self.ended
        return tuple(
            outage
            for outage in self.ended
            if outage.start_mono + outage.seconds > seen_mono
            or outage.ended_at is None
            or outage.ended_at > started
        )

    def settle(self) -> tuple[Outage, ...]:
        """A tick has handled every finished outage: return and forget them."""
        ended, self.ended = self.ended, ()
        return ended


def total_seconds(outages: Sequence[Outage]) -> float:
    return sum(outage.seconds for outage in outages)


def outage_reasons(
    sheet: RunSheet, outages: Sequence[Outage], now: float | None, unsettled: bool, differs: bool
) -> tuple[str, ...]:
    """Which of the §7.7 conditions hold; an empty tuple means the outages do not matter.

    Several outages no tick could handle in between are judged together: a due action in any of
    them counts, and so does the total time the link was down. An outage without ``started_at``
    has no due action: no trusted time was known yet, so the executor had not followed the
    schedule before it either.
    """
    reasons = []
    starts = [outage.started_at for outage in outages if outage.started_at is not None]
    if now is not None:
        expected = sheet.expected_levels(now)
        if any(sheet.expected_levels(start) != expected for start in starts):
            reasons.append("due_action")
    if differs:
        reasons.append("device_differs")
    if unsettled:
        reasons.append("unknown_result")
    if total_seconds(outages) > sheet.sampling.max_gap_seconds:
        reasons.append("gap_too_long")
    return tuple(reasons)
