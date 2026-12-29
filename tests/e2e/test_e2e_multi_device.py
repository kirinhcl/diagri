"""End-to-end and unit tests for the single-process multi-device runtime (Wave 3A).

Covers:
(a) 2+4 (6 simulated chambers) concurrently running independent stages for two users in one
    process with strict multi-user and per-device isolation;
(b) One chamber disconnecting or failing reads/steps while the remaining chambers keep running,
    archiving samples, and generating daily reports with ``scope=("device", device_id)``;
(c) One chamber triggering a pump interlock, human takeover, or operator pump-off without
    affecting any other chamber;
(d) Single-device N=1 path & database layout compatibility, plus per-device config validation,
    ``active_stage(device_id)`` / ``active_stages()``, ``FileProgress`` per-device cursors, and
    per-device ``Observer`` / ``FrozenWatch`` / ``StageChecks`` / ``IdleCare`` isolation.
"""

from __future__ import annotations

import asyncio
import errno
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from e2e_support import HIGH_LIGHT, ROUND_LIGHT, RecordingChannel, light_schedule, local
from pydantic import ValidationError

from growbridge import runtime_report, start_pump_off
from growbridge.archive.models import (
    Budget,
    Channel,
    ManualTask,
    RightKind,
    RuleAction,
    SamplingPlan,
)
from growbridge.config import DeviceConfig, Settings
from growbridge.observer.metrics import day_bounds
from growbridge.ports import UNKNOWN_DEVICE, Actor, PumpOffRequest, RawSample, RightScope
from growbridge.runtime import DeviceCell, Runtime, build_runtime, register_write_host
from growbridge.runtime_agents import schedule_audits
from growbridge.runtime_auto import before_bridge_closes, stop_auto
from growbridge.runtime_health import start_cell
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.sim.fixtures import make_protocol, make_run_sheet, make_safety
from growbridge.workflow.states import StageState

CHAMBERS = ("SIM-01", "SIM-02", "SIM-03", "SIM-04", "SIM-05", "SIM-06")
ALICE_CHAMBERS = ("SIM-01", "SIM-02")
BOB_CHAMBERS = ("SIM-03", "SIM-04", "SIM-05", "SIM-06")
ALICE_GHS = ("gh-01", "gh-02")
BOB_GHS = ("gh-03", "gh-04", "gh-05", "gh-06")
STAGE_SECONDS = 600


def _actor(name: str, now: float, role: str = "user") -> Actor:
    return Actor(kind="operator", id=name, reauth_at=now, role=role)


def _multi_settings(
    tmp_path: Path,
    *,
    chamber_ids: tuple[str, ...] = CHAMBERS,
    multi_user: bool = True,
    idle_by_device: dict[str, dict[Channel, int]] | None = None,
) -> Settings:
    idle_map = idle_by_device or {}
    return Settings(
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        auto_research=True,
        multi_user=multi_user,
        pump_cooldown_seconds=0,
        max_pump_seconds=30,
        chambers=[
            DeviceConfig(
                id=cid,
                name=f"Chamber {idx}",
                greenhouse_id=f"gh-{idx:02d}",
                idle=idle_map.get(cid),
            )
            for idx, cid in enumerate(chamber_ids, 1)
        ],
    )


class MultiWorld:
    """Six simulated chambers sharing one FakeClock and one Runtime process."""

    def __init__(
        self,
        tmp_path: Path,
        clock: FakeClock,
        *,
        chamber_ids: tuple[str, ...] = CHAMBERS,
        multi_user: bool = True,
        idle_by_device: dict[str, dict[Channel, int]] | None = None,
    ):
        self.clock = clock
        self.settings = _multi_settings(
            tmp_path,
            chamber_ids=chamber_ids,
            multi_user=multi_user,
            idle_by_device=idle_by_device,
        )
        self.sims: dict[str, SimulatedTransport] = {}
        for idx, cid in enumerate(chamber_ids, 1):
            sim = SimulatedTransport()
            sim.set_sensor("temp", 20.0 + idx)
            sim.set_sensor("humi", 50.0 + idx)
            sim.set_sensor("ppfd", 200.0 + 50.0 * idx)
            self.sims[cid] = sim
        self.runtimes: list[Runtime] = []

    async def boot(self, *, register: bool = True, channels: dict | None = None) -> Runtime:
        runtime = build_runtime(
            self.settings,
            lambda cfg: self.sims[cfg.device],
            self.clock,
            channels={} if channels is None else channels,
        )
        for cell in runtime.cells.values():
            cell.bridge.request_timeout = 0.2
            cell.bridge.readback_interval = 0.01
            if register:
                cell.control.register_host()
        self.runtimes.append(runtime)
        await runtime.start()
        return runtime

    async def beat(
        self,
        runtime: Runtime,
        seconds: float = 1.0,
        *,
        poll: tuple[str, ...] | None = None,
    ) -> None:
        self.clock.advance(seconds)
        targets = tuple(runtime.cells) if poll is None else poll
        for cid in targets:
            bridge = runtime.cell(cid).bridge
            if bridge.connected and bridge.identity:
                try:
                    await bridge.request("getDevSta")
                except Exception:
                    pass
        await runtime.tick()
        await runtime.settle()

    async def shutdown(self) -> None:
        for runtime in reversed(self.runtimes):
            if not runtime.stopped:
                await stop_auto(runtime)
            await runtime.stop()

    async def start_chamber_stage(
        self,
        runtime: Runtime,
        device_id: str,
        operator_name: str,
        *,
        light_level: int = ROUND_LIGHT[1],
        duration_seconds: int = STAGE_SECONDS,
        manual_tasks: tuple[ManualTask, ...] = (),
        role: str = "user",
    ) -> tuple[str, str, str]:
        """Approve safety on ``device_id``, design, approve and start an independent stage."""
        op = _actor(operator_name, self.clock.now(), role=role)
        ctrl = runtime.control_for(device_id)
        if ctrl.safety() is None:
            ctrl.approve_safety(make_safety(), op.id)
        flow = runtime.workflow
        project_id = flow.create_project(f"{operator_name}-{device_id}", op)
        protocol = make_protocol(id=f"proto-{device_id}", project_id=project_id)
        flow.save_protocol(protocol, op)
        round_id = flow.create_round(project_id, protocol.id, op)
        stage_id = f"stage-{device_id}"
        exp_id = f"exp-{device_id}"
        sheet = make_run_sheet(
            id=f"sheet-{device_id}",
            project_id=project_id,
            experiment_id=exp_id,
            stage_id=stage_id,
            device_id=device_id,
            protocol_id=protocol.id,
            protocol_version=protocol.version,
            duration_seconds=duration_seconds,
            timed_actions=light_schedule(light_level),
            sampling=SamplingPlan(interval_seconds=60, max_gap_seconds=120),
            end_actions=(RuleAction(channel=Channel.LIGHT, level=0),),
            manual_tasks=manual_tasks,
        )
        findings = flow.submit_run_sheet(round_id, sheet, Actor(kind="model", id="planner"))
        blocking = [f for f in findings if f.blocking]
        assert not blocking, f"{device_id} sheet blocked: {blocking}"
        flow.approve(stage_id, op)
        await flow.start_stage(stage_id, op)
        return project_id, exp_id, stage_id


