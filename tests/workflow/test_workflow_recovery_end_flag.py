"""A met end condition and the recovery check: kept while the same run goes on, dropped when a new
recovery number sends the stage back to review, because the next start is a new run.

The real workflow, control and executor services over the simulated AC5.
"""

import asyncio

import pytest
import pytest_asyncio

from growbridge.archive.db import Database
from growbridge.archive.models import Channel, RuleAction
from growbridge.control.service import ControlService
from growbridge.executor.engine import ExecutorEngine
from growbridge.ports import Actor
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, make_run_sheet, make_safety
from growbridge.workflow.service import WorkflowService

STAGE = "stage-1"
STAGE_SECONDS = 600
STEP_SECONDS = 60


class NoSink:
    def append_action(self, record):
        pass

    def append_sample(self, record):
        pass


class Rig:
    """One stage with an all-day light, so the time of day never matters."""

    def __init__(self, settings, tmp_path):
        self.clock = FakeClock()
        self.sim = SimulatedTransport()
        self.bridge = Bridge(settings, lambda _: self.sim, clock=self.clock)
        self.bridge.request_timeout = 0.2
        self.bridge.readback_interval = 0.01
        self.dbs = (Database(tmp_path / "control.db"), Database(tmp_path / "workflow.db"))
        self.control = ControlService(self.bridge, self.dbs[0], self.clock, "host-a", NoSink())
        self.svc = WorkflowService(self.dbs[1], self.clock, self.control, check_treatments=False)
        self.engine = ExecutorEngine(self.control, self.svc, self.clock)

    @property
    def op(self) -> Actor:
        return Actor(kind="operator", id="op-1", reauth_at=self.clock.now())

    @property
    def stage(self):
        return self.svc.stage(STAGE)

    async def boot(self) -> None:
        await self.bridge.start()
        for _ in range(100):
            if self.bridge.identity:
                break
            await asyncio.sleep(0.01)
        self.control.register_host()
        await self.control.startup()

    async def close(self) -> None:
        await self.bridge.stop()
        for db in self.dbs:
            db.close()

    async def start(self) -> None:
        self.control.approve_safety(make_safety(), "op-1")
        project = self.svc.create_project("lettuce light series", self.op)
        protocol = make_protocol(project_id=project)
        self.svc.save_protocol(protocol, self.op)
        round_id = self.svc.create_round(project, protocol.id, self.op)
        light_on = make_run_sheet().timed_actions[0].model_copy(update={"at": "00:00"})
        sheet = make_run_sheet(
            project_id=project,
            stage_id=STAGE,
            duration_seconds=STAGE_SECONDS,
            timed_actions=(light_on,),
            end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
        )
        self.svc.submit_run_sheet(round_id, sheet, self.op)
        await self.approve_and_start()

    async def approve_and_start(self) -> None:
        self.svc.approve(STAGE, self.op)
        await self.svc.start_stage(STAGE, self.op)

    async def tick(self, seconds: float = STEP_SECONDS) -> None:
        self.clock.advance(seconds)
        await self.bridge.request("getDevSta")
        await self.engine.tick()

    async def run_for(self, seconds: float) -> None:
        for _ in range(int(seconds // STEP_SECONDS)):
            await self.tick()

    async def end_unconfirmed(self) -> None:
        """The stage reaches its end, but the light does not take the end action."""
        await self.start()
        await self.tick()
        assert self.light() == 60
        self.sim.ignore_keys = {"light"}
        await self.run_for(STAGE_SECONDS)
        self.sim.ignore_keys = set()
        assert self.stage.state.value == "recovery_check" and self.stage.end_pending

    async def restart(self) -> None:
        await self.control.startup()
        await self.svc.on_restart()

    async def bump(self) -> None:
        """As ``Runtime.bump_recovery``, then the safety configuration is approved again."""
        self.control.bump_recovery("restore")
        await self.svc.on_recovery_bump()
        await self.control.confirm_transport_stopped()
        version = self.control.highest_safety_version() + 1
        self.control.approve_safety(make_safety(version=version), "op-1")

    async def leave_recovery(self) -> str:
        await self.bridge.request("getDevSta")
        return (await self.svc.try_exit_recovery(STAGE)).state.value

    def light(self) -> int:
        block = self.sim.config["device"]["light"]
        return block["mLevel"] if block["mOnOff"] else 0


@pytest_asyncio.fixture
async def rig(settings, tmp_path):
    made = Rig(settings, tmp_path)
    await made.boot()
    yield made
    await made.close()


async def test_a_stage_started_again_after_a_recovery_number_change_runs_its_full_duration(rig):
    await rig.end_unconfirmed()
    first_start = rig.stage.started_at
    await rig.bump()
    assert await rig.leave_recovery() == "pending_review"

    await rig.approve_and_start()
    second_start = rig.stage.started_at
    assert second_start == rig.clock.now() > first_start
    await rig.tick()

    assert rig.stage.state.value == "running"
    assert rig.light() == 60
    await rig.run_for(STAGE_SECONDS - 2 * STEP_SECONDS)
    assert rig.stage.state.value == "running" and not rig.stage.end_pending
    await rig.tick()  # the full duration, counted from the second start
    assert rig.stage.state.value == "ended"
    assert rig.stage.started_at == second_start
    assert rig.light() == 0


async def test_a_paused_stage_with_its_end_pending_finishes_its_end_actions_once_resumed(rig):
    await rig.end_unconfirmed()
    started_at = rig.stage.started_at
    assert await rig.leave_recovery() == "paused"
    assert rig.stage.end_pending

    await rig.svc.resume_stage(STAGE, rig.op)
    await rig.tick()

    assert rig.stage.state.value == "ended"
    assert rig.stage.started_at == started_at
    assert rig.light() == 0


async def test_a_manual_stage_with_its_end_pending_finishes_its_end_actions_once_handed_back(rig):
    await rig.end_unconfirmed()
    assert await rig.leave_recovery() == "paused"
    await rig.svc.takeover(STAGE, rig.op)
    await rig.restart()
    assert await rig.leave_recovery() == "manual"
    assert rig.stage.end_pending

    await rig.svc.handback(STAGE, rig.op, accept_as_intervention=True)
    await rig.tick()

    assert rig.stage.state.value == "ended"
    assert rig.light() == 0


@pytest.mark.parametrize("prior", ["paused", "manual"])
async def test_the_end_flag_is_dropped_whatever_state_the_stage_had_before(rig, prior):
    await rig.end_unconfirmed()
    assert await rig.leave_recovery() == "paused"
    if prior == "manual":
        await rig.svc.takeover(STAGE, rig.op)
    await rig.bump()
    assert rig.stage.prior_state.value == prior and rig.stage.end_pending

    assert await rig.leave_recovery() == "pending_review"
    assert not rig.stage.end_pending


async def test_a_stale_flag_stored_in_review_is_dropped_after_a_restart_before_reapproval(rig):
    """A stage an earlier version sent back to review with the flag still set: until it is
    approved again it carries the old recovery number, so the next restart's check clears it."""
    await rig.end_unconfirmed()
    await rig.bump()
    assert await rig.leave_recovery() == "pending_review"
    rig.svc.store.update_stage(rig.svc.store.stage(STAGE), end_pending=True)

    await rig.restart()
    assert rig.stage.prior_state.value == "pending_review"
    assert await rig.leave_recovery() == "pending_review"
    assert not rig.stage.end_pending

    await rig.approve_and_start()
    await rig.tick()
    assert rig.stage.state.value == "running"
