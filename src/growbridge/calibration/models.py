"""The records of a tent calibration, and what is given out from them."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from growbridge.archive.models import Model

Part = Literal["light", "exhaust", "pump"]
AutoPart = Literal["light", "exhaust"]  # measured by itself, in steps
PARTS: tuple[Part, ...] = ("light", "exhaust", "pump")
# what the samples of a part's steps must hold
SENSORS: Mapping[AutoPart, tuple[str, ...]] = MappingProxyType(
    {"light": ("ppfd", "temp"), "exhaust": ("temp", "humi")}
)

RunStatus = Literal["running", "finished", "stopped"]
StopReason = Literal[
    "operator",
    "protected",
    "too_warm",
    "level_changed",
    "hand_ended",
    "refused",
    "write_unconfirmed",
    "link_lost",
    "readings_missing",
    "sensor_frozen",
    "clock_untrusted",
    "restart",
    "ambient_light",
    "no_light",
]
MarkReason = Literal["lamp_moved", "sensor_moved", "ventilation_changed", "pump_changed"]
OutdatedReason = MarkReason | Literal["capabilities_changed", "too_old"]
NoResultReason = Literal[
    "unfinished",
    "no_response",
    "reference_not_settled",
    "too_few_points",
    "not_increasing",
    "clock_stepped",
]

Constant = float | tuple[int, ...]  # a limit, or the levels tried

MAX_ML = 5000.0
UNCERTAINTY_NOTE = (
    "The uncertainty is how much the readings varied during the calibration. It does not include"
    " the accuracy of the sensor itself, which is not known."
)
EXHAUST_NOTE = (
    "Measured without plants, with the light at full, in the room as it was that day. With"
    " plants the humidity is usually higher."
)


class Record(Model):
    """A number that is not finite is refused: it could not be read back."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


# --- runs and their steps -------------------------------------------------------------------------


class NewRun(Record):
    """What a run (or a pump series) starts with; none of it changes afterwards."""

    greenhouse_id: str
    device_id: str
    operator: str
    session_id: str  # the hand-control session
    parts: tuple[Part, ...] = Field(min_length=1)
    capabilities_version: str
    sensor_position: str = Field(default="", max_length=200)  # a person's words: data only
    empty_confirmed: bool = False  # the operator confirmed that the plants are out
    # the outlet switched with the light: needed to read the light's level from a sample again
    light_outlet: int | None = None
    fan_level: int | None = None
    pump_seconds: tuple[float, float] | None = None  # a series' short and long duration

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if len(set(self.parts)) != len(self.parts):
            raise ValueError("a part is named twice")
        if "pump" in self.parts:
            if len(self.parts) > 1:
                raise ValueError("a pump series is a run of its own")
            if self.pump_seconds is None or not 0 < self.pump_seconds[0] < self.pump_seconds[1]:
                raise ValueError("a pump series needs a short and a longer duration")
            return self
        if self.pump_seconds is not None:
            raise ValueError("only a pump series has durations")
        if not self.empty_confirmed or not self.sensor_position.strip():
            raise ValueError("needs the plants out and the sensor's position")
        return self


class CalibrationRun(NewRun):
    run_id: str
    started_at: float
    marks_before: int  # the newest mark at the start: later ones count against its results
    status: RunStatus = "running"
    stop_reason: StopReason | None = None
    ended_at: float | None = None


class StepPlan(Record):
    run_id: str
    step: int  # counts through all parts of the run
    part: AutoPart
    light: int
    exhaust: int
    request_ids: tuple[str, ...]  # of the writes that set the levels
    planned_at: float


class StepSample(Record):
    """What one raw sample says about a step: the sensors of its part, and the levels."""

    id: str
    at: float
    sensors: dict[str, float]
    light: int
    exhaust: int


class Stat(Record):
    mean: float
    sd: float
    low: float
    high: float
    half_change: float | None  # the second half's mean minus the first's; None: a half is empty


class StepSummary(Record):
    """The samples used in a window, both ends included; ``samples_digest`` covers each of them
    in order of time: its id, time, sensor values and levels."""

    window_start: float
    window_end: float
    samples: int
    first_sample: str | None
    last_sample: str | None
    samples_digest: str
    sensors: dict[str, Stat]
    settled: bool


class StepDone(Record):
    run_id: str
    step: int
    confirmed_at: float  # when the levels were read back
    summary: StepSummary


class Step(Record):
    plan: StepPlan
    done: StepDone | None = None


