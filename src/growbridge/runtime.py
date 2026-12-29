"""Assembly of the Auto Research services into one process (architecture doc §12).

``build_runtime`` creates one SQLite file per owner under ``settings.data_dir`` and wires the
services together through their public surfaces. ``Runtime.tick`` is the once-a-second loop:
archive ingestion, what a locked control ledger left waiting, executor, recovery follow-ups,
observer, task deadlines, backups and the run-health check, in order. Notification delivery,
compute recovery and the external heartbeat wait on services outside this host and the daily report
on a long read, so the tick only starts them as background jobs (``runtime_background``). Every
step runs on its own: a failing step raises an alert and the later steps still run. ``tick`` never
calls a model.
"""

import asyncio
import inspect
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from growbridge.agents.budget import CallBudget
from growbridge.agents.conversation import ConversationLog
from growbridge.agents.dispatch import Dispatcher, make_claims_table
from growbridge.agents.llm import ModelClient
from growbridge.agents.tools import Tool
from growbridge.archive.clock import Clock, SystemClock
from growbridge.archive.db import Database, cannot_write, is_free
from growbridge.archive.source import LegacySampleSource, protect_history
from growbridge.archive.storage import StorageGuard
from growbridge.archive.store import Archive
from growbridge.compute.service import ComputeService
from growbridge.config import Settings, device_dir_name
from growbridge.control.late_space import RESERVED_BYTES, SIMULATED_BYTES
from growbridge.control.service import ControlService
from growbridge.executor.engine import ExecutorEngine
from growbridge.guide.services import guide_services
from growbridge.guide.store import GuideStore
from growbridge.observer.alerts import Alert, AlertBook, Scope
from growbridge.observer.channels import EmailChannel, NotifyChannel, TelegramChannel
from growbridge.observer.device_notes import DeviceNotes
from growbridge.observer.health import ExternalMonitor, Heartbeat, RunHealth, RunHealthCheck
from growbridge.observer.late_alerts import REST_SECONDS, WriteGate
from growbridge.observer.outbox import Outbox
from growbridge.observer.report import ReportStore
from growbridge.observer.service import Observer
from growbridge.planning.evidence_validity import evidence_gate
from growbridge.planning.validate import validate_run_sheet
from growbridge.ports import Denied
from growbridge.research.analysis import ConfirmatoryRunner
from growbridge.research.holdout import HoldoutRegistry, project_outcomes
from growbridge.research.sandbox import Sandbox, make_sandbox
from growbridge.runtime_access import (
    AccessParts,
    build_access,
    device_test_step,
    wire_device_tests,
    workbench_access,
)
from growbridge.runtime_agents import make_dispatcher, role_tools, run_agents
from growbridge.runtime_alerts import expire_tasks, stage_alerts
from growbridge.runtime_auto import auto_step
from growbridge.runtime_background import JOB_LIMITS, Background, within
from growbridge.runtime_backup import Backups
from growbridge.runtime_compute import build_compute
from growbridge.runtime_health import (
    HEALTH_LIMITS,  # noqa: F401
    HOST_ID_FILE,  # noqa: F401
    SIM_MAX_BEATS,  # noqa: F401
    SIM_STAGE,  # noqa: F401
    SIM_STAGE_SECONDS,  # noqa: F401
    SIM_STEP_SECONDS,  # noqa: F401
    DeviceCell,
    _GuardedBridge,
    _probes,  # noqa: F401
    aggregate_multi_health,
    build_all_cells,
    build_run_health,
    close_for_stop_all,
    load_host_id,
    private_dir,
    register_write_host,  # noqa: F401
    run_simulated_stage,
    start_cell,
    stop_runtime_cells,
    tick_cell,
    tick_multi_cells,
)
from growbridge.runtime_heartbeat import UNCONFIGURED_MESSAGE, send_beat
from growbridge.runtime_ingest import SampleIngest
from growbridge.runtime_locks import (
    AGENTS,
    COMPUTE,
    WORKFLOW,
    LockedAlerts,
    LockedLedger,
    LockedRecords,
    waits_for_ledger,
)
from growbridge.runtime_mirror import ActionCopies, InterventionMirror
from growbridge.runtime_refusals import check_on_start, execute_step
from growbridge.runtime_report import daily_report
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.transport import make_transport
from growbridge.workbench.api import create_workbench
from growbridge.workbench.auth import Operators
from growbridge.workbench.events import WorkbenchEventStore
from growbridge.workflow.autonomy import build_autonomy
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.settle_rights import SettleRights
from growbridge.workflow.tasks import TaskBoard

