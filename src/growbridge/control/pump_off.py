"""The pump-offs that wait for no record: the interlock's and the watchdog's (``pump_off``) and an
operator's, which needs no write right (design 2026-12-22-operator-pump-off-always).

``ControlService`` inherits these. Each step around the command may fail: the ledger can be full,
damaged or unreadable, and there can be a mistake in the program. None of that holds the command
back. A ledger that cannot be used is worked around (``late_ledger``); any other error is kept by
``Held`` and raised once the command is out, so that it is not overlooked.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import TypeVar

from growbridge.archive.db import cannot_write
from growbridge.archive.ids import content_digest, new_id
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.control import refusals, rights
from growbridge.control.device import Outcome
from growbridge.control.ledger import (
    FLAG_INTERLOCK,
    INTERLOCK,
    PUMP_OFF,
    # the end code of a pump run that a pump-off ended, and the event an operator's leaves
    PUMP_OFF_COMMAND,
)
from growbridge.control.priority_gate import URGENT
from growbridge.ports import Denied, PumpOffRequest, PumpOffTrigger

log = logging.getLogger(__name__)
T = TypeVar("T")

PUMP_OFF_TRIES = 2


class Held:
    """The first mistake of the program met on a pump-off's way, kept until it is sent."""

    def __init__(self) -> None:
        self.error: Exception | None = None

    def run(self, step: Callable[[], T]) -> T | None:
        """What ``step`` returns, or None when it failed. Only a refusal is raised at once."""
        try:
            return step()
        except Denied:
            raise
        except Exception as error:
            log.exception("a pump-off goes on although a step around it failed")
            if cannot_write(error) is None and self.error is None:
                self.error = error
            return None

    def raise_first(self) -> None:
        if self.error is not None:
            raise self.error


