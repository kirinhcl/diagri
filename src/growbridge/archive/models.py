"""Shared vocabulary of the Auto Research services (architecture doc §6, §7 and §11.1).

Every model is frozen: a change is a new object, and a changed run sheet or protocol is a new
version. Only structural rules live here; whether a run sheet is safe to run is decided by
``growbridge.planning.validate``.
"""

import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError, ValidationError

from growbridge.archive.ids import content_digest
from growbridge.workflow.states import TaskState

TIME_OF_DAY = r"^([01]\d|2[0-3]):[0-5]\d$"
Quality = Literal["ok", "suspect", "invalid"]
Label = Literal["confirmatory", "exploratory", "descriptive"]
SampleKind = Literal["planned", "query"]


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    def digest(self) -> str:
        return content_digest(self.model_dump(mode="json"))


def non_finite_paths(value: Any, path: str = "") -> list[str]:
    """Dotted paths, such as ``sampling.interval_seconds``, where a dumped model holds NaN or an
    infinity. Pydantic accepts both (also spelled as text) unless a model forbids them."""
    if isinstance(value, float):
        return [] if math.isfinite(value) else [path]
    if isinstance(value, dict):
        items: Iterable[tuple[Any, Any]] = value.items()
    elif isinstance(value, list | tuple):
        items = enumerate(value)
    else:
        return []
    return [
        found
        for key, item in items
        for found in non_finite_paths(item, f"{path}.{key}" if path else str(key))
    ]


def require_finite(model: BaseModel, what: str) -> None:
    """For a model that drives the device. NaN would be stored as null and could not be read
    back, and a NaN threshold never compares true, so a rule holding it would never act."""
    spoiled = non_finite_paths(model.model_dump())
    if spoiled:
        raise ValueError(f"{what} numbers must be finite; not at {', '.join(spoiled)}")


# The validation context of a record read back from storage. Checks added after records were
# first stored apply only to input: a stored record is never rewritten, so it must keep loading
# even when it breaks one of them. Pass it at every read of a stored safety configuration or
# run sheet: ``model_validate_json(body, context=STORED)``.
STORED: Mapping[str, bool] = MappingProxyType({"stored": True})


def is_input(info: ValidationInfo) -> bool:
    """False while a stored record is read back (``context=STORED``); True for everything else."""
    context = info.context
    return not (isinstance(context, Mapping) and context.get("stored") is True)


def refuse_repeats(rows: Iterable[BaseModel], key: str, title: str) -> None:
    """A row whose ``key`` an earlier row already has is refused at that row's ``key``, so the
    console puts the problem beside the repeated field. A ``ValidationError`` raised inside a
    field validator joins the outer error with the field's location in front of its own."""
    seen: set[Any] = set()
    repeats: list[InitErrorDetails] = []
    for index, row in enumerate(rows):
        value = getattr(row, key)
        if value in seen:
            text = str(value.value if isinstance(value, StrEnum) else value)
            error = PydanticCustomError(
                "duplicate", "{value} is already used by an earlier row", {"value": text}
            )
            repeats.append(InitErrorDetails(type=error, loc=(index, key), input=text))
        seen.add(value)
    if repeats:
        raise ValidationError.from_exception_data(title, repeats)


def refuse_below(value: float, low: float) -> None:
    """The error ``Field(ge=low)`` gives, for a bound only input is held to."""
    if value < low:
        raise PydanticCustomError(
            "greater_than_equal", "Input should be greater than or equal to {ge}", {"ge": low}
        )


def refuse_above(value: float, high: float) -> None:
    """The error ``Field(le=high)`` gives, for a bound only input is held to."""
    if value > high:
        raise PydanticCustomError(
            "less_than_equal", "Input should be less than or equal to {le}", {"le": high}
        )


class Channel(StrEnum):
    LIGHT = "light"
    EXHAUST = "exhaust"
    FAN = "fan"
    PUMP = "pump"


class Ownership(StrEnum):
    DEVICE = "device"  # the AC5 timer runs it; GrowBridge only reads
    HOST = "host"  # the executor writes it


class RightKind(StrEnum):
    STAGE = "stage"
    MANUAL = "manual"
    CARE = "care"
    TEST = "test"  # an operator's short on-site device test on an idle greenhouse
    PROTECTION = "protection"
    HAND = "hand"  # an operator's hand control of an idle greenhouse (manual device panel)