class PumpEntry(Record):
    entry_id: str
    run_id: str
    request_id: str  # the pump run that was measured
    seconds: float = Field(gt=0)  # as asked for
    ran_seconds: float = Field(gt=0)  # as the receipt says
    ml: float = Field(gt=0, le=MAX_ML)
    operator: str
    at: float
    corrects: str | None = None  # the entry this one takes the place of


class Mark(Record):
    """A person says that something was moved or changed."""

    greenhouse_id: str
    device_id: str
    reason: MarkReason
    operator: str
    at: float
    note: str = Field(default="", max_length=500)


class StoredMark(Mark):
    seq: int


# --- results --------------------------------------------------------------------------------------


class LightPoint(Record):
    level: int
    ppfd: float
    uncertainty: float


class ExhaustPoint(Record):
    """The climate at an exhaust level, and how far it is above the reference with the light off."""

    exhaust: int | float
    temp: float
    temp_uncertainty: float
    temp_rise: float
    humi: float
    humi_uncertainty: float
    humi_rise: float


class PumpPoint(Record):
    seconds: float
    ran_seconds: float  # the mean
    ml: float
    uncertainty: float
    runs: int


class UnusableLevel(Record):
    level: int
    reason: Literal["not_settled", "visits_differ"]


class LightData(Record):
    part: Literal["light"] = "light"
    points: tuple[LightPoint, ...]
    background: LightPoint  # with the light at 0; not a point to convert with
    unusable: tuple[UnusableLevel, ...] = ()


class ExhaustData(Record):
    part: Literal["exhaust"] = "exhaust"
    points: tuple[ExhaustPoint, ...]
    unusable: tuple[UnusableLevel, ...] = ()


class PumpData(Record):
    part: Literal["pump"] = "pump"
    points: tuple[PumpPoint, ...]
    ml_per_second: float
    unentered: tuple[str, ...] = ()  # pump runs of the series that were given no amount


PartData = Annotated[LightData | ExhaustData | PumpData, Field(discriminator="part")]


class NoResult(Record):
    reason: NoResultReason


class Conditions(Record):
    """What was kept the same; a level is None when it was the one that changed."""

    plants: Literal[False] = False
    light: int | None = None
    exhaust: int | None = None
    fan: int | None = None
    note: str = ""


class CalibrationResult(Record):
    greenhouse_id: str
    device_id: str
    version: int
    supersedes: int | None
    run_id: str
    measured_at: float
    recorded_at: float
    method_version: int
    constants: dict[str, Constant]
    capabilities_version: str
    sensor_position: str
    marks_before: int
    conditions: Conditions | None
    steps: tuple[int, ...]
    data: PartData
    uncertainty_note: str = UNCERTAINTY_NOTE

    @property
    def part(self) -> Part:
        return self.data.part


# --- conversions ----------------------------------------------------------------------------------


class NotMeasured(Record):
    """No value: ``low`` and ``high`` bound the measured range, or the gap that is not bridged,
    in the unit that was asked with."""

    reason: Literal["no_points", "out_of_range", "unusable_between", "not_increasing"]
    low: float | None = None
    high: float | None = None


class LightEstimate(Record):
    level: int | float
    ppfd: float
    uncertainty: float
    interpolated: bool


class ClimateEstimate(ExhaustPoint):
    interpolated: bool


class PumpEstimate(Record):
    seconds: float
    ml: float
    uncertainty: float
    interpolated: bool


# --- what other parts of DiAGRI read --------------------------------------------------------------


class NoRange(Record):
    status: Literal["not_measured"] = "not_measured"


class OutdatedRange(Record):
    """Only the reasons: old numbers are not given out."""

    status: Literal["outdated"] = "outdated"
    reasons: tuple[OutdatedReason, ...]
    points: tuple[()] = ()


class LightRange(Record):
    status: Literal["current"] = "current"
    version: int
    measured_at: float
    sensor_position: str
    points: tuple[LightPoint, ...]


class ExhaustRange(Record):
    status: Literal["current"] = "current"
    version: int
    measured_at: float
    sensor_position: str
    conditions: Conditions
    points: tuple[ExhaustPoint, ...]


class PumpRange(Record):
    status: Literal["current"] = "current"
    version: int
    measured_at: float
    ml_per_second: float
    points: tuple[PumpPoint, ...]


class GreenhouseRanges(Record):
    greenhouse_id: str
    light: LightRange | OutdatedRange | NoRange
    exhaust: ExhaustRange | OutdatedRange | NoRange
    pump: PumpRange | OutdatedRange | NoRange