class PumpOffs:
    _host_known: bool | None = None  # as last read by this process: is this the write host?

    def host_registered(self) -> bool:
        self._host_known = self.ledger.host_of(self.device_id) == self.host_id
        return self._host_known

    def _require_host_for_pump_off(self) -> None:
        """The registered write host only. While the ledger cannot be read, what this process read
        last counts; one that never read it sends nothing."""
        try:
            registered = self.host_registered()
        except Exception:
            if self._host_known is None:
                raise
            log.exception("the write host could not be read; it was read before")
            registered = self._host_known
        if not registered:
            raise refusals.not_write_host(self.device_id)

    # --- the interlock's and the watchdog's ---------------------------------------------------

    async def pump_off(self, trigger: PumpOffTrigger = "interlock") -> bool:
        """Dedicated interlock path: only the pump outlet, only off, usable while paused.

        It is recorded in the ledger under the system right 0 (trigger ``interlock`` or
        ``watchdog``) and links the pump action it follows through ``supersedes``."""
        self._require_host_for_pump_off()
        self._end_cycle(f"pump switched off ({trigger})", code=f"pump_off_{trigger}", waiting=True)
        if not self.bridge.connected:  # no write, but no accepted run may switch the pump on
            return False
        held, now = Held(), self.clock.now()
        record = ActionRecord(
            request_id=new_id("pumpoff"),
            state=ActionState.MAYBE_SENT,
            channel=Channel.PUMP,
            planned_level=0,
            right_number=0,
            right_kind=RightKind.PROTECTION,
            trigger=trigger,
            created_at=now,
            sent_at=now,
            supersedes=held.run(self._unknown_pump_action),
        )
        self._last_pump_off_id = record.request_id
        held.run(lambda: self._save(record, "system:pump_off"))
        outcome = await self._switch_pump_off()
        held.run(lambda: self._settle(record, outcome))
        # after a mistake of the program the next one decides: this one is raised, clears no
        # interlock and is no evidence for a stage
        confirmed = outcome.state is ActionState.CONFIRMED and held.error is None
        detail = {"confirmed": confirmed, "trigger": trigger, "request_id": record.request_id}
        held.run(lambda: self.ledger.event(PUMP_OFF, detail, self.clock.now()))
        if not confirmed:
            self._last_pump_off_id = record.request_id  # also over a later one, confirmed before it
            held.run(lambda: self._set_interlock(record.request_id))
            held.raise_first()
            return False
        if held.run(self.transport_stopped):
            held.run(self._clear_interlock)
        await self.guard.drop_kept()
        held.raise_first()
        return True

    async def _switch_pump_off(self) -> Outcome:
        outcome = Outcome(ActionState.UNKNOWN, "no attempt", error_code="pump_off_unconfirmed")
        for attempt in range(PUMP_OFF_TRIES):
            outcome = await self._write(Channel.PUMP, 0)
            if outcome.state is ActionState.CONFIRMED:
                break
            if attempt + 1 < PUMP_OFF_TRIES:
                await asyncio.sleep(self.bridge.readback_interval)
        return outcome

    def _unknown_pump_action(self) -> str | None:
        pending = [item for item in self.ledger.unsettled() if item.channel is Channel.PUMP]
        return pending[-1].request_id if pending else None

    def _set_interlock(self, request_id: str) -> None:
        try:
            self.ledger.set_flag(FLAG_INTERLOCK, True)  # set whatever it raises
        finally:
            self.ledger.event(INTERLOCK, {"request_id": request_id}, self.clock.now())

    def _clear_interlock(self) -> None:
        """The pump is confirmed off: settle its unknown actions and clear the interlock. While
        the ledger cannot be written both stay as they are, until a pump-off confirmed later."""
        try:
            with self.ledger.transaction():
                settled = self._settle_unknown(self.clock.now(), pump_only=True)
                self.ledger.set_flag(FLAG_INTERLOCK, False)
        except Denied as refused:
            log.warning("the pump is off; the interlock stays for now: %s", refused)
            return
        self._publish(settled)

    # --- an operator's ------------------------------------------------------------------------

    async def operator_pump_off(self, request: PumpOffRequest) -> ActionRecord:
        """An operator's pump-off (``ControlPort``). Urgent: it waits only for the write already on
        its way, so what is read back is the state after it."""
        rights.check_pump_off_operator(request)
        fingerprint = content_digest(  # not the stage or the trigger: they may change by a retry
            {"operator_pump_off": request.request_id, "operator": request.operator}
        )
        held = Held()
        known = held.run(lambda: self._known(request.request_id, fingerprint))
        if known is not None:
            return known
        self._check_operator_pump_off()
        follows = held.run(self._pump_action_to_follow)
        accepted = list(self._runs)
        why = f"pump off: {request.trigger}"
        self._end_cycle(why, code=PUMP_OFF_COMMAND, waiting=True)
        self._note_press(request, accepted)
        if not self.bridge.connected:  # no write, but no accepted run may switch the pump on
            raise refusals.no_live_link(self.device_id)
        record = rights.pump_off_intent(request, follows, self.clock.now())
        held.run(lambda: self._save(record, fingerprint))
        async with self.gate.acquire(URGENT):
            self._recheck_operator_pump_off(
                record, held.run(lambda: self.receipt(record.request_id))
            )
            return await self._send(record, held)

    def _note_press(self, request: PumpOffRequest, runs: list[str]) -> None:
        """Keep when an operator pressed, and which accepted runs that ended: an automatic
        irrigation that is due starts no more, accepted already or not. A press without a link
        leaves no other trace, nor does a run the edge then refuses to guard. Failing to keep it
        never holds the pump-off back; a voided run's own record still says it."""
        detail = {"request_id": request.request_id, "operator": request.operator, "runs": runs}
        try:
            self.ledger.event(PUMP_OFF_COMMAND, detail, self.clock.now())
        except Exception:
            log.exception("could not note an operator's pump-off and the pump runs it ended")

    def operator_pressed_pump_off(self, start: float, end: float) -> bool:
        presses = self.ledger.timed_events(PUMP_OFF_COMMAND)
        return any(start <= at <= end for at, _kind, _detail in presses)

    def ended_by_pump_off(self, request_id: str) -> bool:
        found = self.ledger.action(request_id)
        if found is not None and found[0].error_params.get("end_code") == PUMP_OFF_COMMAND:
            return True
        return any(request_id in event["runs"] for event in self.ledger.events(PUMP_OFF_COMMAND))

    def _pump_action_to_follow(self) -> str | None:
        """What a pump-off supersedes: the run whose pump is on, else the latest pump action with
        an unknown result. An interlock it sets still leads back to that run (``_run_of``)."""
        for run in self._runs.values():
            if run.ended is self._cycle:
                return str(run.request_id)
        return self._unknown_pump_action()

    def _check_operator_pump_off(self) -> None:
        """All that holds an operator's pump-off back besides a missing link. No write right,
        interlock, old write path, unknown result, stale reading or full disk does."""
        if not self.bridge.settings.controls_enabled:
            raise refusals.controls_disabled()
        self._require_host_for_pump_off()
        if not self.ready:  # the start-up is still finding out whether the old path has stopped
            raise refusals.still_starting()

    def _recheck_operator_pump_off(
        self, record: ActionRecord, current: ActionRecord | None
    ) -> None:
        """The same again inside the gate, and the link: refused, the queued record is voided.
        ``current`` is the record as it is now, None when it could not be stored or read: records
        are never deleted, so that is no void."""
        if current is not None and current.state is not ActionState.PENDING:  # voided meanwhile
            raise refusals.right_voided(record.right_number)
        try:
            self._check_operator_pump_off()
            if not self.bridge.connected:
                raise refusals.no_live_link(self.device_id)
        except Denied as error:
            self._void_denied(current or record, error)
            raise