class ActionState(StrEnum):
    PENDING = "pending"  # 待发送
    MAYBE_SENT = "maybe_sent"  # 可能已发送
    CONFIRMED = "confirmed"  # 已回读确认
    UNKNOWN = "unknown"  # 结果未知
    FAILED = "failed"  # 失败
    VOID = "void"  # 作废


class Entry(StrEnum):
    LAN = "lan"
    OVERLAY = "overlay"


LEVEL_RANGES: dict[Channel, tuple[int, int]] = {
    Channel.LIGHT: (0, 100),
    Channel.EXHAUST: (0, 100),
    Channel.FAN: (0, 10),
    Channel.PUMP: (0, 1),
}


def check_level(channel: Channel, level: int) -> int:
    low, high = LEVEL_RANGES[channel]
    if not low <= level <= high:
        raise ValueError(f"{channel.value} level {level} is outside {low}..{high}")
    return level


def below_minimum(level: int, minimum: int) -> bool:
    """A running level under the controller's minimum (design 2026-12-07-exhaust-minimum): the
    controller would run the channel at its minimum instead. 0 is off, never below it."""
    return 0 < level < minimum


# --- run sheet --------------------------------------------------------------------------------


class Condition(Model):
    op: Literal[">", ">=", "<", "<="]
    value: float

    def holds(self, reading: float) -> bool:
        return {
            ">": reading > self.value,
            ">=": reading >= self.value,
            "<": reading < self.value,
            "<=": reading <= self.value,
        }[self.op]


class RuleAction(Model):
    channel: Channel
    level: int

    @model_validator(mode="after")
    def _in_range(self) -> "RuleAction":
        check_level(self.channel, self.level)
        return self


class TimedAction(Model):
    id: str
    channel: Channel
    at: str = Field(pattern=TIME_OF_DAY)  # project-local HH:MM
    level: int
    evidence: str | None = None

    @model_validator(mode="after")
    def _in_range(self) -> "TimedAction":
        check_level(self.channel, self.level)
        return self

    @property
    def minute(self) -> int:
        return int(self.at[:2]) * 60 + int(self.at[3:])


def scheduled_level(actions: Iterable[TimedAction], minute: int) -> int | None:
    """Level set by the latest action at or before ``minute`` of the day.

    Before the first action of the day the previous day's last action still applies, which is
    what aligns a channel to its original schedule after a missed timer.
    """
    ordered = sorted(actions, key=lambda action: action.minute)
    if not ordered:
        return None
    due = [action for action in ordered if action.minute <= minute]
    return (due[-1] if due else ordered[-1]).level


class FeedbackRule(Model):
    id: str
    sensor: str
    position: str
    unit: str
    validity_seconds: float
    trigger: Condition
    recover: Condition
    duration_seconds: float
    action: RuleAction
    release: RuleAction | None = None
    min_switch_seconds: float = 0
    on_missing: Literal["hold", "pause"] = "hold"
    priority: int = 0
    evidence: str | None = None


class CareRule(Model):
    id: str
    channel: Channel
    schedule: tuple[TimedAction, ...]

    @field_validator("schedule")
    @classmethod
    def _unique_steps(
        cls, steps: tuple[TimedAction, ...], info: ValidationInfo
    ) -> tuple[TimedAction, ...]:
        """The executor writes a care step with cause ``care:<care id>/<step id>``, which goes into
        the write's request id with the channel, level and day: two steps of one id in one care
        rule could get one request id, and the second write would be filed as a retry of the
        first. Planning names a step ``<care id>/<step id>`` in its findings too. Another care
        rule may use the same step id."""
        if is_input(info):  # input only: a stored run sheet still loads
            refuse_repeats(steps, "id", "CareRule")
        return steps


class ProtectionRule(Model):
    id: str
    sensor: str
    unit: str
    validity_seconds: float
    trigger: Condition
    duration_seconds: float
    action: RuleAction

    @field_validator("validity_seconds", "duration_seconds")
    @classmethod
    def _not_negative(cls, value: float, info: ValidationInfo) -> float:
        if is_input(info):  # input only: a stored configuration still loads
            refuse_below(value, 0)
        return value


