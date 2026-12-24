"""The time since the last pump run started, which a step of the wall clock does not change.

It is counted on the monotonic clock. That clock means nothing to another process, so the start is
also stored as wall time, and a new process reads that once, when it starts up. A stored start that
lies in the future (the clock was set back meanwhile) counts as "just now": how long ago it really
was is unknown, so the pump waits one full cooldown, never more.
"""

from growbridge.archive.clock import Clock
from growbridge.control.ledger import META_LAST_IRRIGATION, Ledger


class PumpCooldown:
    def __init__(self, ledger: Ledger, clock: Clock):
        self._ledger = ledger
        self._clock = clock
        self._started: float | None = None  # monotonic; None: no start known to this process

    def store(self, now: float) -> None:
        """A pump run is about to start; ``now`` is its wall time, stored for the next process.
        Only ``began`` makes it count here: the step it is stored in may still fail."""
        self._ledger.set_meta(META_LAST_IRRIGATION, str(now))

    def began(self) -> None:
        """The start is stored. Nothing may be awaited between the two."""
        self._started = self._clock.monotonic()

    def recall(self) -> None:
        """Take the stored start over, unless this process already knows one."""
        if self._started is not None:
            return
        stored = self._ledger.meta(META_LAST_IRRIGATION)
        if stored:
            ago = max(0.0, self._clock.now() - float(stored))
            self._started = self._clock.monotonic() - ago

    def elapsed(self) -> float | None:
        """Seconds since the last run started; None when there was none."""
        self.recall()
        return None if self._started is None else self._clock.monotonic() - self._started