# --- (d) Config validation & N=1 backward compatibility ------------------------------------------


def test_config_multi_device_validation_and_defaults(tmp_path):
    # N=1 default: legacy single-device layout (including BLE MAC addresses with colons)
    single = Settings(device="AC5-ONE", token="t" * 32, data_dir=tmp_path / "data")
    assert not single.is_multi_device
    assert single.device_ids == ("AC5-ONE",)
    assert single.device_data_dir("AC5-ONE") == tmp_path / "data"

    ble_single = Settings(device="AA:BB:CC:DD:EE:FF", token="t" * 32, data_dir=tmp_path / "data")
    assert ble_single.device_ids == ("AA:BB:CC:DD:EE:FF",)
    ble_multi = Settings(
        token="t" * 32,
        data_dir=tmp_path / "data",
        devices=[DeviceConfig(id="AA:BB:CC:DD:EE:01"), DeviceConfig(id="AA:BB:CC:DD:EE:02")],
    )
    assert ble_multi.device_ids == ("AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02")

    # Multi-chamber config: chambers default to kind="simulated", primary defaults to first
    multi = _multi_settings(tmp_path)
    assert multi.is_multi_device
    assert multi.device == "SIM-01"
    assert multi.device_ids == CHAMBERS
    assert all(spec.kind == "simulated" for spec in multi.configured_devices())
    assert multi.device_data_dir("SIM-03") == tmp_path / "data" / "devices" / "SIM-03"
    assert [gh.device_id for gh in multi.greenhouse_registry()] == list(CHAMBERS)

    # Duplicate ids rejected
    with pytest.raises(ValidationError, match="unique"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            chambers=[DeviceConfig(id="SIM-01"), DeviceConfig(id="SIM-01")],
        )

    # Both devices and chambers rejected
    with pytest.raises(ValidationError, match="not both"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            devices=[DeviceConfig(id="D1")],
            chambers=[DeviceConfig(id="S1")],
        )

    # Primary device not in configured list rejected
    with pytest.raises(ValidationError, match="primary device"):
        Settings(
            device="OTHER",
            token="t" * 32,
            data_dir=tmp_path / "d",
            chambers=[DeviceConfig(id="SIM-01"), DeviceConfig(id="SIM-02")],
        )

    # Per-device exhaust_min_level validated against that device's idle exhaust
    with pytest.raises(ValidationError, match="below exhaust_min_level 25"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            chambers=[
                DeviceConfig(id="SIM-01"),
                DeviceConfig(id="SIM-02", exhaust_min_level=25, idle={Channel.EXHAUST: 10}),
            ],
        )


async def test_single_device_n1_paths_and_layout_unchanged(tmp_path):
    """(d) N=1 single-device mode keeps control.sqlite3 & growbridge.sqlite3 at data_dir root."""
    clock = FakeClock(now=local("10:00"))
    data_dir = tmp_path / "data"
    settings = Settings(
        device="SIMULATED",
        token="t" * 32,
        data_dir=data_dir,
        controls_enabled=True,
        auto_research=True,
        pump_cooldown_seconds=0,
    )
    sim = SimulatedTransport()
    runtime = build_runtime(settings, lambda _: sim, clock, channels={})
    try:
        assert not runtime.is_multi_device
        assert list(runtime.cells) == ["SIMULATED"]
        cell = runtime.cell()
        assert isinstance(cell, DeviceCell)
        assert runtime.bridge is cell.bridge
        assert runtime.control is cell.control
        assert runtime.executor is cell.executor
        assert runtime.observer is cell.observer
        assert (data_dir / "control.sqlite3").exists()
        assert (data_dir / "growbridge.sqlite3").exists()
        assert not (data_dir / "devices").exists()

        runtime.control.register_host()
        await runtime.start()
        op = _actor("op-1", clock.now())
        runtime.control.approve_safety(make_safety(), op.id)
        project = runtime.workflow.create_project("single", op)
        proto = make_protocol(project_id=project)
        runtime.workflow.save_protocol(proto, op)
        rnd = runtime.workflow.create_round(project, proto.id, op)
        sheet = make_run_sheet(
            id="s1",
            project_id=project,
            experiment_id="exp-n1",
            stage_id="stage-n1",
            device_id="SIMULATED",
            protocol_id=proto.id,
            protocol_version=proto.version,
            timed_actions=HIGH_LIGHT,
            duration_seconds=600,
            sampling=SamplingPlan(interval_seconds=60, max_gap_seconds=120),
        )
        runtime.workflow.submit_run_sheet(rnd, sheet, Actor(kind="model", id="planner"))
        runtime.workflow.approve("stage-n1", op)
        await runtime.workflow.start_stage("stage-n1", op)

        # Backward-compatible active_stage() without device_id
        assert runtime.workflow.active_stage().stage_id == "stage-n1"
        assert runtime.workflow.active_stage("SIMULATED").stage_id == "stage-n1"
        assert [s.stage_id for s in runtime.workflow.active_stages()] == ["stage-n1"]

        clock.advance(60.0)
        await runtime.bridge.request("getDevSta")
        await runtime.tick()
        await runtime.settle()
        assert sim.config["device"]["light"]["mLevel"] == ROUND_LIGHT[1]
        assert len(runtime.archive.samples("exp-n1")) >= 1
    finally:
        await stop_auto(runtime)
        await runtime.stop()


