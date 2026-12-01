"""Alerts when the light should be giving light but PPFD stays near 0
(design 2026-12-01-light-dark-alert).

Reads stored samples (never changes them) at most every CHECK_SECONDS. Informs only: it pauses
no stage and writes nothing to the device. The open alert is its only state, so its ``since_at``
survives a restart; only a lit sample closes it, so a night with the lamp off does not.
"""

from collections.abc import Callable

from growbridge.archive.clock import Clock
from growbridge.archive.store import Archive
from growbridge.observer.alerts import Alert, AlertBook
from growbridge.observer.frozen_watch import CHECK_SECONDS
from growbridge.observer.light_dark import (
    DURATION_SECONDS,
    FLOOR,
    LOOKBACK_SECONDS,
    MIN_LEVEL,
    WINDOW_SECONDS,
    LightPoint,
    dark_run,
    latest_evidence,
    light_series,
)

__all__ = ["CHECK_SECONDS", "KEY", "KIND", "LightWatch"]

KIND = "light_dark"
KEY = "light"


def _param(alert: Alert, name: str) -> float | None:
    value = (alert.params or {}).get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


class LightWatch:
    def __init__(
        self,
        archive: Archive,
        book: AlertBook,
        outlet: Callable[[], int | None],
        clock: Clock,
    ):
        self.archive = archive
        self.book = book
        self.outlet = outlet  # the outlet switched with the light; None when not switched
        self.clock = clock
        self._checked_at: float | None = None

    async def tick(self) -> bool:
        """True when a check ran to completion; False when skipped because one ran recently."""
        mono = self.clock.monotonic()
        if self._checked_at is not None and mono - self._checked_at < CHECK_SECONDS:
            return False
        self._checked_at = mono
        self._check()
        return True

    def _check(self) -> None:
        outlet = self.outlet()
        now = self.clock.now()
        points = self._series(now - WINDOW_SECONDS, outlet)
        alert = self._open_alert()
        if alert is not None:
            self._follow(alert, points, outlet)
            return
        run = dark_run(points)
        if run is not None and run.open_start:  # it may have begun before the window
            run = dark_run(self._series(now - LOOKBACK_SECONDS, outlet))
        if run is not None and run.last_at - run.first_at >= DURATION_SECONDS:
            self._raise(run.first_at, run.last_at, run.level, run.max_ppfd, outlet)

    def _follow(self, alert: Alert, points: list[LightPoint], outlet: int | None) -> None:
        """Only evidence counts: lit closes the alert, dark raises it again with its start kept,
        and a window without either (the lamp off at night) leaves it as it is."""
        latest = latest_evidence(points)
        if latest is None:
            return
        if latest.kind == "lit":
            self.book.resolve(KIND, KEY)
            return
        run = dark_run(points)
        if run is None:  # not reached: the latest evidence is dark
            return
        since = _param(alert, "since_at")
        before = _param(alert, "value")
        value = run.max_ppfd if before is None else max(before, run.max_ppfd)
        self._raise(run.first_at if since is None else since, run.last_at, run.level, value, outlet)

    def _series(self, since: float, outlet: int | None) -> list[LightPoint]:
        return light_series(self.archive.light_points(since), outlet)

    def _open_alert(self) -> Alert | None:
        for alert in self.book.open():
            if alert.kind == KIND and alert.key == KEY:
                return alert
        return None

    def _raise(
        self, since_at: float, last_at: float, level: int, value: float, outlet: int | None
    ) -> None:
        minutes = (last_at - since_at) / 60
        message = (
            f"Light at {level}% but PPFD at most {value:g} µmol/m²/s for {minutes:.0f} min."
            " Check the lamp's power and outlet, that the dimmer cable is in LIGHT (not LIGHT2),"
            " and the PPFD probe's cover and position."
        )
        self.book.raise_alert(
            KIND,
            KEY,
            "critical",
            message,
            code="light_dark",
            params={
                "sensor": "ppfd",
                "value": value,
                "level": level,
                "since_at": since_at,
                "channel": "light",
                "outlet": outlet,
                "min_level": MIN_LEVEL,
                "floor": FLOOR,
                "duration_seconds": DURATION_SECONDS,
            },
        )
