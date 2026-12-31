"""The live environment view (GET /wb/environment): what the device reads and does now.

It answers from the archive, never by asking the device: the newest sample gives the current
readings and channel levels, and recent samples, across stages and outside them, give the trends.
A running stage adds what its run sheet expects each channel to be at now, so a channel that is
not where the sheet wants it shows at a glance (a treatment that was never applied, a device that
ignored a write). A stage in any other state expects nothing: the run sheet is not in force.
"""

import json
import threading
from collections.abc import Collection
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from growbridge.archive.clock import Clock
from growbridge.archive.models import Channel, Ownership
from growbridge.archive.readings import (
    MIN_POINTS,
    STOP_CHECK_STEPS,
    bucketed_samples_in_thread,
)
from growbridge.archive.snapshot import in_thread
from growbridge.archive.store import Archive
from growbridge.config import Settings
from growbridge.observer.alerts import AlertBook
from growbridge.outlets import with_powered_light
from growbridge.ports import Actor, Capabilities, ControlPort, Denied
from growbridge.workbench.planned import planned_series
from growbridge.workflow import denials, device_test_denials, hand_denials
from growbridge.workflow.access import Access
from growbridge.workflow.naming import STAGE_NAME_KEYS, stage_names
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

DEFAULT_WINDOW = 6 * 3600
MIN_WINDOW, MAX_WINDOW = 300, 7 * 86400
DEFAULT_POINTS, MAX_POINTS = 360, 1000  # MAX_POINTS within archive/readings.MAX_POINTS
# the reading block of each level channel in a device sample (as control/device.MODULES)
MODULES = {Channel.LIGHT: "light", Channel.EXHAUST: "blower", Channel.FAN: "fan"}

_NEWEST = "SELECT at, body FROM samples ORDER BY at DESC, rowid DESC LIMIT 1"
_NEWEST_BY_DEVICE = (
    "SELECT at, body FROM samples WHERE json_extract(body, '$.device_id') = ?"
    " ORDER BY at DESC, rowid DESC LIMIT 1"
)
_BUCKETS_BY_DEVICE = """
SELECT s.at AS at, s.body AS body, b.n AS n, b.flagged AS flagged
FROM samples s JOIN (
    SELECT MAX(rowid) AS pick, COUNT(*) AS n,
           SUM(json_extract(body, '$.quality') != 'ok'
               OR json_extract(body, '$.clock_synced') = 0) AS flagged
    FROM samples WHERE json_extract(body, '$.device_id') = ? AND at BETWEEN ? AND ?
    GROUP BY CAST((at - ?) / ? AS INTEGER)
) b ON s.rowid = b.pick
ORDER BY s.at
"""


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def _channels(
    data: dict, outlets: dict[Channel, int], light_outlet: int | None = None
) -> dict[str, dict]:
    """Each channel's recorded level and on/off state; None where the sample does not say. A
    light whose switched outlet ``light_outlet`` is off reads off."""
    shown = with_powered_light(data, light_outlet)
    found = {}
    for channel in Channel:
        if channel in MODULES:
            block = shown.get(MODULES[channel])
            block = block if isinstance(block, dict) else {}
            level, on = _number(block.get("level")), _number(block.get("on"))
        else:  # the pump is an outlet: only on or off
            outlet = (shown.get("outlet") or {}).get(f"O{outlets.get(channel)}")
            on = _number(outlet.get("on")) if isinstance(outlet, dict) else None
            level = on
        found[channel.value] = {"level": level, "on": None if on is None else bool(on)}
    return found


def powered_readings(readings: dict, light_outlet: int | None) -> dict:
    """Bucketed readings for the level charts, each sample's light as it was given (off while
    its switched outlet is off); unchanged when the light's outlet is not switched."""
    if light_outlet is None:
        return readings
    samples = [
        {**sample, "data": with_powered_light(sample["data"], light_outlet)}
        for sample in readings["samples"]
    ]
    return {**readings, "samples": samples}