MAX_FROZEN_MINUTES = 1440.0
MAX_FROZEN_GAP_SECONDS = 3600.0
DEFAULT_FROZEN_MINUTES = {"temp": 120.0, "humi": 60.0, "co2": 60.0, "tempSoil": 240.0}


class FrozenCheck(Model):
    """How long a sensor may report exactly the same value before it is flagged as frozen.
    A sensor missing from ``minutes`` is not checked; an empty dict checks nothing."""

    minutes: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_FROZEN_MINUTES))
    max_gap_seconds: float = 600.0

    @model_validator(mode="after")
    def _within_bounds(self) -> "FrozenCheck":
        bad = [name for name, value in self.minutes.items() if not 0 < value <= MAX_FROZEN_MINUTES]
        if bad:
            raise ValueError(
                f"frozen minutes must be above 0 and at most {MAX_FROZEN_MINUTES:g}; "
                f"not for {', '.join(bad)}"
            )
        if not 0 < self.max_gap_seconds <= MAX_FROZEN_GAP_SECONDS:
            raise ValueError(
                f"frozen max_gap_seconds must be above 0 and at most {MAX_FROZEN_GAP_SECONDS:g}"
            )
        return self


class FrozenPeriod(Model):
    """A sensor that has reported exactly ``value`` since ``first_at`` and has not yet recovered."""

    period_id: str
    sensor: str
    value: float
    first_at: float
    opened_at: float


class SafetyConfig(Model):
    version: int
    rules: tuple[ProtectionRule, ...]
    frozen: FrozenCheck = Field(default_factory=FrozenCheck)
    approved_by: str | None = None
    approved_at: float | None = None

    @field_validator("rules")
    @classmethod
    def _unique_ids(
        cls, rules: tuple[ProtectionRule, ...], info: ValidationInfo
    ) -> tuple[ProtectionRule, ...]:
        if is_input(info):  # the executor keeps one state per rule id
            refuse_repeats(rules, "id", "SafetyConfig")
        return rules

    @model_validator(mode="after")
    def _finite(self) -> "SafetyConfig":
        require_finite(self, "Safety configuration")
        return self


class ChannelPlan(Model):
    channel: Channel
    ownership: Ownership
    retained_level: int | None = None  # state the channel may keep while paused or offline
    max_tolerance_seconds: float | None = None
    onsite_handling: str = ""

    @field_validator("retained_level")
    @classmethod
    def _in_range(cls, level: int | None, info: ValidationInfo) -> int | None:
        channel = info.data.get("channel")  # absent when the channel itself was refused
        if level is not None and channel is not None and is_input(info):
            low, high = LEVEL_RANGES[channel]
            refuse_below(level, low)
            refuse_above(level, high)
        return level


MAX_PLANNED_IRRIGATION_SECONDS = 60.0  # the upper bound of max_pump_seconds in the settings
TaskKind = Literal["irrigation", "measurement", "photo"]


class ManualTask(Model):
    """A task someone on site does each day at ``at`` (project-local time).

    An irrigation with ``seconds`` is a planned pump run: a person on the LAN entry starts it
    from the stage page without taking the stage over, or, when ``automatic`` is set and the
    local ``auto_irrigation`` switch is on, the host starts it at its time. Without ``seconds``
    it is watering by hand.
    """

    id: str
    # the description reaches the planner through the run sheet tools' input schemas
    kind: TaskKind = Field(
        description='"irrigation": watering, by hand or as a pump run of "seconds". '
        '"measurement": a person on site measures and enters a value; every protocol variable '
        'recorded by hand needs one. "photo": a person takes a picture; it records no value, '
        "so it never stands in for a measurement."
    )
    at: str = Field(pattern=TIME_OF_DAY)
    make_up_allowed: bool = False
    seconds: float | None = Field(default=None, gt=0, le=MAX_PLANNED_IRRIGATION_SECONDS)
    automatic: bool = False  # the host starts this planned pump run itself (needs the local switch)

    @model_validator(mode="after")
    def _pump_run_is_irrigation(self) -> "ManualTask":
        if self.seconds is not None and self.kind != "irrigation":
            raise ValueError("only an irrigation task has a pump run time (seconds)")
        if self.automatic and (self.kind != "irrigation" or self.seconds is None):
            raise ValueError("only a planned irrigation (with seconds) can be automatic")
        return self

    @model_serializer(mode="wrap")
    def _without_unset_seconds(self, handler):
        # A task without a pump run dumps as it did before the field existed, so the digest
        # of a run sheet approved earlier stays the same; so does a task that is not automatic.
        data = handler(self)
        if isinstance(data, dict):
            if data.get("seconds") is None:
                data.pop("seconds", None)
            if not data.get("automatic"):
                data.pop("automatic", None)
        return data


