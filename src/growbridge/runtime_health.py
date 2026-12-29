"""What the run health watches and the per-device ``DeviceCell`` container.

Moved out of ``runtime.py``, which stays within 800 lines. In single-device (N=1) mode the
runtime uses one ``DeviceCell`` backed by ``data_dir/control.sqlite3`` and
``data_dir/growbridge.sqlite3`` (preserving legacy paths). In multi-device mode each device gets
its own ``DeviceCell`` under ``data_dir/devices/<device_id>/`` with independent bridge, control
service, ledger, executor, observer, idle care, auto steps, and health probes.
"""

import asyncio
import inspect
import logging
import os
import secrets
import tempfile
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from growbridge.archive.clock import Clock, SystemClock
from growbridge.archive.db import Database
from growbridge.archive.models import Channel, RuleAction, SamplingPlan
from growbridge.archive.source import LegacySampleSource
from growbridge.archive.store import Archive
from growbridge.config import Settings
from growbridge.control.ledger import Ledger
from growbridge.control.service import ControlService
from growbridge.executor.engine import ExecutorEngine
from growbridge.observer.alerts import AlertBook, Scope
from growbridge.observer.health import RunHealth, RunHealthCheck
from growbridge.observer.outbox import Outbox
from growbridge.observer.service import Observer, build_observer
from growbridge.ports import Actor, Denied
from growbridge.runtime_auto import SHUTDOWN_HOOK_SECONDS, auto_step_cell, stop_auto
from growbridge.runtime_backup import Backups
from growbridge.runtime_ingest import SampleIngest
from growbridge.runtime_locks import LockedAlerts, LockedLedger, waits_for_ledger
from growbridge.runtime_mirror import ActionCopies
from growbridge.runtime_refusals import check_on_start, execute_step
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import TIMEZONE, make_protocol, make_safety, treated_run_sheet
from growbridge.transport import make_transport
from growbridge.workflow.idle import IdleCare
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.settle_rights import SettleRights
from growbridge.workflow.states import StageState

log = logging.getLogger(__name__)
Step = Callable[[], Awaitable[Any] | Any]
HOST_ID_FILE = "host_id"
SIM_STAGE = "stage-sim"
SIM_STAGE_SECONDS = 600
SIM_STEP_SECONDS = 60.0
SIM_MAX_BEATS = 40


