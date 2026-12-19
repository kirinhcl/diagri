"""A pause a pump-off-unconfirmed recovery left on the read-back alone raises no ``stage_waiting``
alert at once: the edge's report of the run, taken after the recovery check in the same tick,
may still let it resume by itself. It waits one automatic check before it alerts; every other
pause alerts as before.

``stage_alerts`` over a real WorkflowService, the in-memory FakeControl and FakeClock.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import SamplingPlan
from growbridge.executor.freshness import AUTO_CHECK_SECONDS
from growbridge.observer.alerts import AlertBook
from growbridge.ports import Actor, PumpOffClearance, StageEvent, StageEventKind
from growbridge.runtime_alerts import STAGE_ALERT, stage_alerts
from growbridge.sim.clock import FakeClock
from growbridge.sim.control import FakeControl
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.workflow.service import WorkflowService

STAGE = "stage-1"


class Rig:
    def __init__(self, tmp_path: Path):
        self.clock = FakeClock()
        self.control = FakeControl(self.clock)
        self.dbs = (Database(tmp_path / "workflow.db"), Database(tmp_path / "alerts.db"))
        self.workflow = WorkflowService(
            self.dbs[0], self.clock, self.control, check_treatments=False
        )
        self.book = AlertBook(self.dbs[1], self.clock, "dev")
        self.events = 0
        self.runtime = SimpleNamespace(
            workflow=self.workflow, book=self.book, clock=self.clock, alert=self.alert
        )

    def alert(self, kind, key, message, severity="critical", scope=None, *, code=None, params=None):
        self.book.raise_alert(kind, key, severity, message, scope, code=code, params=params)
        return True

    @property
    def op(self) -> Actor:
        return Actor(kind="operator", id="op-1", reauth_at=self.clock.now())

    async def running(self) -> None:
        project = self.workflow.create_project("lettuce light series", self.op)
        protocol = make_protocol(project_id=project)
        self.workflow.save_protocol(protocol, self.op)
        round_id = self.workflow.create_round(project, protocol.id, self.op)
        sheet = make_run_sheet(
            id=f"sheet-{STAGE}",
            project_id=project,
            experiment_id=f"experiment-{STAGE}",
            stage_id=STAGE,
            sampling=SamplingPlan(interval_seconds=300.0, max_gap_seconds=900.0),
            max_wait_seconds=3600.0,
        )
        findings = self.workflow.submit_run_sheet(round_id, sheet, self.op)
        assert not [finding for finding in findings if finding.blocking], findings
        self.workflow.approve(STAGE, self.op)
        await self.workflow.start_stage(STAGE, self.op)

    async def report(self, kind: StageEventKind) -> None:
        self.events += 1
        event = StageEvent(
            kind=kind, stage_id=STAGE, event_id=f"ev-{self.events}", at=self.clock.now()
        )
        await self.workflow.report(event)

    def tick(self, seconds: float = 0.0) -> list[str]:
        """Time passes, then the runtime's alert step: the open ``stage_waiting`` severities."""
        self.clock.advance(seconds)
        stage_alerts(self.runtime)
        return [alert.severity for alert in self.book.open() if alert.kind == STAGE_ALERT]

    def state(self) -> str:
        return self.workflow.stage(STAGE).state.value


@pytest.fixture
def rig(tmp_path):
    made = Rig(tmp_path)
    yield made
    for db in made.dbs:
        db.close()


async def readback_only_pause(rig: Rig) -> None:
    """Recovery left on the interlock path's read-back alone: the edge's report is not in."""
    await rig.running()
    await rig.report(StageEventKind.PUMP_OFF_UNCONFIRMED)
    assert rig.tick() == ["critical"]  # in recovery_check: a person is told at once
    rig.clock.advance(60)
    rig.control.clearance = PumpOffClearance("pumpoff_1", rig.clock.now(), "run-1")
    await rig.workflow.try_exit_recovery(STAGE)
    assert rig.state() == "paused"
    assert rig.workflow.history(STAGE)[-1]["detail"]["clearance"] == "readback_only"
    assert rig.workflow.awaits_pump_off_evidence(STAGE)


async def test_no_waiting_alert_on_the_tick_that_leaves_a_readback_only_recovery(rig):
    await readback_only_pause(rig)

    assert rig.tick() == []  # the recovery_check alert closed and no new one opened
    assert rig.tick(AUTO_CHECK_SECONDS - 1) == []


async def test_a_readback_only_pause_alerts_once_one_automatic_check_has_passed(rig):
    await readback_only_pause(rig)
    assert rig.tick() == []

    assert rig.tick(AUTO_CHECK_SECONDS) == ["warning"]  # it still waits: a person is told
    assert rig.workflow.awaits_pump_off_evidence(STAGE)  # though the evidence may still come


async def test_the_pause_keeps_one_alert_after_the_hold(rig):
    await readback_only_pause(rig)
    rig.tick()
    rig.tick(AUTO_CHECK_SECONDS)

    assert rig.tick(600) == ["warning"]


async def test_another_pause_alerts_on_its_first_tick(rig):
    await rig.running()
    await rig.report(StageEventKind.EXTERNAL_CHANGE)
    assert rig.state() == "paused"
    assert not rig.workflow.awaits_pump_off_evidence(STAGE)

    assert rig.tick() == ["warning"]