# --- (a) 2+4 (6 chambers) concurrent independent stages for two users ----------------------------


async def test_six_chambers_two_plus_four_users_run_independently_in_one_process(tmp_path):
    """(a) Alice owns 2 chambers, Bob owns 4 chambers in one process; zero cross-talk."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock)
    # Pre-register all 6 devices via register_write_host helper too
    register_write_host(world.settings, clock)
    runtime = await world.boot(register=False)
    try:
        assert runtime.is_multi_device
        assert runtime.device_ids() == CHAMBERS
        # Shared DBs at root; per-device control + samples under data_dir/devices/<id>/
        data_dir = world.settings.data_dir
        assert not (data_dir / "control.sqlite3").exists()
        assert not (data_dir / "growbridge.sqlite3").exists()
        for shared in ("workflow", "archive", "observer", "compute", "agents"):
            assert (data_dir / f"{shared}.sqlite3").exists()
        for cid in CHAMBERS:
            assert (data_dir / "devices" / cid / "control.sqlite3").exists()
            assert (data_dir / "devices" / cid / "growbridge.sqlite3").exists()
            assert runtime.cell(cid).device_id == cid
        # Primary device pointers remain backward-compatible
        assert runtime.bridge is runtime.cell("SIM-01").bridge
        assert runtime.control is runtime.cell("SIM-01").control
        assert runtime.executor is runtime.cell("SIM-01").executor

        # Multi-user greenhouse allocation: Alice (2), Bob (4)
        locks = runtime.access_parts.locks
        access = runtime.access_parts.access
        locks.lock("alice", ALICE_GHS)
        locks.lock("bob", BOB_GHS)

        # Start independent stages on all 6 chambers
        stages: dict[str, tuple[str, str, str]] = {}
        for cid in ALICE_CHAMBERS:
            stages[cid] = await world.start_chamber_stage(
                runtime, cid, "alice", light_level=ROUND_LIGHT[1]
            )
        for cid in BOB_CHAMBERS:
            stages[cid] = await world.start_chamber_stage(
                runtime, cid, "bob", light_level=ROUND_LIGHT[1]
            )

        # active_stage(device_id), active_stages(), and fallback active_stage()
        active_all = runtime.workflow.active_stages()
        assert {s.stage_id for s in active_all} == {f"stage-{cid}" for cid in CHAMBERS}
        for cid in CHAMBERS:
            assert runtime.workflow.active_stage(cid).stage_id == f"stage-{cid}"
        assert runtime.workflow.active_stage().stage_id == "stage-SIM-01"

        # Multi-user access isolation: Alice cannot see Bob's chambers/stages and vice versa
        alice = _actor("alice", clock.now())
        bob = _actor("bob", clock.now())
        for cid in ALICE_CHAMBERS:
            assert access.sees_device(alice, cid) and not access.sees_device(bob, cid)
            assert access.sees_stage(alice, f"stage-{cid}")
            assert not access.sees_stage(bob, f"stage-{cid}")
        for cid in BOB_CHAMBERS:
            assert access.sees_device(bob, cid) and not access.sees_device(alice, cid)
            assert access.sees_stage(bob, f"stage-{cid}")
            assert not access.sees_stage(alice, f"stage-{cid}")

        # Run until all 6 stages finish
        for _ in range(15):
            await world.beat(runtime, 60.0)
            if all(
                runtime.workflow.stage(f"stage-{cid}").state is StageState.ENDED for cid in CHAMBERS
            ):
                break

        for idx, cid in enumerate(CHAMBERS, 1):
            _proj, exp_id, stage_id = stages[cid]
            assert runtime.workflow.stage(stage_id).state is StageState.ENDED
            # End action switched light off on every chamber
            assert world.sims[cid].config["device"]["light"]["mLevel"] == 0
            # Archived samples belong strictly to this device with its own temperature
            samples = runtime.archive.samples(exp_id)
            assert len(samples) >= 5
            assert all(s.device_id == cid for s in samples)
            assert all(s.data["sensor"]["temp"] == 20.0 + idx for s in samples)
    finally:
        await world.shutdown()


# --- (b) One chamber disconnects / faults while others run and produce daily reports -------------


async def test_faulty_chamber_does_not_block_other_chambers_or_daily_reports(tmp_path):
    """(b) Disconnecting SIM-01 and injecting a fault leaves SIM-02..SIM-06 running & reporting."""
    clock = FakeClock(now=local("10:05"))
    channel = RecordingChannel()
    world = MultiWorld(tmp_path, clock)
    runtime = await world.boot(channels={"telegram": channel})
    try:
        locks = runtime.access_parts.locks
        access = runtime.access_parts.access
        locks.lock("alice", ALICE_GHS)
        locks.lock("bob", BOB_GHS)

        started: dict[str, tuple[str, str, str]] = {}
        for cid in ALICE_CHAMBERS:
            started[cid] = await world.start_chamber_stage(
                runtime, cid, "alice", duration_seconds=2 * 86400
            )
        for cid in BOB_CHAMBERS:
            started[cid] = await world.start_chamber_stage(
                runtime, cid, "bob", duration_seconds=2 * 86400
            )

        # Initial healthy beats so every chamber establishes baseline and samples
        for _ in range(3):
            await world.beat(runtime, 60.0)
        for cid in CHAMBERS:
            assert world.sims[cid].config["device"]["light"]["mLevel"] == ROUND_LIGHT[1]

        # Break SIM-01: drop link permanently and force an exception in its observer
        world.sims["SIM-01"].drop(refuse_connect=True)
        orig_observer_tick = runtime.cell("SIM-01").observer.tick

        async def broken_observer() -> None:
            raise RuntimeError("SIM-01 sensor bus fault")

        runtime.cell("SIM-01").observer.tick = broken_observer  # type: ignore[method-assign]

        # Advance time over 200 s (> stale_seconds and max_gap_seconds) while polling SIM-02..SIM-06
        healthy = CHAMBERS[1:]
        for _ in range(4):
            await world.beat(runtime, 60.0, poll=healthy)

        # SIM-01 has device-scoped alerts; SIM-02..SIM-06 are still RUNNING with no device faults
        open_alerts = runtime.book.open()
        sim01_tick_alerts = [
            a
            for a in open_alerts
            if a.kind == "tick_step" and a.key == "observer" and a.scope == ("device", "SIM-01")
        ]
        sim01_health_alerts = [
            a for a in open_alerts if a.kind == "run_health" and a.scope == ("device", "SIM-01")
        ]
        assert sim01_tick_alerts, f"expected SIM-01 tick_step alert, got {open_alerts}"
        assert sim01_health_alerts, f"expected SIM-01 run_health alert, got {open_alerts}"

        # Bob cannot see Alice's SIM-01 device alerts; Alice can
        alice = _actor("alice", clock.now())
        bob = _actor("bob", clock.now())
        assert access.sees_alert(alice, sim01_tick_alerts[0])
        assert not access.sees_alert(bob, sim01_tick_alerts[0])

        for cid in healthy:
            assert runtime.workflow.stage(f"stage-{cid}").state is StageState.RUNNING
            assert not any(
                a.scope == ("device", cid) and a.kind in ("tick_step", "run_health")
                for a in open_alerts
            )

        # Advance into the next day past report_time (08:00 UTC) and also fail SIM-01's report
        # to verify report fault isolation across chambers
        orig_report_text = runtime_report.report_text

        async def flaky_report_text(rt, stage, day):
            if stage.run_sheet.device_id == "SIM-01":
                raise RuntimeError("corrupt telemetry for SIM-01 report")
            return await orig_report_text(rt, stage, day)

        runtime_report.report_text = flaky_report_text
        try:
            # Step across the next day boundary while keeping healthy chambers fresh
            clock.advance(86400)
            await world.beat(runtime, 60.0, poll=healthy)
        finally:
            runtime_report.report_text = orig_report_text
            runtime.cell("SIM-01").observer.tick = orig_observer_tick  # type: ignore[method-assign]

        # All 5 healthy chambers got their 2027-01-15 daily reports with device attribution
        for idx, cid in enumerate(healthy, 2):
            project_id, _exp_id, _stage_id = started[cid]
            text = runtime.reports.get(project_id, "2027-01-15")
            assert text is not None, f"missing daily report for {cid}"
            assert f"Device: {cid}" in text
            assert f"- temp: mean {20.0 + idx:.2f}" in text
            assert runtime.reports.scope_of(project_id, "2027-01-15") == ("device", cid)
    finally:
        await world.shutdown()


# --- (c) Interlock, human takeover, and operator pump-off stay isolated to one chamber -----------


async def test_interlock_takeover_and_operator_pump_off_do_not_affect_other_chambers(tmp_path):
    """(c) Fault/manual actions on SIM-01/02/03 leave SIM-04/05/06 running completely unaffected."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock)
    runtime = await world.boot()
    try:
        locks = runtime.access_parts.locks
        locks.lock("alice", ALICE_GHS)
        locks.lock("bob", BOB_GHS)

        started: dict[str, tuple[str, str, str]] = {}
        for cid in ALICE_CHAMBERS:
            started[cid] = await world.start_chamber_stage(
                runtime, cid, "alice", duration_seconds=3600
            )
        for cid in BOB_CHAMBERS:
            started[cid] = await world.start_chamber_stage(
                runtime, cid, "bob", duration_seconds=3600
            )

        await world.beat(runtime, 30.0)
        for cid in CHAMBERS:
            assert runtime.workflow.stage(f"stage-{cid}").state is StageState.RUNNING

        # 1) Pump interlock on SIM-01: unexpected pump ON + pump-off failure
        world.sims["SIM-01"].fail_off = True
        world.sims["SIM-01"].external_change("outlet", "O4", mOnOff=1)
        await world.beat(runtime, 30.0)
        assert runtime.control_for("SIM-01").interlocked()
        assert any(
            a.kind == "pump_unexpected" and a.scope == ("device", "SIM-01")
            for a in runtime.book.open()
        )
        # Other chambers are NOT interlocked
        for cid in CHAMBERS[1:]:
            assert not runtime.control_for(cid).interlocked()

        # 2) Human takeover on SIM-02 by Alice
        alice = _actor("alice", clock.now())
        await runtime.workflow.takeover("stage-SIM-02", alice)
        assert runtime.workflow.stage("stage-SIM-02").state is StageState.MANUAL
        assert runtime.workflow.stage("stage-SIM-02").manual_right is not None

        # 3) Operator pump-off on SIM-03 by Bob
        bob = _actor("bob", clock.now())
        req = PumpOffRequest(
            request_id="op-off-sim03",
            operator=bob.id,
            trigger="operator",
            stage_id="stage-SIM-03",
            experiment_id=started["SIM-03"][1],
        )
        receipt = await runtime.control_for("SIM-03").operator_pump_off(req)
        assert receipt.request_id == "op-off-sim03"
        assert runtime.control_for("SIM-03").operator_pressed_pump_off(0.0, clock.now() + 1)
        # Other chambers have no operator pump-off recorded
        for cid in ("SIM-04", "SIM-05", "SIM-06"):
            assert not runtime.control_for(cid).operator_pressed_pump_off(0.0, clock.now() + 1)

        # Advance time and verify SIM-04..SIM-06 keep running and obeying schedule (22:00 light off)
        world.sims["SIM-01"].fail_off = False
        for _ in range(3):
            await world.beat(runtime, 30.0)
        for cid in ("SIM-04", "SIM-05", "SIM-06"):
            assert runtime.workflow.stage(f"stage-{cid}").state is StageState.RUNNING
            assert world.sims[cid].config["device"]["light"]["mLevel"] == ROUND_LIGHT[1]
            # Samples continue flowing into their experiments
            assert len(runtime.archive.samples(started[cid][1])) >= 3
    finally:
        await world.shutdown()