def private_dir(path: Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def load_host_id(data_dir: Path) -> str:
    """The write-host id of this machine: read from ``data_dir/host_id`` or created (mode 0600)."""
    path = private_dir(data_dir) / HOST_ID_FILE
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        existing = path.read_text().strip()
        if not existing:
            raise ValueError(f"{path} is empty") from None
        return existing
    host_id = secrets.token_hex(16)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(host_id + "\n")
    return host_id


def register_write_host(
    settings: Settings, clock: Clock | None = None, device_id: str | None = None
) -> str:
    """Claim the device(s) for this machine without starting a runtime (no BLE, no services)."""
    clock = clock or SystemClock()
    host_id = load_host_id(settings.data_dir)
    targets = (device_id,) if device_id is not None else settings.device_ids
    for target in targets:
        cell_dir = private_dir(settings.device_data_dir(target))
        db = Database(cell_dir / "control.sqlite3")
        try:
            if not Ledger(db).register_host(str(target), host_id, clock.now()):
                raise Denied(
                    "host_unregistered",
                    "another host is registered for this device",
                    reason="other_host_registered",
                    params={"device_id": str(target)},
                )
        finally:
            db.close()
    return host_id


class _GuardedBridge(Bridge):
    """The BLE connection opens only on the registered write host, whoever asks to start it."""

    def __init__(self, settings, transport_factory, clock):
        super().__init__(settings, transport_factory, clock)
        self.may_open: Callable[[], bool] = lambda: False

    async def start(self):
        if self.task is not None and not self.task.done():
            return  # already running (the HTTP lifespan starts it again)
        if not self.may_open():
            log.warning("not the registered write host: the BLE connection stays closed")
            return
        await super().start()


# Run-health limits: age in seconds of the thing each probe watches.
HEALTH_LIMITS = {
    "growbridge_response": 60.0,
    "executor_evaluation": 30.0,
    "archive_write": 600.0,
    "control_write": 60.0,
    "alert_write": 600.0,
    "oldest_undelivered_alert": 900.0,
}

CELL_HEALTH_LIMITS = {
    "growbridge_response": HEALTH_LIMITS["growbridge_response"],
    "executor_evaluation": HEALTH_LIMITS["executor_evaluation"],
    "control_write": HEALTH_LIMITS["control_write"],
}

SHARED_HEALTH_LIMITS = {
    "archive_write": HEALTH_LIMITS["archive_write"],
    "alert_write": HEALTH_LIMITS["alert_write"],
    "oldest_undelivered_alert": HEALTH_LIMITS["oldest_undelivered_alert"],
}


@dataclass
class DeviceCell:
    """One device/chamber's isolated runtime unit inside a single-process multi-device runtime."""

    device_id: str
    settings: Settings
    bridge: Bridge
    control_db: Database
    control: ControlService
    idle_care: IdleCare
    executor: ExecutorEngine
    observer: Observer
    source: LegacySampleSource
    ingest: SampleIngest
    locked_ledger: LockedLedger
    settle_rights: SettleRights
    action_copies: ActionCopies
    health: RunHealthCheck
    driver: Any = None
    auto_resume: Any = None
    edge_pump_offs: Any = None
    auto_irrigation: Any = None
    failing: set[str] = field(default_factory=set)
    last_health: RunHealth | None = None


def _cell_probes(
    clock: Clock,
    bridge: Bridge,
    executor: ExecutorEngine,
    locked_ledger: LockedLedger,
) -> dict[str, Callable[[], float | None]]:
    def response() -> float | None:
        seen = bridge.received_monotonic
        return clock.monotonic() - seen if seen else None

    def evaluation() -> float | None:
        beat = executor.heartbeat()
        return None if beat is None else clock.monotonic() - beat

    def capture() -> float | None:
        received = bridge.received_at
        return clock.now() - received if received else None

    return {
        "growbridge_response": response,
        "executor_evaluation": evaluation,
        "capture": capture,
        "control_write": lambda: locked_ledger.age(clock.monotonic()),
    }


def _shared_probes(
    clock: Clock,
    archive: Archive,
    outbox: Outbox,
    backups: Backups,
    channels: Collection[str],
    locked_alerts: LockedAlerts,
) -> dict[str, Callable[[], float | None]]:
    def archived() -> float | None:
        written = archive.last_write_at()
        return None if written is None else clock.now() - written

    def undelivered() -> float | None:
        # a notification left on a channel that has no sender cannot be delivered by anything
        oldest = outbox.oldest_undelivered(channels)
        return 0.0 if oldest is None else clock.now() - oldest

    return {
        "archive_write": archived,
        "alert_write": locked_alerts.age,
        "oldest_undelivered_alert": undelivered,
        "offsite_backup": backups.age,
    }


def _probes(
    clock: Clock,
    bridge: Bridge,
    executor: ExecutorEngine,
    archive: Archive,
    outbox: Outbox,
    backups: Backups,
    channels: Collection[str],
    locked_alerts: LockedAlerts,
    locked_ledger: LockedLedger,
) -> dict[str, Callable[[], float | None]]:
    return {
        **_cell_probes(clock, bridge, executor, locked_ledger),
        **_shared_probes(clock, archive, outbox, backups, channels, locked_alerts),
    }


def build_device_cell(
    *,
    device_id: str,
    root_settings: Settings,
    cell_settings: Settings,
    bridge_cls: type[Bridge],
    transport_factory: Callable[[Settings], Any],
    db_factory: Callable[[Path], Database],
    clock: Clock,
    host_id: str,
    archive: Archive,
    reserve_bytes: int,
    flow: WorkflowService,
    storage_allows: Callable[[str], bool],
    book: AlertBook,
    outbox: Outbox,
    notify: Collection[str],
    driver: Any = None,
    primary: bool = False,
) -> DeviceCell:
    """Build one isolated ``DeviceCell`` and register it with the shared ``WorkflowService``."""
    cell_dir = Path(cell_settings.data_dir)
    cell_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    control_db = db_factory(cell_dir / "control.sqlite3")
    bridge = bridge_cls(cell_settings, transport_factory, clock)
    control = ControlService(bridge, control_db, clock, host_id, archive, reserve_bytes)
    bridge.may_open = control.host_registered
    bridge.stage_now = lambda dev=device_id: flow.store.receiving_stage(dev) or (None, None)
    idle_care = IdleCare(flow.store, control, device_id, root_settings.idle_for(device_id))
    flow.register_device(device_id, control, idle_care, default=primary)
    if primary:
        flow.idle_care = idle_care
    executor = ExecutorEngine(
        control, flow, clock, storage_allows, idle=idle_care.runtime, device_id=device_id
    )
    observer = build_observer(
        flow, control, archive, book, outbox, clock, notify, device_id=device_id
    )
    source = LegacySampleSource(bridge.store, clock)
    locked_ledger = LockedLedger()
    limits = {**CELL_HEALTH_LIMITS, "capture": cell_settings.stale_seconds}
    health = RunHealthCheck(_cell_probes(clock, bridge, executor, locked_ledger), limits, clock)
    return DeviceCell(
        device_id=device_id,
        settings=cell_settings,
        bridge=bridge,
        control_db=control_db,
        control=control,
        idle_care=idle_care,
        executor=executor,
        observer=observer,
        source=source,
        ingest=SampleIngest(),
        locked_ledger=locked_ledger,
        settle_rights=SettleRights(),
        action_copies=ActionCopies(),
        health=health,
        driver=driver,
    )


def cell_transport_factory(
    kind: str, transport_factory: Callable[[Settings], Any]
) -> Callable[[Settings], Any]:
    """Use ``SimulatedTransport`` by default for configured simulated chambers."""
    if kind == "simulated" and transport_factory is make_transport:
        return lambda _settings: SimulatedTransport()
    return transport_factory


def build_all_cells(
    *,
    settings: Settings,
    bridge_cls: type[Bridge],
    transport_factory: Callable[[Settings], Any],
    db_factory: Callable[[Path], Database],
    clock: Clock,
    host_id: str,
    archive: Archive,
    reserve_bytes: int,
    workflow_db: Database,
    validate: Callable[[Any], Any],
    on_intervention: Callable[[dict], None],
    storage_allows: Callable[[str], bool],
    book: AlertBook,
    outbox: Outbox,
    notify: Collection[str],
    drivers: Mapping[str, Any] | None = None,
) -> tuple[WorkflowService, dict[str, DeviceCell], DeviceCell]:
    """Build the shared ``WorkflowService`` and every ``DeviceCell`` in configuration order."""
    multi = settings.is_multi_device
    primary_spec = settings.device_config(settings.device)
    primary_settings = settings.device_settings(primary_spec.id) if multi else settings
    primary_dir = Path(primary_settings.data_dir)
    primary_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    primary_control_db = db_factory(primary_dir / "control.sqlite3")
    primary_bridge = bridge_cls(
        primary_settings, cell_transport_factory(primary_spec.kind, transport_factory), clock
    )
    primary_control = ControlService(
        primary_bridge, primary_control_db, clock, host_id, archive, reserve_bytes
    )
    primary_bridge.may_open = primary_control.host_registered
    flow = WorkflowService(
        workflow_db, clock, primary_control, validate=validate, on_intervention=on_intervention
    )
    primary_bridge.stage_now = lambda dev=primary_spec.id: (
        flow.store.receiving_stage(dev) or (None, None)
    )
    primary_idle = IdleCare(
        flow.store, primary_control, primary_spec.id, settings.idle_for(primary_spec.id)
    )
    flow.idle_care = primary_idle
    flow.register_device(primary_spec.id, primary_control, primary_idle, default=True)
    primary_executor = ExecutorEngine(
        primary_control,
        flow,
        clock,
        storage_allows,
        idle=flow.idle_runtime if not multi else primary_idle.runtime,
        device_id=primary_spec.id if multi else None,
    )
    primary_observer = build_observer(
        flow,
        primary_control,
        archive,
        book,
        outbox,
        clock,
        notify,
        device_id=primary_spec.id if multi else None,
    )
    primary_source = LegacySampleSource(primary_bridge.store, clock)
    primary_locked_ledger = LockedLedger()
    primary_cell = DeviceCell(
        device_id=primary_spec.id,
        settings=primary_settings,
        bridge=primary_bridge,
        control_db=primary_control_db,
        control=primary_control,
        idle_care=primary_idle,
        executor=primary_executor,
        observer=primary_observer,
        source=primary_source,
        ingest=SampleIngest(),
        locked_ledger=primary_locked_ledger,
        settle_rights=SettleRights(),
        action_copies=ActionCopies(),
        health=RunHealthCheck({}, {}, clock),
        driver=None if drivers is None else drivers.get(primary_spec.id),
    )
    cells: dict[str, DeviceCell] = {}
    opened_dbs: list[Database] = [primary_control_db]
    opened_stores: list[Any] = [primary_bridge.store]
    try:
        for spec in settings.configured_devices():
            if spec.id == primary_cell.device_id:
                cells[spec.id] = primary_cell
            else:
                cell = build_device_cell(
                    device_id=spec.id,
                    root_settings=settings,
                    cell_settings=settings.device_settings(spec.id),
                    bridge_cls=bridge_cls,
                    transport_factory=cell_transport_factory(spec.kind, transport_factory),
                    db_factory=db_factory,
                    clock=clock,
                    host_id=host_id,
                    archive=archive,
                    reserve_bytes=reserve_bytes,
                    flow=flow,
                    storage_allows=storage_allows,
                    book=book,
                    outbox=outbox,
                    notify=notify,
                    driver=None if drivers is None else drivers.get(spec.id),
                )
                opened_dbs.append(cell.control_db)
                opened_stores.append(cell.bridge.store)
                cells[spec.id] = cell
    except BaseException:
        for store in opened_stores:
            try:
                store.close()
            except Exception:
                log.exception("failed closing sample store during rollback")
        for db in opened_dbs:
            try:
                db.close()
            except Exception:
                log.exception("failed closing control database during rollback")
        raise
    if multi:
        try:
            archive.claim_unowned_frozen(primary_spec.id)
        except Exception:
            log.warning("could not claim unowned legacy frozen marks for %s", primary_spec.id)
        primary_cell.health = RunHealthCheck(
            _cell_probes(
                clock, primary_cell.bridge, primary_cell.executor, primary_cell.locked_ledger
            ),
            {**CELL_HEALTH_LIMITS, "capture": primary_cell.settings.stale_seconds},
            clock,
        )
    return flow, cells, primary_cell


def build_run_health(
    *,
    settings: Settings,
    primary_cell: DeviceCell,
    clock: Clock,
    archive: Archive,
    outbox: Outbox,
    backups: Backups,
    notify: Collection[str],
    locked_alerts: LockedAlerts,
) -> RunHealthCheck:
    """Build the runtime-level ``RunHealthCheck`` (shared probes in multi-device, all in N=1)."""
    if settings.is_multi_device:
        limits = dict(SHARED_HEALTH_LIMITS)
        if settings.backup_dir is not None:
            limits["offsite_backup"] = backups.limit_seconds
        return RunHealthCheck(
            _shared_probes(clock, archive, outbox, backups, notify, locked_alerts), limits, clock
        )
    limits = {**HEALTH_LIMITS, "capture": settings.stale_seconds}
    if settings.backup_dir is not None:
        limits["offsite_backup"] = backups.limit_seconds
    health = RunHealthCheck(
        _probes(
            clock,
            primary_cell.bridge,
            primary_cell.executor,
            archive,
            outbox,
            backups,
            notify,
            locked_alerts,
            primary_cell.locked_ledger,
        ),
        limits,
        clock,
    )
    primary_cell.health = health
    return health


async def start_cell(runtime: Any, cell: DeviceCell) -> None:
    """Start one device cell independently; failures raise device-scoped alerts."""
    scope: Scope = ("device", cell.device_id)
    if not cell.control.host_registered():
        message = f"This host is not the registered write host for {cell.device_id}"
        runtime._alert("runtime", "write_host", message, scope=scope, code="not_write_host")
        return
    runtime._safely(lambda: runtime.book.resolve("runtime", "write_host", scope))
    try:
        await cell.bridge.start()
        await runtime._await_link(cell.bridge)
        await cell.control.startup()
        await runtime.workflow.on_restart(device_id=cell.device_id)
        check_on_start(runtime, cell)
    except Exception as error:
        log.exception("startup failed for device %s", cell.device_id)
        message = f"startup ({cell.device_id}): {type(error).__name__}: {error}"
        runtime._alert(
            "tick_step",
            "startup",
            message,
            scope=scope,
            code="tick_step",
            params={"step": "startup"},
        )
        return
    runtime._safely(lambda: runtime.book.resolve("tick_step", "startup", scope))


def close_for_stop_all(runtime: Any) -> None:
    """End in-flight pump runs and refuse new ones across every device cell."""
    cells = getattr(runtime, "cells", None) or {}
    if cells:
        controls = [cell.control for cell in cells.values()]
    elif (control := getattr(runtime, "control", None)) is not None:
        controls = [control]
    else:
        return
    for control in controls:
        close = getattr(control, "close_for_stop", None)
        if callable(close):
            try:
                close()
            except Exception:
                log.exception("close_for_stop failed for %s", getattr(control, "device_id", None))


async def _stop_pumps_before_bridges(runtime: Any) -> None:
    """Bounded pump-off safety net if ``Runtime.stop()`` is called directly with a pump active."""
    close_for_stop_all(runtime)
    cells = getattr(runtime, "cells", None) or {}
    if cells:
        controls = [cell.control for cell in cells.values()]
    elif (control := getattr(runtime, "control", None)) is not None:
        controls = [control]
    else:
        controls = []
    if not controls:
        return
    try:
        async with asyncio.timeout(SHUTDOWN_HOOK_SECONDS):
            try:
                await stop_auto(runtime)
            except Exception:
                log.exception("stop_auto failed during runtime stop")
            waiter_controls = [
                ctrl for ctrl in controls if callable(getattr(ctrl, "irrigation_ended", None))
            ]
            if waiter_controls:
                results = await asyncio.gather(
                    *(ctrl.irrigation_ended() for ctrl in waiter_controls),
                    return_exceptions=True,
                )
                for ctrl, result in zip(waiter_controls, results, strict=True):
                    if isinstance(result, Exception):
                        log.error(
                            "irrigation_ended failed for %s during stop: %s: %s",
                            getattr(ctrl, "device_id", None),
                            type(result).__name__,
                            result,
                        )
    except TimeoutError:
        log.error(
            "pump shutdown safety net timed out after %s s; closing bridges",
            SHUTDOWN_HOOK_SECONDS,
        )


async def stop_runtime_cells(runtime: Any) -> None:
    """Stop jobs, backups, pumps, bridges, ledgers, and databases with fault isolation."""
    cells = getattr(runtime, "cells", None)
    try:
        await runtime.background.close()  # a queued notification stays queued for the next start
    except Exception:
        log.exception("background close failed during runtime stop")
    try:
        await runtime.backups.close()
    except Exception:
        log.exception("backups close failed during runtime stop")
    await _stop_pumps_before_bridges(runtime)
    try:
        if cells and len(cells) > 1:
            cell_list = list(cells.values())
            results = await asyncio.gather(
                *(cell.bridge.stop() for cell in cell_list), return_exceptions=True
            )
            for cell, result in zip(cell_list, results, strict=True):
                if isinstance(result, Exception):
                    log.error(
                        "bridge stop failed for %s: %s: %s",
                        cell.device_id,
                        type(result).__name__,
                        result,
                    )
        else:
            try:
                await runtime.bridge.stop()
            except Exception:
                log.exception("bridge stop failed during runtime stop")
    finally:
        databases = getattr(runtime, "databases", ())
        if databases:
            ledgers = (
                {cell.control.db: cell.control.ledger for cell in cells.values()}
                if cells
                else {runtime.control.db: runtime.control.ledger}
            )
            for db in databases:
                try:
                    if db is runtime.book.db:
                        runtime.locked_alerts.close()
                    elif db in ledgers:
                        ledgers[db].close()  # nothing is sent any more
                    elif db is runtime.workflow.db:
                        runtime.workflow.close_late()  # before archive closes: it gets the copies
                except Exception:
                    log.exception("pre-close cleanup failed for database")
                try:
                    db.close()
                except Exception:
                    log.exception("database close failed during runtime stop")


async def _guarded_cell(runtime: Any, cell: DeviceCell, name: str, step: Step) -> None:
    scope: Scope = ("device", cell.device_id)
    try:
        outcome = step()
        if inspect.isawaitable(outcome):
            await outcome
    except Exception as error:
        log.exception("tick step %s failed for device %s", name, cell.device_id)
        cell.failing.add(name)
        message = f"{name} ({cell.device_id}): {type(error).__name__}: {error}"
        runtime._alert(
            "tick_step",
            name,
            message,
            scope=scope,
            code="tick_step",
            params={"step": name},
        )
        return
    if name in cell.failing:
        cell.failing.discard(name)
        runtime._safely(lambda: runtime.book.resolve("tick_step", name, scope))


async def _follow_up_cell(runtime: Any, cell: DeviceCell) -> None:
    failures: list[Exception] = []
    for stage_id in runtime.workflow.recovering_stages(device_id=cell.device_id):
        try:
            await runtime.workflow.try_exit_recovery(stage_id)
        except Exception as error:
            if waits_for_ledger(error):
                continue
            log.exception("stage %s could not be checked for leaving recovery", stage_id)
            failures.append(error)
    try:
        await runtime.workflow.restore_care(device_id=cell.device_id)
    except Denied as error:
        if not waits_for_ledger(error):
            raise
    if failures:
        raise failures[0]


def check_cell_health(runtime: Any, cell: DeviceCell) -> None:
    """Evaluate one device cell's probes and raise/resolve its device-scoped run_health alert."""
    cell.last_health = None
    cell.health.limits["capture"] = runtime._capture_limit(cell.device_id)
    health = cell.last_health = cell.health.check()
    scope: Scope = ("device", cell.device_id)
    if health.ok:
        runtime.book.resolve("run_health", "run", scope)
    else:
        message = f"Run health failing ({cell.device_id}): " + ", ".join(health.failures)
        params = {"failures": list(health.failures)}
        runtime._alert("run_health", "run", message, scope=scope, code="run_health", params=params)


async def tick_cell(runtime: Any, cell: DeviceCell) -> None:
    """Execute one device cell's full per-device tick pipeline in isolation."""
    steps: tuple[tuple[str, Step], ...] = (
        ("archive", lambda c=cell: c.ingest.step(runtime, c)),
        ("ledger", lambda c=cell: c.locked_ledger.step(runtime, c)),
        ("executor", lambda c=cell: execute_step(runtime, c)),
        ("rights", lambda c=cell: c.settle_rights.step(runtime.workflow, device_id=c.device_id)),
        ("recovery", lambda c=cell: _follow_up_cell(runtime, c)),
        ("auto", lambda c=cell: auto_step_cell(runtime, c)),
        ("observer", cell.observer.tick),
        ("actions", lambda c=cell: c.action_copies.step(runtime, c)),
        ("health", lambda c=cell: check_cell_health(runtime, c)),
    )
    for name, step in steps:
        await _guarded_cell(runtime, cell, name, step)


async def tick_multi_cells(runtime: Any) -> None:
    """Run workflow catch-up, then all device cells concurrently without cross-cell failure."""
    await runtime._guarded("workflow_recovery", runtime._catch_up_workflow)
    await asyncio.gather(*(tick_cell(runtime, cell) for cell in runtime.cells.values()))


def aggregate_multi_health(runtime: Any, shared: RunHealth) -> RunHealth:
    """Combine shared run-health probes with every cell's latest health snapshot."""
    failures = list(shared.failures)
    values = dict(shared.values)
    for dev_id, cell in runtime.cells.items():
        if cell.last_health is None:
            failures.append(f"{dev_id}:unhealthy")
        else:
            failures.extend(f"{dev_id}:{f}" for f in cell.last_health.failures)
            for key, value in cell.last_health.values.items():
                values[f"{dev_id}:{key}"] = value
    return RunHealth(
        ok=not failures,
        failures=tuple(failures),
        values=values,
        checked_at=shared.checked_at,
    )


async def _design_and_start_sim(runtime: Any, clock: FakeClock) -> str:
    flow = runtime.workflow
    operator = Actor(kind="operator", id="simulator", reauth_at=clock.now())
    runtime.control.approve_safety(make_safety(), operator.id)
    project = flow.create_project("simulated light stage", operator)
    protocol = make_protocol(project_id=project)
    flow.save_protocol(protocol, operator)
    round_id = flow.create_round(project, protocol.id, operator)
    sheet = treated_run_sheet(
        id="sheet-sim",
        project_id=project,
        experiment_id="experiment-sim",
        stage_id=SIM_STAGE,
        protocol_id=protocol.id,
        protocol_version=protocol.version,
        duration_seconds=SIM_STAGE_SECONDS,
        sampling=SamplingPlan(interval_seconds=60, max_gap_seconds=120),
        end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
    )
    findings = flow.submit_run_sheet(round_id, sheet, Actor(kind="model", id="planner"))
    blocking = [item.message for item in findings if item.blocking]
    if blocking:
        raise RuntimeError("the simulated run sheet was refused: " + "; ".join(blocking))
    flow.approve(SIM_STAGE, operator)
    await flow.start_stage(SIM_STAGE, operator)
    return round_id


async def run_simulated_stage(build_runtime: Callable[..., Any]) -> dict[str, Any]:
    """Approve, run and end one short stage on the simulated device; returns a summary."""
    start = datetime(2027, 1, 15, 10, 0, tzinfo=ZoneInfo(TIMEZONE)).timestamp()
    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(
            device="SIMULATED",
            token=secrets.token_urlsafe(32),
            data_dir=Path(directory) / "data",
            controls_enabled=True,
            pump_cooldown_seconds=0,
            auto_research=True,
        )
        clock, device = FakeClock(now=start), SimulatedTransport()
        runtime = build_runtime(settings, lambda _: device, clock, channels={})
        runtime.bridge.request_timeout = 0.2
        runtime.bridge.readback_interval = 0.01
        try:
            runtime.control.register_host()
            await runtime.start()
            round_id = await _design_and_start_sim(runtime, clock)
            beats = 0
            while beats < SIM_MAX_BEATS:
                beats += 1
                clock.advance(SIM_STEP_SECONDS)
                await runtime.bridge.request("getDevSta")
                await runtime.tick()
                if runtime.workflow.stage(SIM_STAGE).state is StageState.ENDED:
                    break
            writes = [c for c in device.commands if c["method"] == "setConfigField"]
            return {
                "stage": runtime.workflow.stage(SIM_STAGE).state.value,
                "round": runtime.workflow.round_state(round_id).value,
                "beats": beats,
                "samples": len(runtime.archive.samples("experiment-sim")),
                "writes": len(writes),
            }
        finally:
            await runtime.stop()
