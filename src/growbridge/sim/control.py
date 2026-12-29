"""In-memory ``ControlPort`` for workflow tests: settable device facts, a log of rights."""

import asyncio
from collections.abc import Mapping

from growbridge.archive.models import (
    LEVEL_RANGES,
    ActionRecord,
    ActionState,
    Channel,
    RightKind,
    RunSheet,
    SafetyConfig,
    WriteRight,
)
from growbridge.control import refusals
from growbridge.control.rights import pump_off_intent
from growbridge.control.snapshots import snapshot_digest
from growbridge.ports import (
    ActionKey,
    ActionRequest,
    Capabilities,
    ChannelSnapshot,
    DeviceState,
    Difference,
    PumpOffClearance,
    PumpOffRequest,
    PumpOffTrigger,
    PumpReading,
    Reading,
    RightScope,
)
from growbridge.sim.fixtures import DEVICE, make_safety


class FakeControl:
    """Does not write anything: ``submit`` and ``irrigate`` are out of scope for it."""

    def __init__(self, clock=None):
        self.clock = clock
        self.recovery = 1
        self.outlet_states: dict[int, bool] = {}  # O<n> on/off read_state shows
        self.capability_version = "caps-1"
        self.min_running_levels: dict[Channel, int] = {}  # the controller's minimums, if any
        self.max_pump_seconds: float | None = None  # the pump limit; None: not stated, not checked
        self.stopped = True  # transport_stopped(): old writes confirmed gone
        self.interlock = False
        self.locked = False  # ledger_locked(): another program holds the control ledger
        self.stopping = False  # close_for_stop() was called
        self._last_pump_off: str | None = None
        self.pump_off_presses: list[float] = []  # when an operator's pump-off was asked for
        self.unsettled: tuple[ActionRecord, ...] = ()
        self.diffs: tuple[Difference, ...] = ()
        self.differences_error: Exception | None = None  # raised by differences() when set
        self.reconcile_leaves: tuple[ActionRecord, ...] | None = None  # None: settle nothing
        self.clearance: PumpOffClearance | None = None  # pump_off_clearance()'s evidence
        self.clearance_error = False  # set: the evidence cannot be read
        self.clearance_asked: list[float] = []  # every ``since`` it was asked with
        self.conflicts: tuple[str, ...] = ()
        self.is_connected = True
        self.controls: bool = True  # controls_enabled(): the local configuration's switch
        self.auto_irrigation: bool = False  # auto_irrigation_enabled(): the second switch
        self.safety_config: SafetyConfig | None = make_safety(approved_by="op-1", approved_at=1.0)
        self.highest_version: int | None = self.safety_config.version  # settable, like the rest
        self.levels: dict[Channel, int] = {}
        self.rights: dict[int, WriteRight] = {}
        self.revoked: set[int] = set()
        self.handing = 0  # hand-overs that have not returned yet
        self.log: list[tuple] = []
        self.expected_seen: list[Mapping[Channel, int]] = []
        self._next = 1

    # --- observation helpers for tests ---------------------------------------------------------

    @property
    def grants(self) -> list[tuple[int, RightKind]]:
        return [(entry[1], entry[2]) for entry in self.log if entry[0] == "grant"]

    @property
    def handovers(self) -> list[tuple[int, str]]:
        return [(entry[1], entry[2]) for entry in self.log if entry[0] == "handover"]

    def granted(self, kind: RightKind) -> list[int]:
        return [number for number, grant_kind in self.grants if grant_kind is kind]

    def live(self, kind: RightKind) -> list[int]:
        return [number for number in self.granted(kind) if number not in self.revoked]

    # --- ControlPort ---------------------------------------------------------------------------

    def recovery_number(self) -> int:
        return self.recovery

    def bump_recovery(self, reason: str) -> int:
        self.recovery += 1
        self.revoked.update(self.rights)
        self.log.append(("bump", self.recovery, reason))
        return self.recovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            version=self.capability_version,
            sensors={"temp": "C", "humi": "%"},
            level_ranges=dict(LEVEL_RANGES),
            outlets={},
            min_running_levels=dict(self.min_running_levels),
            max_pump_seconds=self.max_pump_seconds,
        )

    def connected(self) -> bool:
        return self.is_connected

    def readings(self) -> tuple[Reading, ...]:
        return ()

    async def read_state(self) -> DeviceState:
        return DeviceState(
            levels=dict(self.levels), modes={}, at=self._now(), outlets=dict(self.outlet_states)
        )

    async def differences(self, expected: Mapping[Channel, int]) -> tuple[Difference, ...]:
        if self.differences_error is not None:
            raise self.differences_error
        self.expected_seen.append(dict(expected))
        return self.diffs

    def grant(self, kind: RightKind, scope: RightScope, operator: str | None = None) -> int:
        number = self._next
        self._next += 1
        self.rights[number] = WriteRight(
            number=number,
            kind=kind,
            device_id=scope.device_id,
            recovery_number=self.recovery,
            granted_at=self._now(),
            channels=scope.channels,
            levels=scope.levels,
            experiment_id=scope.experiment_id,
            stage_id=scope.stage_id,
            run_sheet_digest=scope.run_sheet_digest,
            operator=operator,
        )
        self.log.append(("grant", number, kind, scope, operator))
        return number

    async def handover(self, number: int, reason: str) -> None:
        self.revoked.add(number)
        self.log.append(("handover", number, reason))

    def rights_at_rest(self) -> tuple[WriteRight, ...] | None:
        if self.handing:
            return None
        valid = (right for number, right in self.rights.items() if number not in self.revoked)
        return tuple(right for right in valid if right.kind is not RightKind.PROTECTION)

    def right(self, number: int) -> WriteRight | None:
        return None if number in self.revoked else self.rights.get(number)

    def protection_right(self) -> int | None:
        return None

    async def submit(self, request: ActionRequest) -> ActionRecord:
        raise NotImplementedError("FakeControl does not simulate writes")

    async def irrigate(
        self, request: ActionRequest, seconds: float, planned: bool = False
    ) -> ActionRecord:
        raise NotImplementedError("FakeControl does not simulate writes")

    async def snapshot(self, channel: Channel) -> ChannelSnapshot:
        raise NotImplementedError("FakeControl does not simulate writes")

    async def restore(self, request: ActionRequest, snapshot: ChannelSnapshot) -> ActionRecord:
        raise NotImplementedError("FakeControl does not simulate writes")

    def irrigating(self) -> bool:
        return False

    def close_for_stop(self) -> None:
        self.stopping = True
        self.log.append(("close_for_stop",))

    async def irrigation_ended(self) -> None:
        self.log.append(("irrigation_ended",))  # no pump run is ever in flight here

    async def writes_ended(self) -> None:
        self.log.append(("writes_ended",))  # nor is any write

    def pump_reading(self) -> PumpReading:
        return PumpReading(on=None, at=0.0, mono=0.0)  # no status ever received

    def last_cycle_end(self) -> float | None:
        return None

    def last_pump_off_id(self) -> str | None:
        return self._last_pump_off

    async def pump_off(self, trigger: PumpOffTrigger = "interlock") -> bool:
        self._last_pump_off = f"pumpoff-{trigger}"
        self.log.append(("pump_off", trigger))
        return True

    async def operator_pump_off(self, request: PumpOffRequest) -> ActionRecord:
        raise NotImplementedError("FakeControl does not simulate writes")

    def ended_by_pump_off(self, request_id: str) -> bool:
        return False  # no pump run is ever in flight here

    def operator_pressed_pump_off(self, start: float, end: float) -> bool:
        return any(start <= at <= end for at in self.pump_off_presses)

    async def take_edge_events(self) -> tuple[dict, ...]:
        return ()  # no edge between this control and its device

    def recorded_edge_events(self) -> tuple[dict, ...]:
        return ()

    def pump_off_clearance(self, since: float) -> PumpOffClearance | None:
        """``clearance`` as set, while its read-back is not older than ``since``; None while
        the interlock is set or ``clearance_error`` is set (like the real one on any error)."""
        self.clearance_asked.append(since)
        found = self.clearance
        if self.interlock or self.clearance_error or found is None or found.pump_off_at < since:
            return None
        return found

    def receipt(self, request_id: str) -> ActionRecord | None:
        return None

    async def catch_up_archive(self) -> None:
        """Nothing to do: no action is ever archived here."""

    def unarchived_actions(self, experiment_id: str) -> tuple[ActionKey, ...]:
        return ()

    def actions_compared(self) -> bool:
        return True

    def unsettled_actions(self) -> tuple[ActionRecord, ...]:
        return self.unsettled

    async def reconcile_unsettled(self) -> tuple[ActionRecord, ...]:
        self.log.append(("reconcile",))
        if self.reconcile_leaves is not None:
            self.unsettled = self.reconcile_leaves
        return self.unsettled

    async def confirm_transport_stopped(self) -> bool:
        return self.stopped

    def transport_stopped(self) -> bool:
        return self.stopped

    def interlocked(self) -> bool:
        return self.interlock

    def ledger_locked(self) -> bool:
        return self.locked

    def controls_enabled(self) -> bool:
        return self.controls

    def auto_irrigation_enabled(self) -> bool:
        return self.auto_irrigation

    async def onsite_check(self, operator: str, note: str) -> None:
        self.unsettled = ()
        self.interlock = False
        self.log.append(("onsite_check", operator, note))

    def safety(self) -> SafetyConfig | None:
        return self.safety_config

    def highest_safety_version(self) -> int | None:
        return self.highest_version

    def approve_safety(self, config: SafetyConfig, operator: str) -> int:
        """Refuses rules that set one channel to different levels, as ``ControlService`` does;
        stores anything else: the version rule is ``ControlService``'s."""
        if refused := refusals.safety_rule_levels(config):
            raise refused
        self.safety_config = config.model_copy(update={"approved_by": operator})
        self.highest_version = max(self.highest_version or 0, config.version)
        return self.grant(RightKind.PROTECTION, RightScope(device_id=DEVICE), operator)

    def safety_conflicts(self, run_sheet: RunSheet) -> tuple[str, ...]:
        return self.conflicts

    def _now(self) -> float:
        return self.clock.now() if self.clock is not None else 0.0


