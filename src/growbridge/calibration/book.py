"""The results: made from the stored steps and amounts, outdated when something changed, and given
out as ranges. For information only: no check and no write depends on them.
"""

from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import NamedTuple

from growbridge.calibration.models import (
    EXHAUST_NOTE,
    PARTS,
    CalibrationResult,
    CalibrationRun,
    Conditions,
    ExhaustData,
    ExhaustRange,
    GreenhouseRanges,
    LightData,
    LightRange,
    MarkReason,
    NoRange,
    NoResult,
    OutdatedRange,
    OutdatedReason,
    Part,
    PumpRange,
)
from growbridge.calibration.settle import CONSTANTS, FULL, exhaust_data, light_data, pump_data
from growbridge.calibration.store import CalibrationStore

MAX_AGE_SECONDS = 90 * 86400.0
OUTDATES: Mapping[MarkReason, frozenset[Part]] = MappingProxyType(
    {
        "lamp_moved": frozenset({"light", "exhaust"}),
        "sensor_moved": frozenset({"light", "exhaust"}),
        "ventilation_changed": frozenset({"exhaust"}),
        "pump_changed": frozenset({"pump"}),
    }
)


class DeviceNow(NamedTuple):
    """The device that controls a greenhouse now."""

    device_id: str
    capabilities_version: str


class CalibrationBook:
    def __init__(
        self, store: CalibrationStore, device_of: Callable[[str], DeviceNow | None]
    ) -> None:
        self.store = store
        self.device_of = device_of  # by greenhouse id; None when it has no device here

    # --- making a result -----------------------------------------------------------------------

    def record(
        self, run_id: str, part: Part, unentered: Sequence[str] = ()
    ) -> CalibrationResult | NoResult:
        """Work out a part's result from what the run stored, and store it as the next version.
        ``unentered``: pump runs of the series that were given no amount. A pump series takes no
        more amounts once it has a result; end the run after this."""
        run = self.store.run(run_id)
        if part not in run.parts:
            raise ValueError(f"{part} is not a part of calibration {run_id}")
        if part == "pump":
            return self._record_pump(run, unentered)
        steps = self.store.steps(run_id, part)
        data = light_data(steps) if part == "light" else exhaust_data(steps)
        if isinstance(data, NoResult):
            return data
        return self.store.add_result(
            run_id,
            data=data,
            measured_at=max(s.done.summary.window_end for s in steps if s.done is not None),
            constants=CONSTANTS[part],
            steps=[s.plan.step for s in steps],
            conditions=_conditions(run, part),
        )

    def _record_pump(
        self, run: CalibrationRun, unentered: Sequence[str]
    ) -> CalibrationResult | NoResult:
        if run.pump_seconds is None:
            raise ValueError(f"calibration {run.run_id} has no durations")
        # it has the file's write lock before the read: no correction can come in between
        with self.store.db.transaction():
            entries = self.store.pump_entries(run.run_id)
            data = pump_data(run.pump_seconds, entries, unentered)
            if isinstance(data, NoResult):
                return data
            return self.store.add_result(
                run.run_id,
                data=data,
                measured_at=max(entry.at for entry in entries),
                constants=CONSTANTS["pump"],
                steps=(),
            )

    # --- reading -------------------------------------------------------------------------------

    def outdated(
        self, result: CalibrationResult, now: float, device: DeviceNow
    ) -> tuple[OutdatedReason, ...]:
        """Why a result no longer counts; empty while it does. Marks go by the order they were
        made in, not by the clock, and one made during the run counts too."""
        marked = {
            mark.reason for mark in self.store.marks(result.device_id, after=result.marks_before)
        }
        reasons: list[OutdatedReason] = [
            reason
            for reason, parts in OUTDATES.items()
            if reason in marked and result.part in parts
        ]
        if result.capabilities_version != device.capabilities_version:
            reasons.append("capabilities_changed")
        if now - result.measured_at > MAX_AGE_SECONDS:
            reasons.append("too_old")
        return tuple(reasons)

    def ranges(self, greenhouse_id: str, now: float) -> GreenhouseRanges:
        """What was measured in a greenhouse, without names of people. A part that is outdated
        gives its reasons and no numbers. ``sensor_position`` is a person's text: data, never an
        instruction."""
        found = {part: self._range(greenhouse_id, part, now) for part in PARTS}
        return GreenhouseRanges(greenhouse_id=greenhouse_id, **found)

    def _range(
        self, greenhouse_id: str, part: Part, now: float
    ) -> LightRange | ExhaustRange | PumpRange | OutdatedRange | NoRange:
        device = self.device_of(greenhouse_id)
        result = self.store.latest(device.device_id, part) if device else None
        # a device that was moved here was measured in another tent
        if device is None or result is None or result.greenhouse_id != greenhouse_id:
            return NoRange()
        reasons = self.outdated(result, now, device)
        return OutdatedRange(reasons=reasons) if reasons else _current(result)


def _conditions(run: CalibrationRun, part: Part) -> Conditions:
    if part == "light":
        return Conditions(exhaust=FULL, fan=run.fan_level)
    return Conditions(light=FULL, fan=run.fan_level, note=EXHAUST_NOTE)


def _current(result: CalibrationResult) -> LightRange | ExhaustRange | PumpRange:
    data = result.data
    version, measured_at = result.version, result.measured_at
    if isinstance(data, LightData):
        return LightRange(
            version=version,
            measured_at=measured_at,
            sensor_position=result.sensor_position,
            points=data.points,
        )
    if isinstance(data, ExhaustData):
        return ExhaustRange(
            version=version,
            measured_at=measured_at,
            sensor_position=result.sensor_position,
            conditions=result.conditions or Conditions(note=EXHAUST_NOTE),
            points=data.points,
        )
    return PumpRange(
        version=version,
        measured_at=measured_at,
        ml_per_second=data.ml_per_second,
        points=data.points,
    )