# --- Per-device FrozenWatch, StageChecks, and IdleCare isolation ---------------------------------


async def test_per_device_frozen_stage_checks_and_idle_care_isolation(tmp_path):
    """Frozen readings, stage checks, and idle levels stay strictly isolated per device."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(
        tmp_path,
        clock,
        chamber_ids=("SIM-01", "SIM-02"),
        multi_user=False,
        idle_by_device={"SIM-02": {Channel.LIGHT: 15, Channel.EXHAUST: 20}},
    )
    runtime = await world.boot()
    try:
        # Start a stage ONLY on SIM-01 (with a manual task due at 10:05); leave SIM-02 idle!
        task = ManualTask(id="check-1005", kind="photo", at="10:05", make_up_allowed=False)
        proj1, _exp1, stage1 = await world.start_chamber_stage(
            runtime,
            "SIM-01",
            "op-1",
            duration_seconds=2 * 86400,
            manual_tasks=(task,),
        )
        # Approve safety on SIM-02 so IdleCare can run
        runtime.control_for("SIM-02").approve_safety(make_safety(), "op-1")

        # Tick: SIM-01 runs its stage (light=70); SIM-02 aligns to idle (light=15, exhaust=20)
        await world.beat(runtime, 60.0)
        await world.beat(runtime, 60.0)
        assert world.sims["SIM-01"].config["device"]["light"]["mLevel"] == ROUND_LIGHT[1]
        assert world.sims["SIM-02"].config["device"]["light"]["mLevel"] == 15
        assert world.sims["SIM-02"].config["device"]["blower"]["mLevel"] == 20

        # Open a frozen reading on SIM-01 ONLY; verify SIM-02's frozen query does not see it
        start, _end = day_bounds(date(2027, 1, 15), runtime.settings.report_timezone)
        runtime.archive.open_frozen("temp", 21.0, start + 3600, device_id="SIM-01")
        assert len(runtime.archive.open_frozen_periods(device_id="SIM-01")) == 1
        assert len(runtime.archive.open_frozen_periods(device_id="SIM-02")) == 0

        # Advance past the 2-hour ON_TIME_SECONDS deadline so StageChecks on SIM-01 opens
        # task_missed, and verify SIM-02's StageChecks does NOT close it!
        clock.advance(7800)
        await world.beat(runtime, 60.0)
        missed = [
            a
            for a in runtime.book.open()
            if a.kind == "task_missed" and a.scope == ("stage", stage1)
        ]
        assert missed, "SIM-02's StageChecks must not close SIM-01's task_missed alert"

        # Now start a stage on SIM-02 and verify daily reports keep frozen readings isolated
        proj2, _exp2, _stage2 = await world.start_chamber_stage(
            runtime, "SIM-02", "op-1", duration_seconds=2 * 86400
        )
        await world.beat(runtime, 60.0)
        clock.advance(86400)
        await world.beat(runtime, 60.0)

        rep1 = runtime.reports.get(proj1, "2027-01-15")
        rep2 = runtime.reports.get(proj2, "2027-01-15")
        assert rep1 is not None and "temp stuck at 21" in rep1
        assert rep2 is not None and "temp stuck at 21" not in rep2
    finally:
        await world.shutdown()


async def test_tick_cell_runs_single_device_independently(tmp_path):
    """``runtime.tick_cell(device_id)`` ticks only the requested cell."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=False)
    runtime = await world.boot()
    try:
        await world.start_chamber_stage(runtime, "SIM-01", "op-1")
        await world.start_chamber_stage(runtime, "SIM-02", "op-1")
        assert runtime.cell("SIM-01").executor.heartbeat() is None
        assert runtime.cell("SIM-02").executor.heartbeat() is None

        clock.advance(10.0)
        await runtime.cell("SIM-01").bridge.request("getDevSta")
        await runtime.tick_cell("SIM-01")

        assert runtime.cell("SIM-01").executor.heartbeat() is not None
        assert runtime.cell("SIM-02").executor.heartbeat() is None
        assert world.sims["SIM-01"].config["device"]["light"]["mLevel"] == ROUND_LIGHT[1]
        assert world.sims["SIM-02"].config["device"]["light"]["mLevel"] != ROUND_LIGHT[1]
    finally:
        await world.shutdown()