log = logging.getLogger(__name__)

SHARED_DATABASES = ("workflow", "archive", "observer", "compute", "agents")
DATABASES = ("control", *SHARED_DATABASES)
LINK_WAIT_SECONDS = 20.0  # real seconds start() waits for the device to identify itself
LINK_POLL_SECONDS = 0.05
OUTBOX_BASE_SECONDS = 30.0
OUTBOX_CAP_SECONDS = 1800.0
GIB = 1024**3
STORAGE_LOW_BYTES = 2 * GIB
STORAGE_CRITICAL_BYTES = GIB // 2
TELEGRAM_TOKEN_ENV = "GROWBRIDGE_TELEGRAM_TOKEN"
TELEGRAM_CHATS_ENV = "GROWBRIDGE_TELEGRAM_CHAT_IDS"
EMAIL_TO_ENV = "GROWBRIDGE_EMAIL_TO"
SMTP_HOST_ENV = "GROWBRIDGE_SMTP_HOST"
Step = Callable[[], Awaitable[Any] | Any]


# --- small helpers -------------------------------------------------------------------------------


def make_runtime_sandbox(deny_read: list[Path]) -> Sandbox:
    return make_sandbox(deny_read)


def _listed(name: str) -> list[str]:
    return [item.strip() for item in os.environ.get(name, "").split(",") if item.strip()]


def default_channels() -> dict[str, NotifyChannel]:
    """Channels configured through the environment; none when nothing is configured."""
    found: dict[str, NotifyChannel] = {}
    chats, mails = _listed(TELEGRAM_CHATS_ENV), _listed(EMAIL_TO_ENV)
    if chats and os.environ.get(TELEGRAM_TOKEN_ENV):
        found["telegram"] = TelegramChannel(chats)
    if mails and os.environ.get(SMTP_HOST_ENV):
        found["email"] = EmailChannel(mails)
    return found


# --- the runtime ---------------------------------------------------------------------------------