def latest_reading(
    archive: Archive,
    outlets: dict[Channel, int],
    now: float,
    light_outlet: int | None = None,
    *,
    device_id: str | None = None,
) -> dict | None:
    if device_id is None:
        row = archive.db.one(_NEWEST)
    else:
        row = archive.db.one(_NEWEST_BY_DEVICE, (device_id,))
    if row is None:
        return None
    body = json.loads(row["body"])
    data = body.get("data") or {}
    sensors = data.get("sensor") if isinstance(data.get("sensor"), dict) else {}
    return {
        "timestamp": row["at"],
        "age_seconds": max(0.0, now - row["at"]),
        "quality": body.get("quality", "ok"),
        "clock_synced": bool(body.get("clock_synced", True)),
        "experiment_id": body.get("experiment_id"),
        "sensors": {k: v for k, v in sensors.items() if _number(v) is not None},
        "channels": _channels(data, outlets, light_outlet),
    }


async def bucketed_device_samples_in_thread(
    archive: Archive, device_id: str, start: float, end: float, points: int
) -> dict:
    """Time-bucketed samples for one ``device_id`` in a worker thread."""
    clamped = max(MIN_POINTS, min(int(points), MAX_POINTS))
    bucket = max(1.0, (end - start) / clamped)
    window = {"start": start, "end": end, "bucket_seconds": bucket}
    if end < start:
        return {
            "samples": [],
            "window": window,
            "total_samples": 0,
            "flagged_total": 0,
            "downsampled": False,
        }

    def read(stop: threading.Event) -> dict:
        with archive.at_one_time() as view:
            view.db.connection.set_progress_handler(stop.is_set, STOP_CHECK_STEPS)
            rows = view.db.query(_BUCKETS_BY_DEVICE, (device_id, start, end, start, bucket))
            samples = []
            total = 0
            flagged_total = 0
            for row in rows:
                body = json.loads(row["body"])
                flagged = int(row["flagged"] or 0)
                total += int(row["n"])
                flagged_total += flagged
                samples.append(
                    {
                        "timestamp": row["at"],
                        "data": body.get("data", {}),
                        "quality": body.get("quality", "ok"),
                        "clock_synced": bool(body.get("clock_synced", True)),
                        "flagged": flagged,
                    }
                )
            return {
                "samples": samples,
                "window": window,
                "total_samples": total,
                "flagged_total": flagged_total,
                "downsampled": total > len(samples),
            }

    return await in_thread(read)


def resolve_device_target(
    actor: Actor,
    access: Access | None,
    primary_device: str,
    local_devices: Collection[str],
    *,
    greenhouse_id: str | None = None,
    device_id: str | None = None,
    settings: Settings | None = None,
    require_lock: bool = True,
) -> tuple[str, bool]:
    """Resolve ``(device_id, filter_by_device)`` for a chamber-scoped workbench read or write.

    Enforces local ``DeviceCell`` presence and multi-user lock/ownership visibility. When neither
    ``greenhouse_id`` nor ``device_id`` is given, defaults to the primary device (or the caller's
    first locally held greenhouse when the caller holds another chamber in a multi-device setup).
    """
    local_set = frozenset(local_devices) if local_devices else frozenset((primary_device,))
    is_multi = len(local_set) > 1

    def _is_local(dev: str) -> bool:
        return access.is_local(dev) if access is not None else dev in local_set

    if greenhouse_id is not None:
        if access is not None:
            house = access.locks.greenhouse(greenhouse_id)
            if require_lock and not access.sees_device(actor, house.device_id):
                raise device_test_denials.not_held(greenhouse_id)
            if not access.is_local(house.device_id):
                raise hand_denials.not_local(greenhouse_id)
            return house.device_id, True
        if settings is not None:
            for house in settings.greenhouse_registry():
                if house.id == greenhouse_id:
                    if not _is_local(house.device_id):
                        raise hand_denials.not_local(greenhouse_id)
                    return house.device_id, True
        raise denials.unknown("greenhouse", greenhouse_id)

    if device_id is not None:
        if not _is_local(device_id):
            raise denials.unknown("device", device_id)
        if require_lock and access is not None and not access.sees_device(actor, device_id):
            raise Denied(
                "not_lock_holder",
                "lock this greenhouse to see its environment",
                reason="local_greenhouse_not_held",
            )
        return device_id, True

    if access is None or not require_lock or access.is_admin(actor):
        return primary_device, is_multi
    if access.sees_device(actor, primary_device):
        return primary_device, is_multi
    for row in access.locks.overview():
        if row["holder"] == actor.id and access.is_local(row["device_id"]):
            return row["device_id"], True
    raise Denied(
        "not_lock_holder",
        "lock this greenhouse to see its environment",
        reason="local_greenhouse_not_held",
    )