async def test_unknown_cell_raises_key_error(tmp_path):
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=False)
    runtime = await world.boot()
    try:
        with pytest.raises(KeyError, match="SIM-99"):
            runtime.cell("SIM-99")
    finally:
        await world.shutdown()


# --- Adversarial & safety regression tests (S1–S5, H2–H4, M1–M6) --------------------------------


def test_s2_case_insensitive_and_colon_dir_collisions_and_greenhouse_uniqueness(tmp_path):
    """S2/M1/M5: Reject case-insensitive & normalized dir collisions, unsafe IDs, dup gh IDs."""
    # Case-insensitive collision (macOS/Windows APFS/NTFS)
    with pytest.raises(ValidationError, match="case-insensitive"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            devices=[DeviceConfig(id="chamber-A"), DeviceConfig(id="chamber-a")],
        )
    # Normalized colon collision (AA:BB vs AA_BB)
    with pytest.raises(ValidationError, match="case-insensitive"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            devices=[DeviceConfig(id="AA:BB"), DeviceConfig(id="AA_BB")],
        )
    # Case-insensitive BLE MAC collision
    with pytest.raises(ValidationError, match="case-insensitive"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            devices=[
                DeviceConfig(id="AA:BB:CC:DD:EE:FF"),
                DeviceConfig(id="aa:bb:cc:dd:ee:ff"),
            ],
        )
    # BLE MAC maps to colon-free storage directory
    ble_multi = Settings(
        token="t" * 32,
        data_dir=tmp_path / "d",
        devices=[DeviceConfig(id="AA:BB:CC:DD:EE:01"), DeviceConfig(id="AA:BB:CC:DD:EE:02")],
    )
    assert ble_multi.device_data_dir("AA:BB:CC:DD:EE:01") == (
        tmp_path / "d" / "devices" / "AA_BB_CC_DD_EE_01"
    )
    # Trailing dot and case-insensitive reserved "UNKNOWN" rejected
    with pytest.raises(ValidationError):
        DeviceConfig(id="SIM-01.")
    with pytest.raises(ValidationError):
        DeviceConfig(id="UNKNOWN")
    # Explicit greenhouse_id colliding with auto-generated gh-01 rejected (M5)
    with pytest.raises(ValidationError, match="greenhouse id values must be unique"):
        Settings(
            token="t" * 32,
            data_dir=tmp_path / "d",
            chambers=[DeviceConfig(id="SIM-01"), DeviceConfig(id="SIM-02", greenhouse_id="gh-01")],
        )


