"""Contracts between the Auto Research services (architecture doc §4, §7 and Appendix B).

Services depend on these protocols, never on each other's classes. The workflow service is the
only owner of stage state, the control service is the only BLE writer, the archive owns records.
Authorization always comes from the server side: an ``Actor`` is built from an authenticated
session or service identity, never from fields in model output.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, NamedTuple, Protocol, get_args

from pydantic import Field, field_validator

from growbridge.archive.models import (
    ActionRecord,
    Channel,
    Entry,
    Model,
    Quality,
    RightKind,
    RuleAction,
    RunSheet,
    SafetyConfig,
    SampleKind,
    SampleRecord,
    WriteRight,
)
from growbridge.codes import checked_denial
from growbridge.workflow.states import StageState


class Denied(Exception):
    """A request was refused by a permission or control check.

    Codes used across services: ``host_unregistered``, ``controls_disabled``,
    ``auto_irrigation_disabled``, ``right_invalid``, ``right_held``, ``scope``,
    ``pump_on_forbidden``, ``interlock``, ``edge_guard``, ``not_connected``,
    ``stale``, ``request_id_reused``, ``not_operator``, ``model_role``, ``reauth_required``,
    ``entry``, ``approval_invalid``, ``state``, ``safety_conflict``, ``budget``, ``session``,
    ``member``, ``quota``, ``param`` (compute), ``clock_unsynced`` (archive), ``script_hash``,
    ``snapshot_incomplete``, ``already_run``, ``batches``, ``model_unregistered``,
    ``sandbox_unavailable`` (research), ``unsettled``, ``cooldown`` (control),
    ``unavailable`` (an optional backend is not configured), ``locked`` (login rate limit),
    ``lock_taken``, ``greenhouse_busy``, ``not_owner``, ``not_lock_holder``, ``admin_only``
    (multi-user workbench).

    ``reason`` refines the coarse ``code`` into a case the console can explain, and ``params``
    holds the values that case needs; both are registered in ``growbridge.denial_codes``. A
    reason that is missing or registered wrongly is logged, never raised.
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        reason: str | None = None,
        params: Mapping[str, object] | None = None,
    ):
        super().__init__(message or code)
        self.code = code
        self.reason = reason
        self.params: dict[str, object] = (
            checked_denial(code, reason, params or {}) if reason else dict(params or {})
        )


class Actor(Model):
    kind: Literal["operator", "workflow", "observer", "model", "probe"]
    id: str
    entry: Entry | None = None  # which address the request arrived on; decided by the server
    reauth_at: float | None = None  # when the operator last re-authenticated
    role: Literal["user", "admin"] | None = None  # an operator's role; decided by the server


class PumpReading(Model):
    """The pump outlet as last read back from the panel; ``on`` is None when unknown."""

    on: bool | None
    at: float  # wall time the status was received
    mono: float  # monotonic time the status was received; 0.0 before the first status
    # which link it came over, compared with ``is``: a link made again is another one. None: unknown
    link: Any = Field(default=None, exclude=True, repr=False)


PumpOffTrigger = Literal["interlock", "watchdog"]


@dataclass(frozen=True)
class PumpOffClearance:
    """Evidence from the control ledger that a pump-off-unconfirmed interlock has cleared.

    ``pump_off_*``: the interlock path read the pump back as off (``pump_off_at``, server time)
    and the interlock is off. ``run_request_id``: the pump run that set the interlock, when the
    ledger leads back to it. ``edge_*``: the edge's report that it sent that run's pump-off,
    present only when it counts (``edge_received_at`` is the server's time, ``edge_off_at`` the
    edge's own clock, kept only as a record)."""

    pump_off_request_id: str | None
    pump_off_at: float
    run_request_id: str | None = None
    edge_received_at: float | None = None
    edge_off_at: float | None = None

    @property
    def edge_confirmed(self) -> bool:
        return self.edge_received_at is not None


class Reading(Model):
    sensor: str
    value: float | None
    unit: str
    at: float  # wall time the reading was received
    mono: float  # monotonic time the reading was received
    quality: Quality = "ok"


class DeviceState(Model):
    levels: dict[Channel, int]
    modes: dict[Channel, int]  # AC5 modeType per channel; 0 means manual (host-controlled)
    at: float
    outlets: dict[int, bool] = Field(default_factory=dict)  # O<n> on/off the status showed


