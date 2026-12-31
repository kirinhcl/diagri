"""An operator's pump-off on this installation's greenhouse, in every state (design
2026-12-22-operator-pump-off-always).

It needs no hand session, takeover or write right (``ControlPort.operator_pump_off``), changes no
stage and no session, and never asks for a re-authentication. With several operators the
greenhouse's holder and the administrators may press; with one, any signed-in operator. Model
identities are refused here too, not only at the routes.

The record says under what the operator pressed: their hand session, the stage they took over, or
neither; and the stage that is under way. Failing to find that out never holds the pump-off back.
"""

import logging
from collections.abc import Callable, Collection
from typing import NamedTuple

from growbridge.archive.clock import Clock
from growbridge.archive.models import ActionRecord
from growbridge.ports import Actor, ControlPort, Denied, PumpOffRequest
from growbridge.workflow import denials, device_test_denials, hand_denials
from growbridge.workflow.access import Access
from growbridge.workflow.hand_control import HandControl, HandSession
from growbridge.workflow.permissions import require_operator
from growbridge.workflow.states import STAGE_TERMINAL, StageState
from growbridge.workflow.store import StageRow, WorkflowStore

log = logging.getLogger(__name__)


class _Context(NamedTuple):
    trigger: str  # hand:<session_id>, manual or operator
    stage: StageRow | None  # started and not over
    session: HandSession | None  # the presser's own


class OperatorPumpOff:
    def __init__(
        self,
        control: ControlPort,
        store: WorkflowStore,
        clock: Clock,
        device_id: str,  # the primary device this installation drives
        access: Access | None,  # None with one operator
        hand: HandControl | None,
        *,
        control_for: Callable[[str], ControlPort] | None = None,
        local_devices: Collection[str] = (),
    ):
        self.control, self.store, self.clock = control, store, clock
        self.device_id, self.access, self.hand = device_id, access, hand
        self._control_for = control_for
        self._local_devices: frozenset[str] = frozenset(local_devices)

    def _control(self, device_id: str) -> ControlPort:
        return self.control if self._control_for is None else self._control_for(device_id)

    async def press(
        self, request_id: str, actor: Actor, device_id: str | None = None
    ) -> ActionRecord:
        """Switch this installation's pump off (on ``device_id`` when given, else primary)."""
        require_operator(actor, self.clock.now())
        target = self.device_id if device_id is None else device_id
        if self.access is not None:
            if not self.access.sees_device(actor, target):
                raise Denied(
                    "not_lock_holder",
                    "lock this greenhouse first",
                    reason="local_greenhouse_not_held",
                )
            if not self.access.is_local(target):
                raise hand_denials.not_local(target)
        elif self._local_devices and target not in self._local_devices:
            raise denials.unknown("device", target)
        return await self._send(request_id, actor, target)

    async def press_in(self, greenhouse_id: str, request_id: str, actor: Actor) -> ActionRecord:
        """The same for a greenhouse named by its id (several operators only)."""
        require_operator(actor, self.clock.now())
        assert self.access is not None
        house = self.access.locks.greenhouse(greenhouse_id)
        if not self.access.sees_device(actor, house.device_id):
            raise device_test_denials.not_held(greenhouse_id)
        if not self.access.is_local(house.device_id):
            raise hand_denials.not_local(greenhouse_id)
        return await self._send(request_id, actor, house.device_id)

    async def _send(self, request_id: str, actor: Actor, device_id: str) -> ActionRecord:
        context = self._context(actor, device_id)
        stage = context.stage
        control = self._control(device_id)
        request = PumpOffRequest(
            request_id=request_id,
            operator=actor.id,
            trigger=context.trigger,
            stage_id=None if stage is None else stage.stage_id,
            experiment_id=None if stage is None else stage.experiment_id,
        )
        linked = self._link(context.session, request_id)
        try:
            return await control.operator_pump_off(request)
        except Denied:
            if linked:
                self._unlink(context.session, request_id, control)
            raise

    # --- what goes with it: each failure is logged and leaves it out ---------------------------

    def _context(self, actor: Actor, device_id: str) -> _Context:
        stage, session = self._stage(device_id), self._session(actor, device_id)
        if session is not None:
            return _Context(f"hand:{session.session_id}", stage, session)
        taken_over = stage is not None and stage.state is StageState.MANUAL
        if taken_over and stage is not None and stage.manual_operator == actor.id:
            return _Context("manual", stage, None)
        return _Context("operator", stage, None)

    def _stage(self, device_id: str) -> StageRow | None:
        try:
            stage = self.store.last_started_on(device_id)
        except Exception:
            log.exception("the pump goes off without naming its stage: it could not be read")
            return None
        return None if stage is None or stage.state in STAGE_TERMINAL else stage

    def _session(self, actor: Actor, device_id: str) -> HandSession | None:
        if self.hand is None:
            return None
        try:
            session = self.hand.open_session(device_id)
        except Exception:
            log.exception("the pump goes off without naming a hand session: none could be read")
            return None
        return session if session is not None and session.operator == actor.id else None

    def _link(self, session: HandSession | None, request_id: str) -> bool:
        """List it among the session's writes before it is sent, as every write of a session."""
        if session is None or self.hand is None:
            return False
        try:
            return self.hand.link(session.session_id, request_id)
        except Exception:
            log.exception("the pump goes off without being listed in its hand session")
            return False

    def _unlink(
        self, session: HandSession | None, request_id: str, control: ControlPort | None = None
    ) -> None:
        """A refused one leaves the list, unless it was recorded (voided while it waited). A record
        of another write under this request id is not the session's."""
        if session is None or self.hand is None:
            return
        try:
            target = self.control if control is None else control
            stored = target.receipt(request_id)
            if stored is None or stored.trigger != f"hand:{session.session_id}":
                self.hand.unlink(session.session_id, request_id)
        except Exception:
            log.exception("a refused pump-off could not be taken off its hand session's list")