class TaskRecord(Model):
    """What happened to one daily occurrence of a manual task (append-only; the latest counts).

    ``due_at`` names the occurrence (UTC); ``done_at`` is when it was done, as the operator
    states it, never later than when it was recorded. A planned irrigation run from the stage
    page records the action request in ``irrigation_request_id`` and the seconds the pump ran;
    a run cut short or not confirmed is ``partial``, with why in ``ended_early``. ``not_run`` is
    the system saying a run did not happen (``not_run_reason``); ``skipped`` is a person's decision.
    """

    id: str
    experiment_id: str
    stage_id: str
    task_id: str
    kind: TaskKind
    due_at: float
    outcome: Literal["done", "skipped", "partial", "not_run"]
    done_at: float | None = None
    operator: str
    recorded_at: float
    note: str = ""
    irrigation_request_id: str | None = None
    ran_seconds: float | None = None
    ended_early: str | None = None
    # a message code for ended_early (task_end family); old records have none
    ended_early_code: str | None = None
    ended_early_params: dict[str, Any] = Field(default_factory=dict)
    # ``not_run``: the system did not run it (not a person skipping it), and the condition why
    not_run_reason: str | None = None

    @model_validator(mode="after")
    def _done_has_a_time(self) -> "TaskRecord":
        if (self.outcome not in ("skipped", "not_run")) != (self.done_at is not None):
            raise ValueError(
                "a done or partial task has a done_at time, a skipped or not-run one has none"
            )
        if (self.outcome == "not_run") != bool(self.not_run_reason):
            raise ValueError("a not-run task names the condition why, and only a not-run one")
        if (self.outcome == "partial") != (self.ended_early is not None):
            raise ValueError("a partial task says why it ended early, and only a partial one")
        require_finite(self, "Task record")
        return self


class SamplingPlan(Model):
    interval_seconds: float
    max_gap_seconds: float


class RunSheet(Model):
    id: str
    project_id: str
    experiment_id: str
    stage_id: str
    protocol_id: str
    protocol_version: int
    device_id: str
    version: int
    timezone: str
    channels: tuple[ChannelPlan, ...]
    duration_seconds: float
    sampling: SamplingPlan
    max_wait_seconds: float
    on_expiry: Literal["stay_paused", "stop"] = "stay_paused"
    timed_actions: tuple[TimedAction, ...] = ()
    feedback_rules: tuple[FeedbackRule, ...] = ()
    care_rules: tuple[CareRule, ...] = ()
    manual_tasks: tuple[ManualTask, ...] = ()
    end_actions: tuple[RuleAction, ...] = ()

    @field_validator("timed_actions", "manual_tasks", "end_actions", "feedback_rules", "care_rules")
    @classmethod
    def _unique_rows(cls, rows: tuple[Model, ...], info: ValidationInfo) -> tuple[Model, ...]:
        """One id names one row. A timed action's or manual task's id names it in the action
        records and task records. The executor keeps one state per feedback rule id (trigger
        timer, switch gap) and writes with cause ``rule:<id>``: two rules of one id would share a
        state. The executor writes a care step with cause ``care:<care id>/<step id>`` and planning
        names it ``<care id>/<step id>`` in its findings, which needs both parts to name one step.
        An end action has no id, and its channel names it (``end:<channel>``)."""
        if is_input(info):
            key = "channel" if info.field_name == "end_actions" else "id"
            refuse_repeats(rows, key, "RunSheet")
        return rows

    @model_validator(mode="after")
    def _structure(self) -> "RunSheet":
        channels = [plan.channel for plan in self.channels]
        if len(channels) != len(set(channels)):
            raise ValueError("Each channel may appear once in a run sheet")
        try:
            ZoneInfo(self.timezone)
        except (KeyError, ValueError) as error:
            raise ValueError(f"Unknown timezone {self.timezone!r}") from error
        return self

    @model_validator(mode="after")
    def _finite(self) -> "RunSheet":
        require_finite(self, "Run sheet")  # an infinite duration or interval is no plan either
        return self

    def plan(self, channel: Channel) -> ChannelPlan | None:
        return next((plan for plan in self.channels if plan.channel is channel), None)

    def host_channels(self) -> tuple[Channel, ...]:
        return tuple(plan.channel for plan in self.channels if plan.ownership is Ownership.HOST)

    def local_minute(self, at: float) -> int:
        local = datetime.fromtimestamp(at, ZoneInfo(self.timezone))
        return local.hour * 60 + local.minute

    def expected_levels(self, at: float) -> dict[Channel, int]:
        """Timed-action target of each host-controlled channel at UTC time ``at``."""
        return self._levels(self.timed_actions, at)

    def care_levels(self, at: float) -> dict[Channel, int]:
        """Care-rule target of each host-controlled channel at UTC time ``at``."""
        return self._levels((step for rule in self.care_rules for step in rule.schedule), at)

    def _levels(self, actions: Iterable[TimedAction], at: float) -> dict[Channel, int]:
        hosted = set(self.host_channels())
        grouped: dict[Channel, list[TimedAction]] = {}
        for action in actions:
            if action.channel in hosted:
                grouped.setdefault(action.channel, []).append(action)
        minute = self.local_minute(at)
        return {channel: scheduled_level(items, minute) for channel, items in grouped.items()}