class ChannelSnapshot(Model):
    """One channel's AC5 configuration block before a device test, to write back unchanged."""

    channel: Channel
    block: dict[str, Any]  # the module block, or the pump outlet block, as the device had it
    level: int | None  # the instant read-back level
    mode: int | None  # the block's modeType
    block_digest: str  # content digest of channel and block: a restore refuses a changed block
    # a switched light's outlet block, written back with the light's; in the digest when set
    power_block: dict[str, Any] | None = None


class Capabilities(Model):
    version: str
    sensors: dict[str, str]  # sensor name -> unit
    level_ranges: dict[Channel, tuple[int, int]]
    outlets: dict[Channel, int]
    light_power_outlet: int | None = None  # the outlet switched with the light; None when not
    # the lowest level each listed channel runs at; 1 up to it is never planned or sent, 0 (off)
    # always is (design 2026-12-07-exhaust-minimum). Empty: no channel has a minimum.
    min_running_levels: dict[Channel, int] = Field(default_factory=dict)
    # the longest pump run the device allows (``max_pump_seconds``); a planned irrigation over it
    # is a blocking finding. None: not stated (test doubles only), so it is not checked.
    max_pump_seconds: float | None = None


class RightScope(Model):
    device_id: str
    experiment_id: str | None = None
    stage_id: str | None = None
    run_sheet_digest: str | None = None
    channels: tuple[Channel, ...] = ()
    levels: tuple[RuleAction, ...] = ()  # required for care and protection rights


class ActionRequest(Model):
    request_id: str
    right_number: int
    channel: Channel
    level: int
    trigger: str  # the evidence for the write: timed action id, rule id, operator note
    experiment_id: str | None = None
    stage_id: str | None = None
    operator: str | None = None
    supersedes: str | None = None
    outlet: int | None = None  # a power outlet switch: ``channel`` is what it powers, level 0/1


class PumpOffRequest(Model):
    """An operator's pump-off (``ControlPort.operator_pump_off``). It names no channel, level or
    write right: there is nothing in it to choose but who, why and for which stage."""

    request_id: str
    operator: str
    trigger: str  # how it was pressed: hand:<session>, manual or operator
    stage_id: str | None = None
    experiment_id: str | None = None

    @field_validator("trigger")
    @classmethod
    def _not_the_systems(cls, trigger: str) -> str:
        if trigger in get_args(PumpOffTrigger):  # these name the executor's own pump-offs
            raise ValueError(f"{trigger} is a trigger of the system's own pump-off")
        return trigger


class Difference(Model):
    channel: Channel
    field: Literal["level", "mode"]
    expected: int
    actual: int | None


class Finding(Model):
    code: str
    message: str
    blocking: bool = True
    # what the console builds its text from; message stays as the English wording for API clients
    variant: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    # ids of the rulebook rules that ask for this check
    rules: tuple[str, ...] = ()


UNKNOWN_DEVICE = "unknown"  # of a sample whose device was not stored with it
WHOLE_FILE = "(whole file)"  # among the devices' progress: the source's own, whichever device
RESERVED_NAMES = frozenset({UNKNOWN_DEVICE, WHOLE_FILE})  # no device can have one of them


class RawSample(Model):
    cursor: int  # position in the source; ingestion resumes after the last stored cursor
    device_id: str = UNKNOWN_DEVICE
    experiment_id: str | None = None  # of the stage under way when it was received
    stage_id: str | None = None
    received_at: float
    captured_at: float | None = None
    mono: float | None = None
    clock_synced: bool = True
    source: SampleKind = "planned"
    data: dict[str, Any] = Field(default_factory=dict)


class IdleRuntime(Model):
    """The idle write right and the levels it may write (design 2026-11-24)."""

    right: int
    levels: tuple[RuleAction, ...]


