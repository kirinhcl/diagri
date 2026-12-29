"""Alerts when the light should be giving light but PPFD stays near 0
(design 2026-12-01-light-dark-alert).

Reads stored samples (never changes them) at most every CHECK_SECONDS. Informs only: it pauses
no stage and writes nothing to the device. The open alert is its only state, so its ``since_at``
survives a restart. Any lit sample after its start closes it, even one between two checks, so
its "at most {value} since {since_at}" stays true of the raw samples; a night with the lamp off
does not close it.
"""

from collections.abc import Callable

from growbridge.archive.clock import Clock
from growbridge.archive.store import Archive
from growbridge.observer.alerts import Alert, AlertBook, Scope
from growbridge.observer.frozen_watch import CHECK_SECONDS
from growbridge.observer.light_dark import (
    DURATION_SECONDS,
    FLOOR,
    LOOKBACK_SECONDS,
    MIN_LEVEL,
    WINDOW_SECONDS,
    LightPoint,
    dark_run,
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
        device_id: str | None = None,
    ):
        self.archive = archive
        self.book = book
        self.outlet = outlet  # the outlet switched with the light; None when not switched
        self.clock = clock
        self.device_id = device_id
        self._scope: Scope | None = None if device_id is None else ("device", device_id)
        self._checked_at: float | None = None
        self._read_until: float | None = None  # wall time of the last completed check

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
        alert = self._open_alert()
        points = self._series(self._read_from(alert, now), outlet)
        if alert is not None and not self._closed(alert, points):
            self._follow(alert, points, outlet)
        else:  # nothing open, or just closed: a dark run after the lit sample may open anew
            self._maybe_open(points, now, outlet)
        self._read_until = now

    def _read_from(self, alert: Alert | None, now: float) -> float:
        """The last WINDOW_SECONDS; while an alert is open, back to the last check (after a
        restart, to the alert's last raise) so no lit sample is missed; at most LOOKBACK."""
        start = now - WINDOW_SECONDS
        if alert is not None:
            seen = self._read_until if self._read_until is not None else alert.last_at
            start = min(start, seen)
        return max(start, now - LOOKBACK_SECONDS)

    def _closed(self, alert: Alert, points: list[LightPoint]) -> bool:
        """Resolves the alert when a lit sample came after its start: the light worked since."""
        since = _param(alert, "since_at")
        if any(p.kind == "lit" and (since is None or p.at > since) for p in points):
            if self._scope is None:
                self.book.resolve(KIND, KEY)
            else:
                self.book.resolve(KIND, KEY, self._scope)
            return True
        return False

    def _follow(self, alert: Alert, points: list[LightPoint], outlet: int | None) -> None:
        """Dark raises the alert again with its start kept; a read without evidence (the lamp
        off at night) leaves it as it is."""
        run = dark_run(points)
        if run is None:
            return
        since = _param(alert, "since_at")
        before = _param(alert, "value")
        value = run.max_ppfd if before is None else max(before, run.max_ppfd)
        self._raise(run.first_at if since is None else since, run.last_at, run.level, value, outlet)

    def _maybe_open(self, points: list[LightPoint], now: float, outlet: int | None) -> None:
        run = dark_run(points)
        if run is not None and run.open_start:  # it may have begun before the samples read
            run = dark_run(self._series(now - LOOKBACK_SECONDS, outlet))
        if run is not None and run.last_at - run.first_at >= DURATION_SECONDS:
            self._raise(run.first_at, run.last_at, run.level, run.max_ppfd, outlet)

    def _series(self, since: float, outlet: int | None) -> list[LightPoint]:
        points = (
            self.archive.light_points(since)
            if self.device_id is None
            else self.archive.light_points(since, device_id=self.device_id)
        )
        return light_series(points, outlet)

    def _open_alert(self) -> Alert | None:
        for alert in self.book.open():
            if (
                alert.kind == KIND
                and alert.key == KEY
                and (self._scope is None or alert.scope == self._scope)
            ):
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
        params = {
            "sensor": "ppfd",
            "value": value,
            "level": level,
            "since_at": since_at,
            "channel": "light",
            "outlet": outlet,
            "min_level": MIN_LEVEL,
            "floor": FLOOR,
            "duration_seconds": DURATION_SECONDS,
        }
        if self._scope is None:
            self.book.raise_alert(KIND, KEY, "critical", message, code="light_dark", params=params)
        else:
            self.book.raise_alert(
                KIND, KEY, "critical", message, self._scope, code="light_dark", params=params
            )
