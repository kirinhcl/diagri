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
MINUTES_LOOKED_AT = 25 * 60  # of an outage, for due actions: the longest day there is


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

    def steady(self) -> bool:
        """Is the wall clock trusted, and does it still agree with the last trusted time? Only
        looks: a tick that may not call ``observe`` sees a step here without using it up."""
        at = self.carried()
        if at is None or not self.trusted or not self._clock.synced:
            return False
        return abs(self._clock.now() - at) <= CLOCK_JUMP_SECONDS


class Outage(Model):
    start_mono: float
    started_at: float | None  # best known UTC time when the drop was noticed
    seconds: float
    ended_at: float | None  # when the link was seen up again; None while the clock was not trusted


class LinkWatch:
    """Notices drops and reconnections; every outage is measured on the monotonic clock.

    It is told the link state in every tick, also in one that fails, and keeps each finished
    outage until a tick has handled it (``settle``).
    """

    def __init__(self, trust: ClockTrust) -> None:
        self._trust = trust
        self._down: tuple[float, float | None] | None = None
        self._unknown: tuple[float, float | None] | None = None  # unreadable since, link was up
        self._stage: tuple[str, float] | None = None  # the last stage read, first seen when
        self._dated = False  # its start time can be compared: the clock was steady around it
        self._steady = True  # the clock, in every tick from the last that read the stage
        self.ended: tuple[Outage, ...] = ()  # finished and not handled yet, oldest first

    def observe(
        self, connected: bool | None, mono: float, stage: StageRuntime | None, read: bool
    ) -> None:
        """``connected`` ``None``: the state could not be read. That alone is no outage, but next
        to one it counts as down: the outage starts at the first such tick and ends when the link
        is seen up, so it is measured too long rather than too short. ``read``: the stage could
        be read, so ``stage`` ``None`` means there is none."""
        steady = self._trust.steady()
        self._steady = self._steady and steady
        at = self._trust.carried()
        if stage is not None and (self._stage is None or self._stage[0] != stage.stage_id):
            started = stage.started_at  # after the time it is first seen: from a wrong clock
            possible = None not in (started, at) and started <= at + CLOCK_JUMP_SECONDS
            self._stage, self._dated = (stage.stage_id, mono), self._steady and possible
        if read:
            # A stage first seen later is committed after this tick. Its start time can be a little
            # older: a start reads the clock, then waits for the hand-overs before it commits.
            self._steady = steady
        if connected is None:
            if self._down is None and self._unknown is None:
                self._unknown = (mono, at)
            return
        if not connected:
            self._down = self._down or self._unknown or (mono, at)
        elif self._down is not None:
            start, started_at = self._down
            outage = Outage(
                start_mono=start,
                started_at=started_at,
                seconds=mono - start,
                ended_at=at if self._trust.trusted else None,
            )
            self.ended, self._down = (*self.ended, outage), None
        self._unknown = None

    def ended_during(self, stage: StageRuntime) -> tuple[Outage, ...]:
        """The finished outages without those that were surely over before the stage started: no
        tick had seen the stage by then, and the clock was trusted then, now and in every tick
        the stage can have started around, so that its start and the outage's end are times of
        the same clock. A trusted clock may still have moved by ``CLOCK_JUMP_SECONDS``, so an
        outage that ended less than that before the start counts too. Anything unknown proves
        nothing: the outage then counts."""
        started, seen = stage.started_at, self._stage
        known = seen is not None and seen[0] == stage.stage_id and self._dated
        if started is None or not known or not self._trust.trusted:
            return self.ended
        return tuple(
            outage
            for outage in self.ended
            if outage.start_mono + outage.seconds > seen[1]
            or outage.ended_at is None
            or outage.ended_at >= started - CLOCK_JUMP_SECONDS
        )

    def settle(self) -> tuple[Outage, ...]:
        """A tick has handled every finished outage: return and forget them."""
        ended, self.ended = self.ended, ()
        return ended


def total_seconds(outages: Sequence[Outage]) -> float:
    return sum(outage.seconds for outage in outages)


def _level_changed(sheet: RunSheet, outage: Outage, now: float, mono: float) -> bool:
    """Did the scheduled levels change during the outage, also when they changed back, or are
    they different now? The outage is placed on the clock as it reads now, so a clock step an
    operator has acknowledged since cannot hide a switch; ``started_at``, the time the executor
    was following when the link dropped, counts as well."""
    expected = sheet.expected_levels(now)
    if outage.started_at is not None and sheet.expected_levels(outage.started_at) != expected:
        return True
    start = now - (mono - outage.start_mono)
    # actions are due on whole minutes and repeat daily: one look a minute misses no switch
    minutes = min(int(outage.seconds // 60), MINUTES_LOOKED_AT)
    looks = (start + 60 * minute for minute in range(minutes + 1))
    return any(sheet.expected_levels(at) != expected for at in (*looks, start + outage.seconds))


def outage_reasons(
    sheet: RunSheet,
    outages: Sequence[Outage],
    now: float | None,
    mono: float,
    unsettled: bool,
    differs: bool,
) -> tuple[str, ...]:
    """Which of the §7.7 conditions hold; an empty tuple means the outages do not matter.

    ``now`` and ``mono`` are the same moment on both clocks. Several outages no tick could handle
    in between are judged together: a due action in any of them counts, and so does the total
    time the link was down.
    """
    reasons = []
    if now is not None and any(_level_changed(sheet, outage, now, mono) for outage in outages):
        reasons.append("due_action")
    if differs:
        reasons.append("device_differs")
    if unsettled:
        reasons.append("unknown_result")
    if total_seconds(outages) > sheet.sampling.max_gap_seconds:
        reasons.append("gap_too_long")
    return tuple(reasons)