class WritingFakeControl(FakeControl):
    """A ``FakeControl`` that also writes: levels and blocks change in memory, every call is
    logged. ``fail_restore`` / ``unreadable`` simulate a restore the device did not take and a
    device that cannot be read; ``refuse`` maps a method name (submit, irrigate, restore,
    operator_pump_off) to the ``Denied`` it raises before anything is sent; ``not_taken`` makes a
    write fail unsent; the gates hold ``snapshot`` and ``handover`` until they are set."""

    def __init__(self, clock=None):
        super().__init__(clock)
        self.blocks: dict[Channel, dict] = {}
        self.fail_restore = False
        self.unreadable = False
        self.not_taken = False
        self.refuse: dict[str, Exception] = {}
        self.snapshot_gate: asyncio.Event | None = None
        self.handover_gate: asyncio.Event | None = None
        self.receipts: dict[str, ActionRecord] = {}  # every receipt returned, by request id

    def receipt(self, request_id: str) -> ActionRecord | None:
        return self.receipts.get(request_id)

    async def submit(self, request: ActionRequest) -> ActionRecord:
        self._maybe_refuse("submit")
        self.log.append(("submit", request.channel, request.level, request.request_id))
        if self.not_taken:
            return self._receipt(request, ActionState.FAILED, "not_sent")
        if request.outlet is not None:  # a power outlet: the level stays as it was
            self.outlet_states[request.outlet] = request.level == 1
        else:
            self.levels[request.channel] = request.level
        return self._receipt(request, ActionState.CONFIRMED)

    async def irrigate(
        self, request: ActionRequest, seconds: float, planned: bool = False
    ) -> ActionRecord:
        self._maybe_refuse("irrigate")
        if self.stopping:  # as the control service: no pump run once the stop has begun
            raise refusals.serve_stopping()
        self.levels[Channel.PUMP] = 0  # switched on, then off and confirmed
        self.log.append(("irrigate", seconds, request.request_id))
        return self._receipt(request, ActionState.CONFIRMED)

    async def operator_pump_off(self, request: PumpOffRequest) -> ActionRecord:
        """As the control service: no write right, and one not confirmed sets the interlock."""
        self._maybe_refuse("operator_pump_off")
        self.log.append(("operator_pump_off", request.request_id))
        self.pump_off_presses.append(self._now())
        if self.not_taken:
            self._last_pump_off, self.interlock = request.request_id, True
        else:
            self.levels[Channel.PUMP] = 0
        record = pump_off_intent(request, None, self._now()).model_copy(
            update={"state": ActionState.FAILED, "error_code": "not_sent"}
            if self.not_taken
            else {"state": ActionState.CONFIRMED, "confirmed_level": 0}
        )
        self.receipts[request.request_id] = record
        return record

    async def handover(self, number: int, reason: str) -> None:
        self.handing += 1
        try:
            if self.handover_gate is not None:
                self.log.append(("handover_waiting", number, reason))
                await self.handover_gate.wait()
            await super().handover(number, reason)
        finally:
            self.handing -= 1

    async def snapshot(self, channel: Channel) -> ChannelSnapshot:
        if self.snapshot_gate is not None:
            await self.snapshot_gate.wait()
        if self.unreadable:
            raise ConnectionError("simulated: the device cannot be read")
        block = dict(self.blocks.get(channel, {"modeType": 0}))
        level = self.levels.get(channel, 0)
        digest = snapshot_digest(channel, block)
        return ChannelSnapshot(
            channel=channel,
            block=block,
            level=level,
            mode=block.get("modeType"),
            block_digest=digest,
        )

    async def restore(self, request: ActionRequest, snapshot: ChannelSnapshot) -> ActionRecord:
        self._maybe_refuse("restore")
        self.log.append(("restore", request.channel, request.level, request.request_id))
        if self.fail_restore:
            return self._receipt(request, ActionState.FAILED)
        self.levels[request.channel] = request.level
        self.blocks[request.channel] = dict(snapshot.block)
        return self._receipt(request, ActionState.CONFIRMED)

    def _maybe_refuse(self, method: str) -> None:
        if method in self.refuse:
            raise self.refuse[method]

    def _receipt(
        self, request: ActionRequest, state: ActionState, error_code: str | None = None
    ) -> ActionRecord:
        right = self.rights[request.right_number]
        record = ActionRecord(
            error_code=error_code,
            request_id=request.request_id,
            state=state,
            channel=request.channel,
            planned_level=request.level,
            right_number=right.number,
            right_kind=right.kind,
            trigger=request.trigger,
            created_at=self._now(),
            operator=request.operator or right.operator,
            experiment_id=request.experiment_id or right.experiment_id,
            stage_id=request.stage_id or right.stage_id,
            outlet=request.outlet,
        )
        self.receipts[request.request_id] = record
        return record