def active_stage(
    workflow: WorkflowService, now: float, window: float, *, device_id: str | None = None
) -> dict | None:
    """The active stage, and what its run sheet expects of each channel now. Only a running stage
    follows the run sheet; paused, under takeover, in recovery check or ended, it expects
    nothing, so the page shows no difference from the run sheet. ``planned`` is the plan over the
    window, from the stage start. The stage is named as the stage read names it (project name,
    round number, stage index, phase)."""
    stage = workflow.active_stage(device_id) if device_id is not None else workflow.active_stage()
    if stage is None:
        return None
    sheet = stage.run_sheet
    running = stage.state is StageState.RUNNING
    expected = sheet.expected_levels(now) if running else {}
    planned: dict[str, list[tuple[float, int]]] = {}
    if running and stage.started_at is not None:
        planned = planned_series(sheet, max(now - window, stage.started_at), now)
    row = workflow.store.find_stage(stage.stage_id)
    return {
        "stage_id": stage.stage_id,
        "state": stage.state.value,
        "experiment_id": stage.experiment_id,
        "project_id": stage.project_id,
        **(stage_names(workflow.store, row) if row else dict.fromkeys(STAGE_NAME_KEYS)),
        "started_at": stage.started_at,
        "ends_at": None if stage.started_at is None else stage.started_at + sheet.duration_seconds,
        "sampling_seconds": sheet.sampling.interval_seconds,
        "timezone": sheet.timezone,
        "planned": planned,
        "channels": {
            plan.channel.value: {
                "ownership": plan.ownership.value,
                "expected": expected.get(plan.channel)
                if plan.ownership is Ownership.HOST
                else None,
            }
            for plan in sheet.channels
        },
    }


class EnvironmentView:
    """What one caller sees of a greenhouse (multi-user): its lock holder sees what happened
    since they locked it, and of stages, experiments and alerts only those they may see."""

    def __init__(
        self,
        access: Access | None,
        actor: Actor,
        workflow: WorkflowService,
        device_id: str | None = None,
    ):
        self.access, self.actor, self.workflow = access, actor, workflow
        self.device_id = device_id or ("" if access is None else access.local_device)
        self.full = access is None or access.is_admin(actor)
        if not self.full and not access.sees_device(actor, self.device_id):
            raise Denied(
                "not_lock_holder",
                "lock this greenhouse to see its environment",
                reason="local_greenhouse_not_held",
            )

    def since(self, start: float) -> float:
        if self.full:
            return start
        locked_at = self.access.locks.locked_at(self.device_id)
        return start if locked_at is None else max(start, locked_at)

    def reading(self, latest: dict | None, since: float) -> dict | None:
        if latest is None or self.full:
            return latest
        if latest["timestamp"] < since:
            return None  # from before the caller held the greenhouse
        experiment = latest.get("experiment_id")
        if experiment is not None and not self._sees_experiment(experiment):
            latest = {**latest, "experiment_id": None}
        return latest

    def _sees_experiment(self, experiment_id: str) -> bool:
        projects = self.workflow.store.projects_of_experiment(experiment_id)
        return any(self.access.sees_project(self.actor, p) for p in projects)

    def stage(self, stage: dict | None) -> dict | None:
        if stage is None or self.full:
            return stage
        return stage if self.access.sees_stage(self.actor, stage["stage_id"]) else None

    def sees_alert(self, alert, *, scoped_device: str | None = None) -> bool:
        if not (self.full or self.access.sees_alert(self.actor, alert)):
            return False
        if scoped_device is not None and alert.scope is not None:
            kind, ident = alert.scope
            if kind == "device":
                return ident == scoped_device
            if kind == "stage":
                row = self.workflow.store.find_stage(ident)
                return row is not None and row.device_id == scoped_device
        return True