class StageRuntime(Model):
    """What the executor may know about the stage whose run sheet governs the device."""

    stage_id: str
    experiment_id: str
    project_id: str
    state: StageState
    run_sheet: RunSheet
    prior_state: StageState | None = None  # state before 恢复待核对
    right_number: int | None = None  # stage write right; None unless 执行中
    care_right: int | None = None  # None during 人工接管
    manual_right: int | None = None
    started_at: float | None = None
    paused_at: float | None = None
    end_pending: bool = False  # end condition met; end actions not yet confirmed
    ended_at: float | None = None  # when it actually ended or was stopped; None until then

    def window_end(self) -> float | None:
        """Where the stage's data window ends: when it actually ended or was stopped (the
        executor ends it on the tick after its planned end), else its planned end; None before
        it started."""
        if self.ended_at is not None:
            return self.ended_at
        if self.started_at is None:
            return None
        return self.started_at + self.run_sheet.duration_seconds


class StageEventKind(StrEnum):
    DISCONNECT_AFFECTS = "disconnect_affects"
    READINGS_STALE = "readings_stale"
    EXTERNAL_CHANGE = "external_change"
    CLOCK_ANOMALY = "clock_anomaly"
    RESULT_UNKNOWN = "result_unknown"
    PUMP_OFF_UNCONFIRMED = "pump_off_unconfirmed"
    TRANSPORT_UNCONFIRMED = "transport_unconfirmed"
    END_CONDITION_MET = "end_condition_met"
    END_ACTIONS = "end_actions"  # detail: {"confirmed": bool, "held"?: [channels protection held]}
    ALERT_PAUSE = "alert_pause"
    RULE_PAUSE = "rule_pause"
    MAX_WAIT_EXPIRED = "max_wait_expired"


class StageEvent(Model):
    event_id: str  # the same id advances the stage at most once
    kind: StageEventKind
    stage_id: str
    at: float
    detail: dict[str, Any] = Field(default_factory=dict)


PacketCallback = Callable[[bytes], None]

# ``WriteTransport.arm``: the request reached the edge but its answer never came back, so the
# edge may hold the pump-off. ``remote_ble.MAY_BE_ARMED`` has the same value.
PUMP_OFF_MAY_BE_ARMED = "may_be_armed"


class WriteTransport(Protocol):
    """BLE transport. ``halt`` is the only source of old-write-stop confirmation (§7.3)."""

    connected: bool

    async def connect(self, callback: PacketCallback) -> None: ...

    async def send(self, command: dict[str, Any]) -> None: ...

    async def close(self) -> None: ...

    async def halt(self) -> bool:
        """True only when the old queue is empty and can no longer write, or the old process
        and its BLE session are both confirmed stopped. A timeout is not a confirmation."""
        ...

    guard_required: bool
    """True when the radio sits behind an edge (SSH): a pump run needs an armed pump-off."""

    edge_events: tuple[dict[str, Any], ...]
    """Pump-offs the edge sent on its own, reported at connect:
    ``{"at": wall seconds, "request_id", "sent": bool, "error": str | None}``."""

    async def arm(self, command: dict[str, Any], request_id: str) -> bool | str:
        """Hand the edge a complete pump-off to send verbatim if the session ends.
        True: stored. False: not stored (old edge, closed link, never written, refused by the
        edge). ``PUMP_OFF_MAY_BE_ARMED``: written, but no readable answer came back (a timeout,
        a broken pipe, an unreadable reply, the session ending), so the edge may hold it. Local
        transports return True."""
        ...

    async def disarm(self) -> bool:
        """Drop the armed command. False: the edge may still send it."""
        ...

    async def ack_events(self) -> None:
        """Let the edge forget ``edge_events`` once they are recorded."""
        ...


class SampleSource(Protocol):
    def top(self) -> int:
        """The newest row's number; 0 when there is none."""
        ...

    def received_at(self, cursor: int) -> float | None:
        """When that row was received; None when it is not there any more."""
        ...

    def times_after(self, cursor: int, limit: int) -> Sequence[tuple[int, float]]:
        """The numbers of the rows that follow, and when each was received."""
        ...

    def read_after(self, cursor: int, limit: int) -> Sequence[RawSample]: ...


class ActionKey(NamedTuple):
    """What names one action for good: no later state changes either of the two."""

    request_id: str
    created_at: float | None  # None when its record cannot be read


class RecordSink(Protocol):
    def append_sample(self, record: SampleRecord) -> None: ...

    def append_action(self, record: ActionRecord) -> None:
        """Store one state of an action. It raises at once when it cannot, and never waits for a
        lock: the control service calls it right before it sends."""
        ...

    def last_action(self, request_id: str, created_at: float) -> ActionRecord | None:
        """The state stored last for that action; None when there is none that can be read. After
        a restore a request id can be used again, so the id alone does not name an action."""
        ...