# --- research protocol ------------------------------------------------------------------------


class Treatment(Model):
    id: str
    name: str
    description: str = ""
    factors: dict[str, float | str] = Field(default_factory=dict)


class Allocation(Model):
    round: int
    block: int
    unit: str
    treatment_id: str


class AnalysisPlan(Model):
    primary_endpoint: str
    target_effect: float
    method: str
    script_sha256: str | None = None
    exclusion_rules: tuple[str, ...] = ()
    max_missing_fraction: float = 0.2
    max_deviation_fraction: float = 0.1


class ResearchProtocol(Model):
    id: str
    project_id: str
    version: int
    question: str
    hypothesis: str
    crop: str
    batch: str
    treatments: tuple[Treatment, ...]
    control_treatment_id: str
    allocations: tuple[Allocation, ...]
    randomization_seed: int
    analysis: AnalysisPlan
    stages: tuple[str, ...]
    rounds: int
    blocks: int
    experimental_unit: str = "tent"
    variables: tuple[str, ...] = ()  # catalog IDs of every variable this protocol measures
    crop_taxon: str = ""  # NCBI Taxonomy CURIE of the crop species, NCBITaxon:<number>
    cultivar: str = ""

    @model_serializer(mode="wrap")
    def _without_empty_fields(self, handler):
        # A protocol without these fields dumps as it did before they existed, so the digest
        # of a protocol saved earlier stays the same.
        data = handler(self)
        if isinstance(data, dict):
            for name in ("variables", "crop_taxon", "cultivar"):
                if not data.get(name):
                    data.pop(name, None)
        return data


# --- records ----------------------------------------------------------------------------------


class SampleRecord(Model):
    id: str
    experiment_id: str | None
    stage_id: str | None
    device_id: str
    captured_at: float | None  # None when the device gave no capture time
    received_at: float
    clock_synced: bool
    source: SampleKind = "planned"
    quality: Quality = "ok"
    data: dict[str, Any] = Field(default_factory=dict)


class ActionRecord(Model):
    request_id: str
    state: ActionState
    channel: Channel
    planned_level: int
    right_number: int
    right_kind: RightKind
    trigger: str
    created_at: float
    operator: str | None = None
    experiment_id: str | None = None
    stage_id: str | None = None
    sent_at: float | None = None
    confirmed_at: float | None = None
    confirmed_level: int | None = None
    error: str | None = None
    # a message code for ``error`` (receipt family) with its params; old records have none
    error_code: str | None = None
    error_params: dict[str, Any] = Field(default_factory=dict)
    supersedes: str | None = None  # the unknown or failed request this one redoes
    settled_at: float | None = None  # when an operator recorded an on-site check
    ran_seconds: float | None = None  # an irrigation: how long the pump was held on
    ended_early: str | None = None  # an irrigation ended before its time: why
    ended_early_code: str | None = None  # the same as a message code (task_end family)
    ended_early_params: dict[str, Any] = Field(default_factory=dict)
    # a power outlet switch: the outlet's number; ``channel`` is what it powers, level 1 on, 0 off
    outlet: int | None = None


