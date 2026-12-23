"""The checks the control service runs on a request when it is queued and again when it is sent.

``ControlService`` inherits them; they read its bridge, ledger, device, clock and state.
"""

import math

from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    RightKind,
    WriteRight,
    below_minimum,
)
from growbridge.control import refusals, rights
from growbridge.ports import ActionRequest, Denied


class RequestChecks:
    def _check_irrigation(self, request: ActionRequest, seconds: float) -> None:
        limit = self.bridge.settings.max_pump_seconds
        valid = isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
        if not valid or not math.isfinite(seconds) or not 0 < seconds <= limit:
            raise refusals.irrigation_seconds_range(seconds, limit)
        if request.channel is not Channel.PUMP or request.level != 1:
            raise refusals.irrigation_wrong_request()

    def _check_cooldown(self) -> None:
        cooldown = self.bridge.settings.pump_cooldown_seconds
        if self._cycle is not None:
            raise refusals.irrigation_running(self.device_id)
        elapsed = self.cooldown.elapsed()
        if elapsed is not None and elapsed < cooldown:
            now = self.clock.now()  # the start as the wall clock reads now: ready_at stays true
            raise refusals.irrigation_too_soon(cooldown, now - elapsed, now)

    def _known(self, request_id: str, fingerprint: str) -> ActionRecord | None:
        found = self.ledger.action(request_id)
        if found is None:
            return None
        if found[1] != fingerprint:
            raise refusals.request_id_reused(request_id)
        return found[0]

    def _authorize(
        self,
        request: ActionRequest,
        starts_pump: bool = False,
        planned: bool = False,
        restoring: bool = False,
    ) -> WriteRight:
        """Every check that must hold when an action is queued and again when it is sent. A
        restore writes the controller's own block back, so its level is not held to a minimum."""
        if not self.bridge.settings.controls_enabled:
            raise refusals.controls_disabled()
        self._require_host()
        right = rights.check_valid(
            self.ledger.right(request.right_number),
            self.device_id,
            self.ledger.recovery(),
            request.right_number,
        )
        if starts_pump and not rights.may_irrigate(right, request, planned):
            raise refusals.right_wrong_kind(right.number)
        rights.check_scope(right, request)
        if request.outlet is not None:
            rights.check_outlet(right, request, self.device.capabilities())
        if not restoring:
            self._check_minimum(request)
        if not starts_pump:
            rights.check_pump_not_started(request)
        persons_off = not restoring and rights.persons_pump_off(right.kind, request)
        self._check_gate_state(right.kind, request.channel, persons_off)
        self._check_link(right.kind, persons_off)
        return right

    def _check_minimum(self, request: ActionRequest) -> None:
        """Refuse a level the controller would not hold (design 2026-12-07-exhaust-minimum). An
        outlet switch's 1 is the mains power on, not a running level, so it is not held to it."""
        if request.outlet is not None:
            return
        minimum = self.device.min_running_levels().get(request.channel, 0)
        if below_minimum(request.level, minimum):
            raise refusals.level_below_minimum(request.channel.value, request.level, minimum)

    def _check_gate_state(self, kind: RightKind, channel: Channel, persons_off: bool) -> None:
        if kind is RightKind.PROTECTION:
            return
        if not self.ready:
            raise refusals.still_starting()
        if persons_off:  # stopping water waits for none of the conditions below
            return
        care = kind is RightKind.CARE and channel is not Channel.PUMP  # runs on in an interlock
        if self.interlocked() and not (care and self.transport_stopped()):
            raise refusals.pump_unconfirmed(self.device_id)
        if not self.transport_stopped():
            raise refusals.old_path_running()
        unsettled = rights.holding_back(kind, channel, self.ledger.unsettled())
        if unsettled:
            raise refusals.unknown_result(len(unsettled))

    def _check_link(self, kind: RightKind, persons_off: bool) -> None:
        if not self.bridge.connected:
            raise refusals.no_live_link(self.device_id)
        needs_fresh = kind in rights.ORDINARY_KINDS and not persons_off
        health = self.bridge.health() if needs_fresh else None
        if health is not None and health["stale"]:
            raise refusals.stale(self.device_id, health["age_seconds"])

    def _recheck(
        self,
        record: ActionRecord,
        request: ActionRequest,
        starts_pump: bool = False,
        planned: bool = False,
        restoring: bool = False,
    ) -> None:
        current = self.receipt(record.request_id)
        if current is None or current.state is not ActionState.PENDING:
            raise refusals.right_voided(request.right_number)
        try:
            self._authorize(request, starts_pump, planned, restoring)
            if starts_pump:
                self._check_cooldown()
                if not self.guard.holds(request.request_id):  # its session ended since the arm
                    raise refusals.edge_guard_unavailable()
        except Denied as error:
            self._void_denied(current, error)
            raise

    def _void_denied(self, record: ActionRecord, error: Denied) -> None:
        update = {
            "state": ActionState.VOID,
            "error": str(error),
            "error_code": "void_denied",
            "error_params": {"denied_code": error.code},
        }
        self._save(record.model_copy(update=update))

    def _check_operator_pump_off(self) -> None:
        """All that holds an operator's pump-off back besides a missing link. No write right,
        interlock, old write path, unknown result or stale reading does."""
        if not self.bridge.settings.controls_enabled:
            raise refusals.controls_disabled()
        self._require_host()
        if not self.ready:  # the start-up is still finding out whether the old path has stopped
            raise refusals.still_starting()

    def _recheck_operator_pump_off(self, record: ActionRecord) -> None:
        """The same again inside the gate, and the link: refused, the queued record is voided."""
        current = self.receipt(record.request_id)
        if current is None or current.state is not ActionState.PENDING:  # voided while it waited
            raise refusals.right_voided(record.right_number)
        try:
            self._check_operator_pump_off()
            if not self.bridge.connected:
                raise refusals.no_live_link(self.device_id)
        except Denied as error:
            self._void_denied(current, error)
            raise