class StagePort(Protocol):
    """Implemented by the workflow service, read by the executor and the observer."""

    def active_stage(self, include_released: bool = False) -> StageRuntime | None:
        """The stage whose run sheet currently governs the device, including the last ended
        stage while the next one waits for review (its care rules keep running). After a
        greenhouse release there is none, unless ``include_released``."""
        ...

    async def report(self, event: StageEvent) -> None: ...

    def record_intervention(self, stage_id: str, kind: str, detail: dict[str, Any]) -> None:
        """Write a system intervention (no operator) against a stage and hand it on."""
        ...


class ControlPort(Protocol):
    """Implemented by the control service: the single checkpoint for every BLE write."""

    def recovery_number(self) -> int: ...

    def bump_recovery(self, reason: str) -> int:
        """Restore or host change: every earlier right, approval and session becomes void."""
        ...

    def capabilities(self) -> Capabilities: ...

    def connected(self) -> bool: ...

    def controls_enabled(self) -> bool:
        """False when the local configuration switches device control off."""
        ...

    def auto_irrigation_enabled(self) -> bool:
        """False when the local configuration does not allow automatic planned irrigation."""
        ...

    def irrigating(self) -> bool: ...

    def close_for_stop(self) -> None:
        """The service is stopping: refuse new pump runs and end every accepted one now (its
        pump goes off in its own task). Synchronous, cancels and awaits nothing; repeatable."""
        ...

    async def irrigation_ended(self) -> None:
        """Return once no accepted pump run is left; cancelling the waiter leaves them alone."""
        ...

    async def writes_ended(self) -> None:
        """Return once no device write is under way or queued, read-backs included; cancelling
        the waiter leaves them alone."""
        ...

    def pump_reading(self) -> PumpReading: ...

    def last_cycle_end(self) -> float | None:
        """Monotonic time the last irrigation's pump-off finished, or None."""
        ...

    def last_pump_off_id(self) -> str | None:
        """The ``pump_off`` begun last, or the pump-off that ended unconfirmed since then, one
        sent through ``submit`` or ``operator_pump_off`` included. A confirmed one through
        either of these never shows here."""
        ...

    def readings(self) -> tuple[Reading, ...]: ...

    async def read_state(self) -> DeviceState: ...

    async def differences(self, expected: Mapping[Channel, int]) -> tuple[Difference, ...]:
        """Read back and compare level and mode of each expected host-controlled channel."""
        ...

    def grant(self, kind: RightKind, scope: RightScope, operator: str | None = None) -> int:
        """Issue a write right. The caller stores its number before it awaits anything:
        ``rights_at_rest`` relies on it, and a right nobody names is taken back on a tick."""
        ...

    async def handover(self, number: int, reason: str) -> None:
        """Persist that ``number`` may not write, void its undispatched actions, then wait for
        in-flight receipts while still blocking new ordinary writes. After the last hand-over of
        an operation the caller awaits nothing before it stores the outcome (``rights_at_rest``)."""
        ...

    def rights_at_rest(self) -> tuple[WriteRight, ...] | None:
        """The valid rights, protection aside, at a moment when every operation is either stored
        or has failed, so they can be compared with the rights the workflow names. None while
        that is not sure: during the start-up, a hand-over that has not returned, or a pump run
        (a hand-over would end it early). Raises when the rights cannot be read."""
        ...

    def right(self, number: int) -> WriteRight | None: ...

    def protection_right(self) -> int | None: ...

    async def submit(self, request: ActionRequest) -> ActionRecord:
        """Check, persist the intent, send, read back. Idempotent by ``request_id``.

        Never switches the pump on. Raises ``Denied`` before anything is sent.
        """
        ...

    async def snapshot(self, channel: Channel) -> ChannelSnapshot:
        """Read one channel's configuration block; needs no right, writes nothing."""
        ...

    async def restore(self, request: ActionRequest, snapshot: ChannelSnapshot) -> ActionRecord:
        """Write a snapshot's block back under a TEST right; confirmed by mode (and level when
        the mode is manual). Raises ``Denied`` (``restore_invalid``) for any other right or a
        changed snapshot."""
        ...

    async def irrigate(
        self, request: ActionRequest, seconds: float, planned: bool = False
    ) -> ActionRecord:
        """Operator-triggered pump run; the only path that starts it. Under a manual right, or
        (``planned``) under the stage right for a run sheet's irrigation task."""
        ...

    async def pump_off(self, trigger: PumpOffTrigger = "interlock") -> bool:
        """Dedicated interlock path: switch the pump outlet off and read back."""
        ...

    async def operator_pump_off(self, request: PumpOffRequest) -> ActionRecord:
        """An operator's pump-off, in every state and without a write right; it writes nothing
        else. Idempotent by ``request_id`` and operator. A confirmed one clears nothing and is no
        evidence; one sent and not confirmed sets the interlock. ``Denied`` without a link, also
        when controls are disabled, on another host or while starting up; without a link every
        accepted irrigation is ended all the same."""
        ...

    def ended_by_pump_off(self, request_id: str) -> bool:
        """Whether a pump-off command ended the accepted pump run ``request_id``, also one that
        left no receipt (the edge then refused to guard it). Read from the ledger, so it holds
        across a restart. Not for the interlock's or the watchdog's pump-off, nor a protection
        write."""
        ...

    def operator_pressed_pump_off(self, start: float, end: float) -> bool:
        """Whether an operator asked for ``operator_pump_off`` from ``start`` to ``end`` (server
        time, both included). One without a link counts; one refused for controls disabled,
        another host or a start-up not finished does not. Read from the ledger, so it holds
        across a restart."""
        ...

    async def take_edge_events(self) -> tuple[dict[str, Any], ...]:
        """Pump-offs the edge sent on its own and reported since the last call, each recorded
        once as a control event ``edge_pump_off`` and returned once."""
        ...

    def recorded_edge_events(self) -> tuple[dict[str, Any], ...]:
        """Every ``edge_pump_off`` control event recorded so far, oldest first."""
        ...

    def pump_off_clearance(self, since: float) -> PumpOffClearance | None:
        """Read only: the interlock is off and the interlock path read the pump back as off at
        or after ``since`` (when the stage entered recovery); None otherwise and on any error.
        The edge part is filled only when the edge's last report for the run that set the
        interlock before ``since`` says it was sent, received between that interlock and now."""
        ...

    def receipt(self, request_id: str) -> ActionRecord | None: ...

    async def catch_up_archive(self) -> None:
        """Write the action records the archive still lacks, as far as it takes them now. Sends
        nothing to the device; other coroutines may run meanwhile."""
        ...

    def unarchived_actions(self, experiment_id: str) -> tuple[ActionKey, ...]:
        """The experiment's actions whose latest record is known to be missing in the archive.
        All of them only once ``actions_compared``."""
        ...

    def actions_compared(self) -> bool:
        """Whether every action was compared with the archive since the service started."""
        ...

    def unsettled_actions(self) -> tuple[ActionRecord, ...]: ...

    async def reconcile_unsettled(self) -> tuple[ActionRecord, ...]:
        """Check the real device first (§7.9): once the old transport is confirmed stopped,
        read back and settle every unknown non-pump action as applied or not applied.
        Returns the actions that are still unsettled (pump actions stay with the interlock)."""
        ...

    async def confirm_transport_stopped(self) -> bool: ...

    def transport_stopped(self) -> bool: ...

    def interlocked(self) -> bool: ...

    def ledger_locked(self) -> bool:
        """Another program holds the control ledger now. A pump-off and a protection write still
        go out; every other write is refused, and the interlock cannot be cleared."""
        ...

    async def onsite_check(self, operator: str, note: str) -> None:
        """An operator checked the device on site: settle unknown actions and the interlock."""
        ...

    def safety(self) -> SafetyConfig | None: ...

    def highest_safety_version(self) -> int | None:
        """The highest safety version ever approved, in force or not; a new one goes above it."""
        ...

    def approve_safety(self, config: SafetyConfig, operator: str) -> int:
        """Store the separately approved safety config; returns its protection right. Refuses
        a version not above ``highest_safety_version`` (``safety_version_not_above``)."""
        ...

    def safety_conflicts(self, run_sheet: RunSheet) -> tuple[str, ...]:
        """Protection rules that act on a channel the run sheet leaves to the device."""
        ...
