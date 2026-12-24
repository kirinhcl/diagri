"""The pump-off the edge holds for the run in flight (design 6.3).

On an SSH edge (``transport.guard_required``) every pump run is guarded. Before the pump is
switched on, the edge is handed the exact pump-off that ends the run (``Bridge.arm_pump_off``);
if its session with the server ends, the edge sends that command by itself. A run whose guard
cannot be armed does not start, and neither does one whose guard lived on a session that ended
before the pump was switched on. The guard is dropped once the pump is confirmed off and kept
while it is not: the edge then switches the pump off when the session ends. The edge holds one
command, so one run holds the guard at a time: from its arm to its end another run is refused.

The edge reports what it sent when the next session connects. ``take_events`` records each
report once as the control event ``edge_pump_off`` and only then lets the edge forget it. Its
detail: ``request_id``, ``at`` (the edge's clock), ``received_at`` (the server's), ``sent``
(None: a log line the edge could not read), ``error`` and ``after_confirmed_off``. The last is
True when the guard of that run could not be dropped after the pump was known to be off (the
control event ``edge_guard_left_armed``): such a pump-off ended no run.
"""

import logging
import math
from typing import Any

from growbridge.archive.clock import Clock
from growbridge.control import refusals
from growbridge.control.ledger import Ledger
from growbridge.ports import PUMP_OFF_MAY_BE_ARMED, Denied
from growbridge.service import Bridge

log = logging.getLogger(__name__)

EVENT = "edge_pump_off"
LEFT_ARMED = "edge_guard_left_armed"
ERROR_LIMIT = 500  # characters of the edge's error text that are kept


class PumpGuard:
    def __init__(self, bridge: Bridge, ledger: Ledger, clock: Clock):
        self._bridge = bridge
        self._ledger = ledger
        self._clock = clock
        self._run: str | None = None  # the run holding the guard, from its arm to its end
        self._armed: tuple[Any, str] | None = None  # the session holding a pump-off, its run

    async def arm(self, request_id: str, device_id: str) -> None:
        """Arm the edge for run ``request_id``; raises ``irrigation_running`` while another run
        holds the guard and ``edge_guard_unavailable`` when the edge did not take it. An arm
        whose answer was lost, or that was cancelled, keeps the pump-off the edge may hold on
        record (never held by the run) for the next confirmed pump-off or run end to drop.
        Nothing to do for a transport that owns its radio."""
        transport = self._bridge.transport
        if transport is None or not transport.guard_required:
            return
        if self._run is not None:
            raise refusals.irrigation_running(device_id)
        self._run, armed = request_id, False
        try:
            result = await self._bridge.arm_pump_off(request_id)
            if result == PUMP_OFF_MAY_BE_ARMED:  # its answer was lost: the edge may hold it,
                self._armed = (transport, request_id)  # so it stays known like a cancelled arm
            armed = result is True and self._bridge.transport is transport
        except Exception:
            log.exception("arming the edge's pump-off for %s failed", request_id)
        except BaseException:  # cancelled: the edge may hold it, so it stays known and is
            self._armed = (transport, request_id)  # dropped with the next confirmed pump-off
            raise
        finally:
            if not armed:
                self._run = None
        if not armed:
            raise refusals.edge_guard_unavailable()
        self._armed = (transport, request_id)

    def holds(self, request_id: str) -> bool:
        """Whether run ``request_id`` may switch the pump on: its pump-off lives on the session
        the bridge uses now (always, for a transport that owns its radio). A pump-off kept from
        an arm that was refused or cancelled is never held: that run does not hold the guard."""
        transport = self._bridge.transport
        if transport is not None and not transport.guard_required:
            return True
        armed = self._armed
        held = armed is not None and armed[0] is transport and armed[1] == request_id
        return held and self._run == request_id

    async def end(self, request_id: str, keep: bool) -> None:
        """Run ``request_id`` is over: drop its pump-off, or ``keep`` it while the pump is not
        confirmed off."""
        if self._run != request_id:
            return
        self._run = None
        if not keep:
            await self._drop()

    async def drop_kept(self) -> None:
        """The pump was confirmed off with no run in flight: a pump-off kept from a run whose
        off was not confirmed may go. A run in flight keeps its own until it ends."""
        if self._run is None:
            await self._drop()

    async def _drop(self) -> None:
        """The pump is off (confirmed, or never switched on): the edge may forget its pump-off.
        One it may still send is marked, so that its report is known to have ended no run."""
        armed, self._armed = self._armed, None
        if armed is None or armed[0] is not self._bridge.transport:
            return  # nothing held, or its session ended and the edge sent it then
        try:
            if await self._bridge.disarm_pump_off():
                return
        except BaseException:  # cancelled: the edge may still hold it, so it stays known
            if self._armed is None:
                self._armed = armed
            raise
        log.warning("the edge may still send the pump-off of %s after the pump is off", armed[1])
        self._ledger.event(LEFT_ARMED, {"request_id": armed[1]}, self._clock.now())

    def recorded(self) -> tuple[dict[str, Any], ...]:
        """Every report ever recorded, oldest first: what a restarted runtime replays."""
        return tuple(self._ledger.events(EVENT))

    async def take_events(self) -> tuple[dict[str, Any], ...]:
        """The edge's new reports, each recorded once before the edge is told to forget them.
        While the control ledger is locked none is taken: the edge keeps them for a later call."""
        transport = self._bridge.transport
        reported = tuple(transport.edge_events) if transport is not None else ()
        if not reported:
            return ()
        now, new = self._clock.now(), []
        try:
            with self._ledger.transaction():
                seen = {_key(detail) for detail in self._ledger.events(EVENT)}
                left = {detail.get("request_id") for detail in self._ledger.events(LEFT_ARMED)}
                for raw in reported:
                    event = _clean(raw, now, left)
                    if _key(event) not in seen:
                        seen.add(_key(event))
                        self._ledger.event(EVENT, event, now)
                        new.append(event)
        except Denied:  # the ledger is locked
            return ()
        if transport.connected:  # otherwise the next session reports them again
            try:
                await transport.ack_events()
            except Exception as error:
                log.warning("the edge keeps its recorded pump-off reports: %s", error)
        return tuple(new)


def _clean(raw: Any, received_at: float, left: set[Any]) -> dict[str, Any]:
    """A report as recorded: each value of the edge's only when it has the expected type."""
    item = raw if isinstance(raw, dict) else {}
    request_id = item.get("request_id") if isinstance(item.get("request_id"), str) else None
    at = item.get("at")
    usable = isinstance(at, int | float) and not isinstance(at, bool) and math.isfinite(at)
    sent = item.get("sent") if isinstance(item.get("sent"), bool) else None
    error = item.get("error")
    return {
        "request_id": request_id,
        "at": float(at) if usable else None,
        "sent": sent,
        "error": None if error is None else str(error)[:ERROR_LIMIT],
        "received_at": received_at,
        "after_confirmed_off": request_id is not None and request_id in left,
    }


def _key(event: dict[str, Any]) -> tuple[Any, ...]:
    """The same report twice (an edge that lost power before it forgot) has the same key; a
    line with no time is told apart by its text."""
    if event.get("at") is None:
        return (event.get("request_id"), None, event.get("error"))
    return (event.get("request_id"), event.get("at"))