async def test_s1_stop_auto_and_before_bridge_closes_isolate_faults_and_run_concurrently():
    """S1: A stalled or raising device 1 never starves or skips device 2's pump-off."""
    dev2_stopped = asyncio.Event()
    dev1_release = asyncio.Event()
    closed: list[str] = []
    ended: list[str] = []

    class SlowIrr:
        _device_id = "SIM-01"

        async def stop(self) -> None:
            await dev1_release.wait()
            raise RuntimeError("SIM-01 radio hung")

    class FastIrr:
        _device_id = "SIM-02"

        async def stop(self) -> None:
            dev2_stopped.set()

    class FakeCtrl:
        def __init__(self, device_id: str, fail_end: bool = False):
            self.device_id = device_id
            self._fail_end = fail_end

        def close_for_stop(self) -> None:
            closed.append(self.device_id)

        async def irrigation_ended(self) -> None:
            ended.append(self.device_id)
            if self._fail_end:
                raise RuntimeError(f"{self.device_id} end failed")

    c1, c2 = FakeCtrl("SIM-01", fail_end=True), FakeCtrl("SIM-02")
    rt = SimpleNamespace(
        cells={
            "SIM-01": SimpleNamespace(control=c1, auto_irrigation=SlowIrr()),
            "SIM-02": SimpleNamespace(control=c2, auto_irrigation=FastIrr()),
        },
        control=c1,
    )
    stop_task = asyncio.create_task(before_bridge_closes(rt)())
    # Device 2 must finish stopping while device 1 is still stalled!
    await asyncio.wait_for(dev2_stopped.wait(), timeout=1.0)
    dev1_release.set()
    with pytest.raises(RuntimeError, match="SIM-01 radio hung"):
        await asyncio.wait_for(stop_task, timeout=1.0)
    assert closed == ["SIM-01", "SIM-02"]
    assert set(ended) == {"SIM-01", "SIM-02"}


async def test_s1_runtime_stop_direct_closes_for_stop_and_isolates_bridge_failures(tmp_path):
    """S1/M1: Direct Runtime.stop() calls close_for_stop on all cells and closes DBs on errors."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=False)
    runtime = await world.boot()
    sim02_bridge_stopped = False
    orig_stop_02 = runtime.cell("SIM-02").bridge.stop

    async def failing_stop_01() -> None:
        raise RuntimeError("SIM-01 bridge stop crashed")

    async def tracked_stop_02() -> None:
        nonlocal sim02_bridge_stopped
        sim02_bridge_stopped = True
        await orig_stop_02()

    runtime.cell("SIM-01").bridge.stop = failing_stop_01  # type: ignore[method-assign]
    runtime.cell("SIM-02").bridge.stop = tracked_stop_02  # type: ignore[method-assign]

    await runtime.stop()
    assert sim02_bridge_stopped
    assert runtime.cell("SIM-01").control._stopping
    assert runtime.cell("SIM-02").control._stopping
    # Clean up SIM-01's bridge task since we replaced its stop()
    if runtime.cell("SIM-01").bridge.task is not None:
        runtime.cell("SIM-01").bridge.task.cancel()


def test_s1_start_pump_off_multi_device_switches_off_unclean_device_2(tmp_path, monkeypatch):
    """S1: Failed startup in multi-device mode inspects devices/<id>/control.sqlite3 for all."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=False)
    register_write_host(world.settings, clock)

    async def _seed() -> None:
        rt = await world.boot(register=False)
        # Leave SIM-02 unclean while SIM-01 is clean
        rt.cell("SIM-01").control.ledger.close()
        # Close DBs cleanly without marking SIM-02 clean
        for cell in rt.cells.values():
            await cell.bridge.stop()
        for db in rt.databases:
            db.close()

    asyncio.run(_seed())

    switched: list[str] = []

    async def fake_switch_off(dev_settings: Settings) -> bool:
        switched.append(dev_settings.device)
        return True

    monkeypatch.setattr(start_pump_off, "_switch_off", fake_switch_off)
    monkeypatch.setattr(start_pump_off, "_tell", lambda *_a: None)
    monkeypatch.setattr(start_pump_off, "_roots", lambda: [tmp_path / "marks"])
    (tmp_path / "marks").mkdir(mode=0o700)

    err = OSError(errno.ENOSPC, "No space left on device", str(world.settings.data_dir / "db"))
    start_pump_off.after_failed_start(world.settings, err, begun={"SIM-01": True, "SIM-02": False})
    assert switched == ["SIM-02"]

    # Second failed start is suppressed by mark until forget() clears it
    start_pump_off.after_failed_start(world.settings, err, begun={"SIM-01": True, "SIM-02": False})
    assert switched == ["SIM-02"]
    start_pump_off.forget(world.settings)
    start_pump_off.after_failed_start(world.settings, err, begun={"SIM-01": True, "SIM-02": False})
    assert switched == ["SIM-02", "SIM-02"]