def _minimums(caps: Capabilities) -> dict[str, int]:
    """The controller's minimum running level per channel (design 2026-12-07-exhaust-minimum)."""
    return {channel.value: level for channel, level in caps.min_running_levels.items()}


def add_environment_routes(
    router: APIRouter,
    operator,
    workflow: WorkflowService,
    archive: Archive,
    control: ControlPort,
    clock: Clock,
    alerts: AlertBook | None = None,
    access: Access | None = None,
    *,
    max_pump_seconds: float,
    device_id: str = "",
    local_devices: Collection[str] | None = None,
    settings: Settings | None = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    devices_known = tuple(local_devices) if local_devices is not None else (device_id,)

    def _pump_limit(target_device: str) -> float:
        if settings is not None and target_device in settings.device_ids:
            return settings.device_settings(target_device).max_pump_seconds
        return max_pump_seconds

    @router.get("/capabilities")
    async def capabilities(
        actor: Operator,
        greenhouse_id: str | None = None,
        target_device_id: Annotated[str | None, Query(alias="device_id")] = None,
    ):
        target, _ = resolve_device_target(
            actor,
            access,
            device_id,
            devices_known,
            greenhouse_id=greenhouse_id,
            device_id=target_device_id,
            settings=settings,
            require_lock=False,
        )
        caps = workflow.control_for(target).capabilities()
        return {
            "level_ranges": {c.value: list(r) for c, r in caps.level_ranges.items()},
            "min_running_levels": _minimums(caps),
            "sensors": caps.sensors,
            "max_pump_seconds": _pump_limit(target),
        }

    @router.get("/environment")
    async def environment(
        actor: Operator,
        window: Annotated[int, Query(ge=MIN_WINDOW, le=MAX_WINDOW)] = DEFAULT_WINDOW,
        points: Annotated[int, Query(ge=2, le=MAX_POINTS)] = DEFAULT_POINTS,
        greenhouse_id: str | None = None,
        target_device_id: Annotated[str | None, Query(alias="device_id")] = None,
    ):
        now = clock.now()
        target, filter_by_device = resolve_device_target(
            actor,
            access,
            device_id,
            devices_known,
            greenhouse_id=greenhouse_id,
            device_id=target_device_id,
            settings=settings,
            require_lock=True,
        )
        view = EnvironmentView(access, actor, workflow, device_id=target)
        dev_control = workflow.control_for(target)
        caps = dev_control.capabilities()
        open_alerts = () if alerts is None else alerts.open()
        scoped_dev = target if filter_by_device else None
        severities: dict[str, int] = {}
        for alert in (a for a in open_alerts if view.sees_alert(a, scoped_device=scoped_dev)):
            severities[alert.severity] = severities.get(alert.severity, 0) + 1
        since = view.since(now - window)
        # all but the trends is read before the thread starts, so the answer is as at ``now``
        answer = {
            "now": now,
            "device_id": target,
            "clock_synced": clock.synced,
            "latest": view.reading(
                latest_reading(
                    archive,
                    caps.outlets,
                    now,
                    caps.light_power_outlet,
                    device_id=scoped_dev,
                ),
                since,
            ),
            "stage": view.stage(active_stage(workflow, now, window, device_id=scoped_dev)),
            "sensors": caps.sensors,
            "level_ranges": {c.value: list(r) for c, r in caps.level_ranges.items()},
            "min_running_levels": _minimums(caps),
            "alerts": severities,
        }
        if filter_by_device:
            found = await bucketed_device_samples_in_thread(archive, target, since, now, points)
        else:
            found = await bucketed_samples_in_thread(archive, None, since, now, points)
        # refuses a caller who lost the greenhouse while the thread read
        EnvironmentView(access, actor, workflow, device_id=target)
        return {**answer, "readings": powered_readings(found, caps.light_power_outlet)}
