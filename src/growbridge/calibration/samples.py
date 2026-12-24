"""Reads the archived samples a step uses. The archive is only read, never marked or changed.

The device comes from the record and never from its id, whose form differs. A sample stored
without its device (``unknown``) is no device's, so no step uses it.
"""

import math
from collections.abc import Mapping
from typing import Any

from growbridge.archive.db import Database
from growbridge.archive.models import SampleRecord
from growbridge.calibration.models import (
    SENSORS,
    AutoPart,
    NewRun,
    StepPlan,
    StepSample,
    StepSummary,
)
from growbridge.calibration.settle import summarise
from growbridge.outlets import light_level

# by time alone (index samples_by_time): without a stage, a sample belongs to no experiment
IN_WINDOW = "SELECT at, body FROM samples WHERE at >= ? AND at <= ? ORDER BY at, id"


def measure(
    archive: Database, run: NewRun, plan: StepPlan, start: float, end: float
) -> StepSummary:
    """A step's summary from the archived samples of a window, both ends included. The same
    window gives the same summary, digest included, for as long as no sample is added to it."""
    rows = archive.query(IN_WINDOW, (start, end))
    found = (
        step_sample(row["at"], SampleRecord.model_validate_json(row["body"]), run, plan.part)
        for row in rows
    )
    used = [s for s in found if s and (s.light, s.exhaust) == (plan.light, plan.exhaust)]
    return summarise(plan.part, used, start, end)


def step_sample(at: float, record: SampleRecord, run: NewRun, part: AutoPart) -> StepSample | None:
    """What a sample says, or None when it cannot count: another device's, a doubtful quality or
    clock, or a sensor of the part or a level that is not there."""
    if record.device_id != run.device_id or record.quality != "ok" or not record.clock_synced:
        return None
    sensors = _sensors(record.data, part)
    light = _light(record.data, run.light_outlet)
    exhaust = _module_level(record.data, "blower")
    if sensors is None or light is None or exhaust is None:
        return None
    return StepSample(id=record.id, at=at, sensors=sensors, light=light, exhaust=exhaust)


def _sensors(data: Mapping[str, Any], part: AutoPart) -> dict[str, float] | None:
    block = data.get("sensor")
    if not isinstance(block, dict):
        return None
    values = {name: _number(block.get(name)) for name in SENSORS[part]}
    found = {name: value for name, value in values.items() if value is not None}
    return found if len(found) == len(values) else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:  # an int beyond float range
        return None


def _module_level(data: Mapping[str, Any], module: str) -> int | None:
    """The level a module runs at, 0 while it is off; None when the sample shows no whole level."""
    block = data.get(module)
    if not isinstance(block, dict):
        return None
    if not block.get("on"):
        return 0
    level = _number(block.get("level"))
    return int(level) if level is not None and level.is_integer() else None


def _light(data: Mapping[str, Any], outlet: int | None) -> int | None:
    """The light's level as control counts it (0 while its switched outlet is off), but only a
    whole one: control cuts off the fraction."""
    if _module_level(data, "light") is None:
        return None
    return light_level(data, outlet)