async def test_s3_shared_run_health_no_1hz_storm_and_report_and_startup_alerts_resolve(tmp_path):
    """S3/M6: Healthy cells never close shared run_health; report & startup alerts resolve."""
    clock = FakeClock(now=local("10:05"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=False)
    runtime = await world.boot()
    try:
        for cid in ("SIM-01", "SIM-02"):
            await world.start_chamber_stage(runtime, cid, "op-1", duration_seconds=2 * 86400)

        # Force a shared run_health failure while both cells stay completely healthy
        runtime.health.probes["archive_write"] = lambda: 99999.0
        await world.beat(runtime, 60.0)
        shared_alerts = [
            a for a in runtime.book.open() if a.kind == "run_health" and a.key == "shared"
        ]
        assert len(shared_alerts) == 1
        first_event_id = shared_alerts[0].event_id

        # Tick 3 more times with healthy cells: event_id MUST remain identical (no 1 Hz storm!)
        for _ in range(3):
            await world.beat(runtime, 60.0)
        shared_after = [
            a for a in runtime.book.open() if a.kind == "run_health" and a.key == "shared"
        ]
        assert len(shared_after) == 1
        assert shared_after[0].event_id == first_event_id
        assert shared_after[0].count >= 4

        # Failed report opens ONLY device-scoped alert, and resolves once report succeeds
        orig_report_text = runtime_report.report_text
        should_fail = True

        async def flaky_sim01(rt, stage, day):
            if should_fail and stage.run_sheet.device_id == "SIM-01":
                raise RuntimeError("transient report fault")
            return await orig_report_text(rt, stage, day)

        runtime_report.report_text = flaky_sim01
        try:
            clock.advance(86400)
            await world.beat(runtime, 60.0)
            rep_alerts = [
                a for a in runtime.book.open() if a.kind == "tick_step" and a.key == "report"
            ]
            assert len(rep_alerts) == 1
            assert rep_alerts[0].scope == ("device", "SIM-01")

            should_fail = False
            runtime.background._held_until.clear()
            await world.beat(runtime, 60.0)
            rep_alerts_after = [
                a for a in runtime.book.open() if a.kind == "tick_step" and a.key == "report"
            ]
            assert rep_alerts_after == []
        finally:
            runtime_report.report_text = orig_report_text

        # M6: start_cell failure alert resolves on clean start_cell
        runtime._alert(
            "tick_step",
            "startup",
            "startup (SIM-01): boom",
            scope=("device", "SIM-01"),
            code="tick_step",
            params={"step": "startup"},
        )
        await start_cell(runtime, runtime.cell("SIM-01"))
        assert not [
            a
            for a in runtime.book.open()
            if a.kind == "tick_step" and a.key == "startup" and a.scope == ("device", "SIM-01")
        ]
    finally:
        await world.shutdown()


async def test_s4_single_project_multi_chamber_reports_and_recurring_frozen_isolation(tmp_path):
    """S4: One project on 2 chambers gets both reports; SIM-01 recurring frozen never leaks."""
    clock = FakeClock(now=local("10:05"))
    channel = RecordingChannel()
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=True)
    runtime = await world.boot(channels={"telegram": channel})
    try:
        runtime.access_parts.locks.lock("alice", ("gh-01", "gh-02"))
        op = _actor("alice", clock.now())
        for cid in ("SIM-01", "SIM-02"):
            runtime.control_for(cid).approve_safety(make_safety(), op.id)

        # ONE shared project with two concurrent rounds/stages on SIM-01 (high) and SIM-02 (control)
        flow = runtime.workflow
        project_id = flow.create_project("shared-2chamber", op)
        proto = make_protocol(id="proto-shared", project_id=project_id)
        flow.save_protocol(proto, op)
        for cid, level in (("SIM-01", ROUND_LIGHT[1]), ("SIM-02", 40)):
            rnd = flow.create_round(project_id, proto.id, op)
            sheet = make_run_sheet(
                id=f"sheet-{cid}",
                project_id=project_id,
                experiment_id=f"exp-{cid}",
                stage_id=f"stage-{cid}",
                device_id=cid,
                protocol_id=proto.id,
                protocol_version=proto.version,
                duration_seconds=5 * 86400,
                timed_actions=light_schedule(level),
                sampling=SamplingPlan(interval_seconds=60, max_gap_seconds=120),
            )
            findings = flow.submit_run_sheet(rnd, sheet, Actor(kind="model", id="planner"))
            assert not [f for f in findings if f.blocking], findings
            flow.approve(f"stage-{cid}", op)
            await flow.start_stage(f"stage-{cid}", op)

        # Record 3 recurring days of frozen temp on SIM-01 ONLY (2027-01-13, 14, 15 at 11:00)
        for day_offset in (-2, -1, 0):
            base = local("11:00") + day_offset * 86400
            pid = runtime.archive.open_frozen("temp", 21.0, base, device_id="SIM-01")
            runtime.archive.close_frozen(pid, "temp", base + 1800, "value_changed")

        await world.beat(runtime, 60.0)
        clock.advance(86400)
        await world.beat(runtime, 60.0)

        rep1 = runtime.reports.get(project_id, "2027-01-15", device_id="SIM-01")
        rep2 = runtime.reports.get(project_id, "2027-01-15", device_id="SIM-02")
        assert rep1 is not None and "Device: SIM-01" in rep1
        assert rep2 is not None and "Device: SIM-02" in rep2
        assert "temp frozen on 3 of the last 7 days" in rep1
        assert "temp frozen" not in rep2
        assert "temp stuck" not in rep2
        assert runtime.reports.scope_of(project_id, "2027-01-15", device_id="SIM-01") == (
            "device",
            "SIM-01",
        )
        assert runtime.reports.scope_of(project_id, "2027-01-15", device_id="SIM-02") == (
            "device",
            "SIM-02",
        )
    finally:
        await world.shutdown()


