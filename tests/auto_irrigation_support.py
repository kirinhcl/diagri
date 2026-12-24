"""The automatic irrigation over the real control service on the simulated AC5, a real
WorkflowService, Archive and AlertBook, and a FakeClock: the runtime calls ``step`` every tick, so
the tests do too. A "restart" is a new control service, workflow and AutoIrrigation over the same
databases and device: whatever the old process held in memory is gone.

``Rig.restart()`` stands for a proper stop: the old process closed its control ledger, as
``Runtime.stop`` does. ``Rig.restart(crash=True)`` stands for a crash or a power cut: it never did,
so the new one starts with the pump-off interlock set. No executor runs here, so a test that wants
the interlock cleared sends the pump-off itself (``rig.control.pump_off()``).
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from growbridge.archive.db import Database
from growbridge.archive.models import ManualTask, TaskRecord
from growbridge.archive.store import Archive
from growbridge.auto_irrigation import MISSED, AutoIrrigation
from growbridge.config import Settings
from growbridge.control.service import ControlService
from growbridge.observer.alerts import AlertBook
from growbridge.ports import Actor
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import TIMEZONE, make_protocol, make_run_sheet
from growbridge.workflow.service import WorkflowService

STAGE = "stage-1"
EXPERIMENT = f"experiment-{STAGE}"
HOST = "host-a"
ZONE = ZoneInfo(TIMEZONE)
STARTED = datetime(2027, 1, 15, 7, 0, tzinfo=ZONE).timestamp()
DUE = datetime(2027, 1, 15, 8, 0, tzinfo=ZONE).timestamp()
PUMP_SECONDS = 0.05  # the pump is held on the event loop's own clock: keep the tests short
STEP_LIMIT = 2.0  # a step returns well within this (real seconds), whatever the pump does


def automatic(task_id="water", at="08:00", seconds=PUMP_SECONDS, **fields) -> ManualTask:
    return ManualTask(
        id=task_id, kind="irrigation", at=at, seconds=seconds, automatic=True, **fields
    )


async def until(condition, limit: float = 3.0) -> None:
    for _ in range(round(limit / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


class Rig:
    """A stage running on the simulated device, with its workflow, archive and auto irrigation."""

    def __init__(self, tmp_path: Path, settings: Settings):
        self.settings = settings
        self.clock = FakeClock(now=STARTED)
        self.sim = SimulatedTransport()
        self.bridge = Bridge(settings, lambda _: self.sim, clock=self.clock)
        self.bridge.request_timeout = 0.2
        self.bridge.readback_interval = 0.01
        names = ("control", "workflow", "archive", "alerts")
        self.dbs = {name: Database(tmp_path / f"{name}.sqlite3") for name in names}
        self.archive = Archive(self.dbs["archive"], tmp_path / "archive", self.clock)
        self.book = AlertBook(self.dbs["alerts"], self.clock, "SIMULATED")
        self.raised: list[tuple[str, str, str, str | None, dict]] = []
        self.control: ControlService
        self.workflow: WorkflowService
        self.auto: AutoIrrigation

    async def open(self) -> None:
        await self.bridge.start()
        for _ in range(100):
            if self.bridge.identity:
                break
            await asyncio.sleep(0.01)
        await self.restart(register=True)

    async def restart(self, register: bool = False, crash: bool = False) -> None:
        """A new process after a proper stop, or after a ``crash``. ``register``: the first one."""
        if not register and not crash:
            self.control.ledger.close()
        self.control = ControlService(self.bridge, self.dbs["control"], self.clock, HOST)
        if register:
            self.control.register_host()
        await self.control.startup()
        self.workflow = WorkflowService(
            self.dbs["workflow"], self.clock, self.control, check_treatments=False
        )
        self.use_settings()

    def use_settings(self, **fields) -> None:
        """A new AutoIrrigation (nothing remembered) whose local switches are ``fields``."""
        settings = self.settings.model_copy(update=fields)
        self.auto = AutoIrrigation(
            self.workflow,
            self.control,
            self.archive,
            self.clock,
            self.alert,
            settings,
            self.book.resolve,
        )

    def alert(self, kind, key, message, severity="critical", scope=None, *, code=None, params=None):
        self.raised.append((kind, key, severity, code, dict(params or {})))
        self.book.raise_alert(kind, key, severity, message, scope, code=code, params=params)
        return True

    @property
    def op(self) -> Actor:
        return Actor(kind="operator", id="op-1", reauth_at=self.clock.now())

    async def running(self, *tasks: ManualTask) -> None:
        flow = self.workflow
        project = flow.create_project("lettuce light series", self.op)
        protocol = make_protocol(project_id=project)
        flow.save_protocol(protocol, self.op)
        round_id = flow.create_round(project, protocol.id, self.op)
        sheet = make_run_sheet(
            id=f"sheet-{STAGE}",
            project_id=project,
            experiment_id=EXPERIMENT,
            stage_id=STAGE,
            duration_seconds=2 * 86400,
            manual_tasks=tasks,
        )
        findings = flow.submit_run_sheet(round_id, sheet, self.op)
        assert not [finding for finding in findings if finding.blocking], findings
        flow.approve(STAGE, self.op)
        await flow.start_stage(STAGE, self.op)

    async def refresh(self) -> None:
        await self.bridge.request("getDevSta")

    async def at(self, moment: float) -> None:
        """Time jumps to ``moment``, a status arrives, the auto irrigation steps once and the
        run it started (if any) ends."""
        self.clock.advance(moment - self.clock.now())
        await self.refresh()
        await self.auto.step()
        await self.idle()

    async def at_step(self, moment: float) -> None:
        """As ``at``, without waiting for the run it started."""
        self.clock.advance(moment - self.clock.now())
        await self.refresh()
        await self.step_once()

    async def tick(self, seconds: float = 1.0, step: float = 1.0) -> None:
        """``seconds`` of runtime ticks: time passes, a status arrives, the step runs, and the
        run it started (if any) ends before the next tick."""
        for _ in range(max(1, round(seconds / step))):
            self.clock.advance(step)
            await self.refresh()
            await self.auto.step()
            await self.idle()

    async def step_once(self) -> None:
        """One step, which must return while a run it started still holds the pump."""
        await asyncio.wait_for(self.auto.step(), STEP_LIMIT)

    async def idle(self) -> None:
        """Wait (real time) until no automatic run is in flight."""
        await until(lambda: not self.auto.running())

    def hold_pump(self) -> asyncio.Event:
        """The pump stays on until the returned event is set or the run is ended (a stopping
        runtime ends it through the control service); the service's own hold follows."""
        release = asyncio.Event()
        hold = self.control._hold

        async def held(cycle, seconds):
            waits = [asyncio.ensure_future(release.wait()), asyncio.ensure_future(cycle.wait())]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
            return await hold(cycle, seconds)

        self.control._hold = held
        return release

    def pump_writes(self) -> list[int]:
        writes = [c for c in self.sim.commands if c["method"] == "setConfigField"]
        return [c["params"]["O4"]["mOnOff"] for c in writes if "O4" in c["params"]]

    def records(self) -> list[TaskRecord]:
        return list(self.archive.task_records(EXPERIMENT))

    def missed(self) -> list[tuple]:
        return [row for row in self.raised if row[0] == MISSED]

    def open_missed(self) -> list:
        return [alert for alert in self.book.open() if alert.kind == MISSED]

    async def close(self) -> None:
        await self.bridge.stop()
        for db in self.dbs.values():
            db.close()


@contextlib.asynccontextmanager
async def rig_factory(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[Rig]]]:
    """Builds rigs with both switches on, or with the settings given; closes them at the end."""
    made: list[Rig] = []

    async def factory(**fields) -> Rig:
        defaults = {
            "device": "SIMULATED",
            "token": "x" * 32,
            "data_dir": tmp_path,
            "controls_enabled": True,
            "auto_irrigation": True,
            "pump_cooldown_seconds": 0,
        }
        folder = tmp_path / f"rig-{len(made)}"
        folder.mkdir()
        rig = Rig(folder, Settings(**{**defaults, **fields}))
        made.append(rig)
        await rig.open()
        return rig

    try:
        yield factory
    finally:
        for rig in made:
            await rig.close()