class ManualMeasurement(Model):
    id: str
    experiment_id: str
    batch: str
    plant_id: str
    layout_version: str
    measured_at: float
    position: str
    method: str
    metric: str
    value: float
    unit: str
    operator: str
    corrects: str | None = None  # the record this one corrects; raw records are never edited


class ApplicabilityRange(Model):
    """One condition under which a card holds: a catalog variable within [min, max]."""

    variable: str
    min: float | None = Field(default=None, allow_inf_nan=False)
    max: float | None = Field(default=None, allow_inf_nan=False)


class EvidenceCard(Model):
    id: str
    source_class: Literal["handbook", "paper", "local"]
    citation: str
    claim: str
    value: float | None = None
    unit: str | None = None
    verified: bool = False
    calibrated: bool = True  # False shows as "未校准" (light conversion without local measurement)
    variable: str | None = None
    conditions: tuple[ApplicabilityRange, ...] = ()
    crop_taxon: str = ""
    cultivar: str = ""
    growth_stage: str = ""
    conditions_note: str = ""
    # Where a literature card came from: the archived source file and the quote taken from it.
    source_url: str = ""
    doi: str = ""
    source_sha256: str = ""
    quote: str = ""
    quote_from: Literal["", "full_text", "abstract"] = ""
    accessed_at: str = ""  # YYYY-MM-DD

    @model_serializer(mode="wrap")
    def _without_empty_fields(self, handler):
        # A card without the newer fields dumps as it did before they existed.
        data = handler(self)
        if isinstance(data, dict):
            for name in (
                "variable",
                "conditions",
                "crop_taxon",
                "cultivar",
                "growth_stage",
                "conditions_note",
                "source_url",
                "doi",
                "source_sha256",
                "quote",
                "quote_from",
                "accessed_at",
            ):
                if not data.get(name):
                    data.pop(name, None)
        return data


class EvidenceCheck(Model):
    """The automatic checks made when a card was proposed, stored beside the card."""

    card_id: str
    at: float
    source_kind: Literal["web", "openalex"]
    quote_found: bool
    value_in_quote: bool | None = None  # None: the card has no value
    doi_matches: bool | None = None  # None: the card has no DOI


class Snapshot(Model):
    id: str
    experiment_id: str
    version: int
    created_at: float
    manifest_sha256: str
    complete: bool
    coverage: float
    gaps: tuple[tuple[float, float], ...] = ()
    files: dict[str, str] = Field(default_factory=dict)  # relative path -> sha256


class Artifact(Model):
    id: str
    task_id: str
    kind: str
    path: str
    sha256: str
    label: Label
    snapshot_id: str | None = None
    code_sha256: str | None = None
    environment: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    limitations: tuple[str, ...] = ()


class Budget(Model):
    max_calls: int
    max_cost: float
    max_revisions: int = 3
    max_delegation_depth: int = 2


class ResearchTask(Model):
    id: str
    project_id: str
    question: str
    owner_role: str
    budget: Budget
    trigger_event_id: str
    correlation_id: str
    constraints: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    input_refs: tuple[str, ...] = ()
    expected_artifacts: tuple[str, ...] = ()
    parent_task_id: str | None = None
    deadline: float | None = None
    # the console language the goal came in; None on a task made before it was recorded
    language: Literal["en", "zh"] | None = None
    state: TaskState = TaskState.IN_PROGRESS


class Approval(Model):
    id: str
    run_sheet_id: str
    run_sheet_version: int
    run_sheet_digest: str
    project_id: str
    experiment_id: str
    stage_id: str
    device_id: str
    capability_version: str
    recovery_number: int
    operator: str
    approved_at: float
    voided_at: float | None = None


class WriteRight(Model):
    number: int
    kind: RightKind
    device_id: str
    recovery_number: int
    granted_at: float
    channels: tuple[Channel, ...] = ()
    levels: tuple[RuleAction, ...] = ()  # the only values a care or protection right may write
    experiment_id: str | None = None
    stage_id: str | None = None
    run_sheet_digest: str | None = None
    operator: str | None = None
    revoked_at: float | None = None