async def test_s5_recovery_number_settle_rights_and_hand_control_per_device(tmp_path):
    """S5: Per-device recovery_number in _add_stage, SettleRights._named, and HandControl."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=True)
    runtime = await world.boot()
    try:
        runtime.access_parts.locks.lock("alice", ("gh-01",))
        runtime.access_parts.locks.lock("bob", ("gh-02",))
        alice = _actor("alice", clock.now())
        bob = _actor("bob", clock.now())
        runtime.control_for("SIM-01").approve_safety(make_safety(), alice.id)
        runtime.control_for("SIM-02").approve_safety(make_safety(), bob.id)
        await world.beat(runtime, 10.0)

        # 1) HandControl on SIM-01 (gets right #N) must NOT protect an orphaned right #N on SIM-02
        hand = runtime.access_parts.hand
        session1 = await hand.take("gh-01", alice)
        assert session1.right_number in hand.rights_in_use("SIM-01")
        assert session1.right_number not in hand.rights_in_use("SIM-02")

        # Also open a HandControl session on non-primary SIM-02 and confirm resume() keeps it alive
        session2 = await hand.take("gh-02", bob)
        await hand.resume()
        assert hand.open_session("SIM-02") is not None
        assert hand.open_session("SIM-02").session_id == session2.session_id
        await hand.back("gh-02", bob)

        # Create an orphaned unnamed right on SIM-02 with the same number if possible, and settle
        ctrl2 = runtime.control_for("SIM-02")
        orphan = ctrl2.grant(
            RightKind.MANUAL, RightScope(device_id="SIM-02", channels=(Channel.LIGHT,)), "bob"
        )
        assert ctrl2.right(orphan).revoked_at is None
        await runtime.cell("SIM-02").settle_rights.step(runtime.workflow, device_id="SIM-02")
        assert ctrl2.right(orphan).revoked_at is not None

        # 2) Bump recovery ONLY on SIM-02; new stage on SIM-02 gets SIM-02's recovery_number
        new_num = await runtime.bump_recovery("sim02-restore", device_id="SIM-02")
        assert new_num != runtime.control_for("SIM-01").recovery_number()
        # Re-approve safety on SIM-02 after recovery bump (new version required)
        runtime.control_for("SIM-02").approve_safety(make_safety(version=2), bob.id)
        _proj, _exp, stage2 = await world.start_chamber_stage(runtime, "SIM-02", "bob")
        row2 = runtime.workflow.store.stage(stage2)
        assert row2.recovery_number == new_num
        assert runtime.workflow.stage(stage2).state is StageState.RUNNING
    finally:
        await world.shutdown()


async def test_h4_m2_file_progress_reset_unknown_samples_legacy_frozen_and_audits(tmp_path):
    """H4/M2/schedule_audits: DB reset preserves high-water mark, unknown IDs isolated, audits."""
    clock = FakeClock(now=local("10:00"))
    world = MultiWorld(tmp_path, clock, chamber_ids=("SIM-01", "SIM-02"), multi_user=False)
    runtime = await world.boot()
    try:
        # 1) H4: Ingest 10 rows for SIM-01, reset file back to row 1, ingest in 2 batches (5+5)
        t0 = clock.now()
        batch_old = [
            RawSample(
                cursor=i,
                device_id="SIM-01",
                experiment_id="exp-h4",
                stage_id="st-h4",
                received_at=t0 + i,
                clock_synced=True,
                data={"sensor": {"temp": 20.0}},
            )
            for i in range(1, 11)
        ]
        assert runtime.archive.ingest(batch_old, "SIM-01", per_device=True) == 10

        # New file starts at cursor 1..10 with later timestamps, ingested in two batches
        batch_new_1 = [
            RawSample(
                cursor=i,
                device_id="SIM-01",
                experiment_id="exp-h4",
                stage_id="st-h4",
                received_at=t0 + 1000 + i,
                clock_synced=True,
                data={"sensor": {"temp": 25.0}},
            )
            for i in range(1, 6)
        ]
        batch_new_2 = [
            RawSample(
                cursor=i,
                device_id="SIM-01",
                experiment_id="exp-h4",
                stage_id="st-h4",
                received_at=t0 + 1000 + i,
                clock_synced=True,
                data={"sensor": {"temp": 25.0}},
            )
            for i in range(6, 11)
        ]
        assert runtime.archive.ingest(batch_new_1, "SIM-01", per_device=True) == 5
        # High-water mark MUST still be 10 so batch 2 does not collide and drop rows 6..10!
        assert runtime.archive.progress.lines()["SIM-01"] == 10
        assert runtime.archive.ingest(batch_new_2, "SIM-01", per_device=True) == 5
        assert len(runtime.archive.samples("exp-h4")) == 20

        # 2) M2b: Two devices ingesting UNKNOWN_DEVICE rows at cursor 1 do not collide
        u1 = [
            RawSample(
                cursor=1,
                device_id=UNKNOWN_DEVICE,
                experiment_id="exp-u1",
                stage_id=None,
                received_at=t0 + 2000,
                clock_synced=True,
                data={"sensor": {"temp": 19.0}},
            )
        ]
        u2 = [
            RawSample(
                cursor=1,
                device_id=UNKNOWN_DEVICE,
                experiment_id="exp-u2",
                stage_id=None,
                received_at=t0 + 2001,
                clock_synced=True,
                data={"sensor": {"temp": 22.0}},
            )
        ]
        assert runtime.archive.ingest(u1, "SIM-01", per_device=True) == 1
        assert runtime.archive.ingest(u2, "SIM-02", per_device=True) == 1

        # 3) M2a: Legacy unowned frozen_marks claimed by primary SIM-01, invisible to SIM-02
        legacy_pid = runtime.archive.open_frozen("humi", 55.0, t0, device_id=None)
        claimed = runtime.archive.claim_unowned_frozen("SIM-01")
        assert claimed == 1
        assert any(p.period_id == legacy_pid for p in runtime.archive.open_frozen_periods("SIM-01"))
        assert not any(
            p.period_id == legacy_pid for p in runtime.archive.open_frozen_periods("SIM-02")
        )

        # 4) schedule_audits creates audit tasks for BOTH active chambers (not just primary)
        p1, _e1, s1 = await world.start_chamber_stage(
            runtime, "SIM-01", "op-1", duration_seconds=3 * 86400
        )
        p2, _e2, s2 = await world.start_chamber_stage(
            runtime, "SIM-02", "op-1", duration_seconds=3 * 86400
        )
        runtime.budget.set(p1, Budget(max_calls=20, max_cost=10.0))
        runtime.budget.set(p2, Budget(max_calls=20, max_cost=10.0))
        clock.advance(86400 + 60)
        created = schedule_audits(runtime)
        assert created == 2
        triggers = {t.trigger_event_id for t in runtime.tasks.open_tasks(("auditor",))}
        assert f"audit:{s1}:day1" in triggers
        assert f"audit:{s2}:day1" in triggers
    finally:
        await world.shutdown()