@dataclass
class Runtime:
    settings: Settings
    clock: Clock
    bridge: Bridge
    control: ControlService
    workflow: WorkflowService
    tasks: TaskBoard
    budget: CallBudget
    archive: Archive
    storage: StorageGuard
    executor: ExecutorEngine
    book: AlertBook
    outbox: Outbox
    observer: Observer
    reports: ReportStore
    runner: ConfirmatoryRunner
    holdout: HoldoutRegistry
    sandbox: Any
    operators: Operators
    compute: ComputeService | None
    channels: Mapping[str, NotifyChannel]
    health: RunHealthCheck
    monitor: ExternalMonitor | None
    source: LegacySampleSource
    agents_db: Database
    conversation: ConversationLog
    backups: Backups
    locked_alerts: LockedAlerts
    cells: dict[str, DeviceCell] = field(default_factory=dict)
    databases: tuple[Database, ...] = ()
    failing: set[str] = field(default_factory=set)
    stopped: bool = False
    last_beat: tuple[float, bool] | None = None  # (monotonic, run health) of the last signal
    last_health: RunHealth | None = None  # the latest run health check, for the heartbeat job
    background: Background = field(default_factory=Background)  # jobs that wait on remote I/O
    ingest: SampleIngest = field(default_factory=SampleIngest)
    locked_ledger: LockedLedger = field(default_factory=LockedLedger)
    locked_agents: LockedRecords = field(default_factory=lambda: LockedRecords(AGENTS))
    locked_workflow: LockedRecords = field(default_factory=lambda: LockedRecords(WORKFLOW))
    locked_compute: LockedRecords = field(default_factory=lambda: LockedRecords(COMPUTE))
    settle_rights: SettleRights = field(default_factory=SettleRights)
    action_copies: ActionCopies = field(default_factory=ActionCopies)
    access_parts: AccessParts | None = None  # multi-user locks and rules; None when off
    notes: DeviceNotes | None = None  # notes people write about the device (memory)
    guide: GuideStore | None = None  # the record of guided protocol setups
    events: WorkbenchEventStore | None = None  # migrated during assembly, before startup
    pre_run_copies: bool = False  # set only by the dev workbench: copy the data before a traced run

    # --- device cells --------------------------------------------------------------------------

    @property
    def is_multi_device(self) -> bool:
        return len(self.cells) > 1

    def device_ids(self) -> tuple[str, ...]:
        return tuple(self.cells) if self.cells else (self._device,)

    def cell(self, device_id: str | None = None) -> DeviceCell:
        target = self._device if device_id is None else device_id
        if target not in self.cells:
            raise KeyError(f"unknown device cell {target!r}")
        return self.cells[target]

    def control_for(self, device_id: str | None = None) -> ControlService:
        if self.cells:
            return self.cell(device_id).control
        return self.control

    # --- life cycle ----------------------------------------------------------------------------

    async def start(self) -> None:
        """Bring the services up. Until that is done a write may wait a few seconds for a locked
        database; afterwards the tick runs, and none waits for the alert database, the control
        ledger (its spare one never does), the workflow, the AI roles' or the compute records."""
        await self._start()
        compute = () if self.compute is None else (self.compute.db,)
        control_dbs = (
            tuple(cell.control.db for cell in self.cells.values())
            if self.cells
            else (self.control.db,)
        )
        for db in (self.book.db, *control_dbs, self.workflow.db, self.agents_db, *compute):
            db.never_wait(self.clock.monotonic)

    async def _start(self) -> None:
        if self.is_multi_device:
            for cell in self.cells.values():
                protect_history(
                    cell.bridge.store,
                    lambda src=cell.source, dev=cell.device_id: self.archive.cursor(
                        src, device_id=dev
                    ),
                    self.clock,
                )
        else:
            protect_history(self.bridge.store, lambda: self.archive.cursor(self.source), self.clock)
        self.runner.settle_interrupted()  # a run the last process left open cannot be running
        if self.backups.directory is None:
            message = "No backup_dir is configured: the databases are not being backed up"
            self._alert(
                "backup_unconfigured", "backups", message, "warning", code="backup_unconfigured"
            )
        if self.channels:
            self._safely(lambda: self.book.resolve("notify_unconfigured", "channels"))
        else:
            message = "No notification channel is configured: alerts are not sent anywhere"
            self._alert(
                "notify_unconfigured", "channels", message, "warning", code="notify_unconfigured"
            )
        if self.monitor is None:
            self._alert(
                "monitor_unconfigured",
                "heartbeats",
                UNCONFIGURED_MESSAGE,
                "warning",
                code="monitor_unconfigured",
            )
        else:
            self._safely(lambda: self.book.resolve("monitor_unconfigured", "heartbeats"))
        if self.is_multi_device:
            await asyncio.gather(*(start_cell(self, cell) for cell in self.cells.values()))
            return
        if not self.control.host_registered():
            message = "This host is not the registered write host"
            self._alert("runtime", "write_host", message, code="not_write_host")
            return
        await self.bridge.start()
        await self._await_link()
        await self.control.startup()
        await self.workflow.on_restart()
        check_on_start(self)

    def close_for_stop(self) -> None:
        """Stop in-flight pump runs and refuse new ones across every device cell."""
        close_for_stop_all(self)

    async def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        await stop_runtime_cells(self)

    def workbench(
        self, role_tokens: Mapping[str, str] | None = None, client: ModelClient | None = None
    ) -> APIRouter:
        args = (self.workflow, self.control, self.archive, self.operators, self.settings)
        more = (self.book, self.tasks, self.budget, self.runner, self.holdout, self.compute)
        extra = {"conversation": self.conversation, **workbench_access(self.access_parts)}
        extra["notes"] = self.notes
        extra["events"] = self.events
        extra["guide"] = (
            guide_services(self.guide, self.settings, self.budget, client) if self.guide else None
        )
        return create_workbench(*args, role_tokens or {}, *more, **extra)

    @property
    def _device(self) -> str:
        return str(self.settings.device)

    async def _await_link(self, bridge: Bridge | None = None) -> None:
        target = self.bridge if bridge is None else bridge
        deadline = time.monotonic() + LINK_WAIT_SECONDS
        while time.monotonic() < deadline:
            if target.identity and target.connected:
                return
            await asyncio.sleep(LINK_POLL_SECONDS)
        log.warning("the device did not identify itself within %s s", LINK_WAIT_SECONDS)

    # --- model roles (never called from tick) --------------------------------------------------

    def alert(
        self,
        kind: str,
        key: str,
        message: str,
        severity: Any = "critical",
        scope: Scope | None = None,
        *,
        code: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> None:
        """Raise an alert, critical by default (and queue its notification); never raises."""
        self._alert(kind, key, message, severity, scope, code=code, params=params)

    def role_tools(self) -> dict[str, list[Tool]]:
        return role_tools(self, private_dir(self.settings.data_dir / "agent_work"))

    def dispatcher(self, client: ModelClient) -> Dispatcher:
        return make_dispatcher(self, client, private_dir(self.settings.data_dir / "agent_work"))

    async def run_agents(self, client: ModelClient) -> int:
        """Run every open task owned by a model role once; returns how many runs finished.

        A failing task raises an alert and the others still run. ``tick`` never calls this.
        """
        return await run_agents(self, self.dispatcher(client))

    # --- recovery ------------------------------------------------------------------------------

    async def bump_recovery(self, reason: str, device_id: str | None = None) -> int:
        """After a restore or a host change: new recovery number, then every live stage into
        恢复待核对 (approvals void), with no stage write in between; then halt the old transport."""
        if device_id is not None:
            cell = self.cell(device_id)
            number = cell.control.bump_recovery(reason)
            await self.workflow.on_recovery_bump(device_id=device_id)
            await cell.control.confirm_transport_stopped()
            return number
        if self.is_multi_device:
            number = 0
            for cell in self.cells.values():
                number = cell.control.bump_recovery(reason)
                await self.workflow.on_recovery_bump(device_id=cell.device_id)
                await cell.control.confirm_transport_stopped()
            return number
        number = self.control.bump_recovery(reason)
        await self.workflow.on_recovery_bump()
        await self.control.confirm_transport_stopped()
        return number

    @property
    def backup_task(self):
        return self.backups.task

    # --- the tick ------------------------------------------------------------------------------

    async def tick(self) -> None:
        """The steps in order. A step in ``JOB_LIMITS`` waits on a service outside this host or a
        long read, so the tick starts it as a background job and goes on
        (``runtime_background``)."""
        if self.is_multi_device:
            await self._tick_multi()
            return
        steps: tuple[tuple[str, Step], ...] = (
            ("archive", lambda: self.ingest.step(self)),
            ("ledger", lambda: self.locked_ledger.step(self)),
            ("executor", lambda: execute_step(self)),
            ("rights", lambda: self.settle_rights.step(self.workflow)),
            ("recovery", self._follow_up),
            ("auto", lambda: auto_step(self)),
            ("device_tests", self._device_tests),
            ("observer", self.observer.tick),
            ("outbox", self._deliver),
            ("tasks", self._expire),
            ("compute", self._recover_compute),
            ("actions", lambda: self.action_copies.step(self)),
            ("report", lambda: daily_report(self)),
            ("backup", self.backups.step),
            ("health", self._check_health),
            ("heartbeat", self._send_beat),
        )
        for name, step in steps:
            if name in JOB_LIMITS:
                self._in_background(name, step)
            else:
                await self._guarded(name, step)

    async def tick_cell(self, device_id: str) -> None:
        """Run one device cell's isolated steps independently."""
        await tick_cell(self, self.cell(device_id))

    async def _tick_multi(self) -> None:
        await tick_multi_cells(self)
        shared: tuple[tuple[str, Step], ...] = (
            ("stage_alerts", self._stage_alerts),
            ("device_tests", self._device_tests),
            ("outbox", self._deliver),
            ("tasks", self._expire),
            ("compute", self._recover_compute),
            ("report", lambda: daily_report(self)),
            ("backup", self.backups.step),
            ("health", self._check_health),
            ("heartbeat", self._send_beat),
        )
        for name, step in shared:
            if name in JOB_LIMITS:
                self._in_background(name, step)
            else:
                await self._guarded(name, step)

    def _in_background(self, name: str, step: Step) -> None:
        """Start ``step`` as job ``name`` unless it still runs; it fails like any step does."""
        limit = JOB_LIMITS[name]
        self.background.start(name, lambda: self._guarded(name, lambda: within(limit, step())))

    async def settle(self) -> None:
        """Wait for the background jobs the tick has started (tests, diagnostics)."""
        await self.background.settle()

    async def _guarded(self, name: str, step: Step) -> None:
        try:
            outcome = step()
            if inspect.isawaitable(outcome):
                await outcome
        except Exception as error:
            log.exception("tick step %s failed", name)
            self.failing.add(name)
            message = f"{name}: {type(error).__name__}: {error}"
            self._alert("tick_step", name, message, code="tick_step", params={"step": name})
            return
        if name in self.failing:
            self.failing.discard(name)
            self._safely(lambda: self.book.resolve("tick_step", name))

    @staticmethod
    def _safely(action: Callable[[], Any]) -> bool:
        try:
            action()
        except Exception:
            log.exception("could not record a runtime alert")
            return False
        return True

    def _alert(
        self,
        kind: str,
        key: str,
        message: str,
        severity: Any = "critical",
        scope: Scope | None = None,
        *,
        code: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> bool:
        """Raise an alert and queue its notification; never raises. True when it was stored, or is
        kept in memory until the alert database can be written: no evidence that it is on disk."""
        try:
            alert = self.book.raise_alert(
                kind, key, severity, message, scope, code=code, params=params
            )
        except Exception:
            log.exception("could not record a runtime alert")
            return False
        self._safely(lambda: self._announce(alert))  # a lost notification is logged
        return True

    def resolve_alert(self, kind: str, key: str, scope=None) -> bool:
        """Close an open alert (a no-op when none is open); never raises. False when not stored."""
        return self._safely(lambda: self.book.resolve(kind, key, scope))

    def _announce(self, alert: Alert) -> None:
        """At every raise: a rise may be over before the tick; the outbox drops the repeats."""
        for channel in self.observer.notify_channels:
            self.observer.outbox.queue_alert(alert.event_id, channel, alert.severity, alert.message)

    # --- the steps -----------------------------------------------------------------------------

    async def _catch_up_workflow(self) -> None:
        try:
            await self.workflow.catch_up()
        except Exception as error:
            if not waits_for_ledger(error):
                log.exception("what waited for the workflow database could not be stored")
                raise

    async def _follow_up(self) -> None:
        # every stage in recovery check, not only the active one: a stage that was waiting for
        # review at the restart has never started, so it is never the active stage
        failures: list[Exception] = []
        try:
            try:
                await self.workflow.catch_up()  # what waited for a locked workflow database
            except Exception as error:
                if not waits_for_ledger(error):
                    log.exception("what waited for the workflow database could not be stored")
                    failures.append(error)
            for stage_id in self.workflow.recovering_stages():
                try:
                    await self.workflow.try_exit_recovery(stage_id)
                except Exception as error:  # one stage must not keep the others waiting
                    if waits_for_ledger(error):
                        continue
                    log.exception("stage %s could not be checked for leaving recovery", stage_id)
                    failures.append(error)
            try:
                await self.workflow.restore_care()
            except Denied as error:
                if not waits_for_ledger(error):
                    raise
        finally:
            self._stage_alerts()
        if failures:
            raise failures[0]  # the tick reports it as a failing step

    async def _device_tests(self) -> None:
        """Not while the workflow database is locked: each try would grant a right and could
        neither name it nor record what it wrote."""
        if self.access_parts is not None and is_free(self.workflow.db):
            await device_test_step(self.access_parts)()

    def _stage_alerts(self) -> None:
        stage_alerts(self)

    async def _deliver(self) -> None:
        """Outcomes that cannot be recorded now are kept, and count for ``alert_write``."""
        try:
            await self.outbox.deliver(self.channels)
        except sqlite3.Error as error:
            if cannot_write(error) is None:
                raise

    def _expire(self) -> None:
        try:
            expire_tasks(self)
        finally:  # neither may hold up the other
            autonomy = self.workflow.autonomy
            if autonomy is not None and is_free(self.workflow.db):
                autonomy.record_ends()

    async def _recover_compute(self) -> None:
        if self.compute is not None:  # rate-limited inside: reconciles what nobody answered
            await self.compute.tick()

    def _capture_limit(self, device_id: str | None = None) -> float:
        stage = (
            self.workflow.active_stage()
            if device_id is None
            else self.workflow.active_stage(device_id)
        )
        if stage is None:
            if device_id is not None and device_id in self.cells:
                return self.cells[device_id].settings.stale_seconds
            return self.settings.stale_seconds
        return stage.run_sheet.sampling.max_gap_seconds

    def _check_health(self) -> None:
        self.last_health = (
            None  # a check that raises leaves nothing to beat with: silence is noticed
        )
        self._safely(self.locked_alerts.step)  # first: the check asks since when alerts wait
        for records in (self.locked_agents, self.locked_workflow, self.locked_compute):
            self._safely(lambda records=records: records.step(self))
        if not self.is_multi_device:
            self.health.limits["capture"] = self._capture_limit()
        health = self.health.check()
        health_key = "shared" if self.is_multi_device else "run"
        if health.ok:
            self.book.resolve("run_health", health_key)
        else:
            message = "Run health failing: " + ", ".join(health.failures)
            params = {"failures": list(health.failures)}
            self._alert("run_health", health_key, message, code="run_health", params=params)
        self.last_health = aggregate_multi_health(self, health) if self.is_multi_device else health

    async def _send_beat(self) -> None:
        await send_beat(self)


# --- assembly ------------------------------------------------------------------------------------


def build_runtime(
    settings: Settings,
    transport_factory: Callable[[Settings], Any] = make_transport,
    clock: Clock | None = None,
    compute_backend: Any = None,
    channels: Mapping[str, NotifyChannel] | None = None,
    heartbeats: tuple[Heartbeat, Heartbeat] | None = None,
    compute_templates: Collection[Any] = (),
    compute_members: Mapping[str, str] | None = None,
    drivers: Mapping[str, Any] | None = None,
) -> Runtime:
    """``heartbeats`` is the (host, run) pair of external dead-man's-switch endpoints."""
    clock = clock or SystemClock()
    data_dir = private_dir(settings.data_dir)
    host_id = load_host_id(data_dir)
    dbs: dict[str, Database] = {}
    cells: dict[str, DeviceCell] = {}
    try:
        for name in SHARED_DATABASES:
            dbs[name] = Database(data_dir / f"{name}.sqlite3")
        make_claims_table(dbs["agents"])
        archive = Archive(dbs["archive"], data_dir / "archive", clock)
        reserve = SIMULATED_BYTES if isinstance(clock, FakeClock) else RESERVED_BYTES
        mirror = InterventionMirror(dbs["archive"], archive)
        storage = StorageGuard(
            data_dir, STORAGE_LOW_BYTES, STORAGE_CRITICAL_BYTES, shutil.disk_usage
        )
        gate = WriteGate(dbs["observer"], clock, REST_SECONDS)
        book = AlertBook(dbs["observer"], clock, settings.device, gate)
        outbox = Outbox(dbs["observer"], clock, OUTBOX_BASE_SECONDS, OUTBOX_CAP_SECONDS, gate=gate)
        selected = default_channels() if channels is None else dict(channels)
        notify = tuple(selected)
        operators = Operators(dbs["workflow"], clock)
        multi = settings.is_multi_device
        flow_ref: list[WorkflowService] = []

        def _validate(sheet: Any) -> tuple[Any, ...]:
            wf = flow_ref[0]
            ctrl = wf.control_for(sheet.device_id)
            return (
                *validate_run_sheet(sheet, ctrl.capabilities(), ctrl.safety(), wf.catalog),
                *evidence_gate(sheet, archive),
            )

        flow, cells, primary = build_all_cells(
            settings=settings,
            bridge_cls=_GuardedBridge,
            transport_factory=transport_factory,
            db_factory=Database,
            clock=clock,
            host_id=host_id,
            archive=archive,
            reserve_bytes=reserve,
            workflow_db=dbs["workflow"],
            validate=_validate,
            on_intervention=mirror,
            storage_allows=storage.allows,
            book=book,
            outbox=outbox,
            notify=notify,
            drivers=drivers,
        )
        flow_ref.append(flow)
        locked_alerts = LockedAlerts(book, outbox, clock)
        parts = build_access(settings, dbs["workflow"], clock, flow, primary.control)
        flow.autonomy = build_autonomy(settings, flow, operators.active, bool(notify))
        unreadable = [Path.home(), data_dir]
        if settings.backup_dir is not None:
            unreadable.append(settings.backup_dir)
        sandbox = make_runtime_sandbox(unreadable)
        outcomes = project_outcomes(
            archive.batch_metrics, flow.store.projects_of_experiment, lambda: flow.catalog
        )
        backup_dbs: dict[str, Database] = (
            {"control": primary.control_db, **dbs}
            if not multi
            else {
                **dbs,
                **{
                    f"devices/{device_dir_name(dev_id)}/control": c.control_db
                    for dev_id, c in cells.items()
                },
            }
        )
        backups = Backups(
            backup_dbs,
            settings.backup_dir,
            settings.backup_interval_seconds,
            clock,
            lambda *_args: None,
            book.resolve,
        )
        run_health = build_run_health(
            settings=settings,
            primary_cell=primary,
            clock=clock,
            archive=archive,
            outbox=outbox,
            backups=backups,
            notify=notify,
            locked_alerts=locked_alerts,
        )
        all_dbs = (
            (primary.control_db, *dbs.values())
            if not multi
            else (*[c.control_db for c in cells.values()], *dbs.values())
        )
        runtime = Runtime(
            settings=settings,
            clock=clock,
            bridge=primary.bridge,
            control=primary.control,
            workflow=flow,
            tasks=TaskBoard(dbs["workflow"], clock),
            budget=CallBudget(dbs["agents"], clock),
            archive=archive,
            storage=storage,
            executor=primary.executor,
            book=book,
            outbox=outbox,
            observer=primary.observer,
            reports=ReportStore(dbs["observer"]),
            notes=DeviceNotes(dbs["observer"], clock),
            guide=GuideStore(dbs["workflow"], clock),
            runner=ConfirmatoryRunner(dbs["agents"], clock, sandbox, data_dir / "analysis"),
            holdout=HoldoutRegistry(dbs["agents"], clock, outcomes, lambda: flow.catalog),
            sandbox=sandbox,
            operators=operators,
            events=WorkbenchEventStore(dbs["workflow"], clock),
            compute=build_compute(
                compute_backend,
                dbs["compute"],
                clock,
                archive.root / "snapshots",
                compute_templates,
                compute_members or {},
            ),
            channels=selected,
            health=run_health,
            monitor=None if heartbeats is None else ExternalMonitor(*heartbeats, clock),
            source=primary.source,
            agents_db=dbs["agents"],
            conversation=ConversationLog(dbs["agents"], clock),
            backups=backups,
            locked_alerts=locked_alerts,
            locked_ledger=primary.locked_ledger,
            ingest=primary.ingest,
            settle_rights=primary.settle_rights,
            action_copies=primary.action_copies,
            cells=cells,
            databases=all_dbs,
            access_parts=parts,
        )
    except BaseException:
        for cell in cells.values():
            for handle in (cell.bridge.store, cell.control_db):
                try:
                    handle.close()
                except Exception:
                    log.exception("failed closing cell handle during build rollback")
        for db in dbs.values():
            try:
                db.close()
            except Exception:
                log.exception("failed closing shared database during build rollback")
        raise
    mirror.alert = runtime._alert
    for cell in cells.values():
        cell.executor.watchdog.alert = runtime._alert
        cell.executor.watchdog.resolve = runtime.resolve_alert
    backups.alert = runtime.alert
    wire_device_tests(parts, primary.executor, runtime)
    return runtime


# --- simulated run (no radio, no network) --------------------------------------------------------


async def simulate_stage() -> dict[str, Any]:
    """Approve, run and end one short stage on the simulated device; returns a summary."""
    return await run_simulated_stage(build_runtime)
