"""Full-stack automated smoke & isolation tests for the 6-chamber (2+4) local workbench launcher.

Covers:
1. Single-process startup of 6 ``DeviceCell``s (``CH-01``..``CH-06``) with
   ``SimulatedChamberDriver`` and L2 simulated-chamber authority enabled for both users;
2. Real HTTP login for Alice (2 chambers) and Bob (4 chambers), plus strict cross-user isolation
   on ``/wb/projects/{id}/agents``, ``/wb/projects/{id}/events``, and ``/wb/me/events``;
3. Fast-forward ticks advancing 6-chamber climate, archive ingestion, sigmoidal crop growth, and
   shared phenotyping imager queueing (RGB + multispectral) with cross-user isolation;
4. Deterministic fault script injection on 2 chambers (``CH-02``, ``CH-05``) and bit-for-bit
   reproducibility under the same ``--seed``;
5. Harness (``builtin`` / ``scripted`` / ``claude-agent-sdk``) and team-spec (``research-8`` /
   ``classic-5`` / ``steward-per-chamber``) wiring, plus ``--data-dir`` reuse;
6. ``scripts/dev_workbench_6chamber.py`` CLI ``--smoke-ticks`` & ``--check-only`` execution and
   clean shutdown with zero unclosed SQLite connections or leaked file descriptors.
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import json
import os
import re
import selectors
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from growbridge.agents.llm import ModelReply, OpenAICompatibleClient, ToolCall
from growbridge.api import create_app
from growbridge.archive.models import ActionState, AuthorityLevel, Budget, ResearchTask
from growbridge.control.driver import SetpointTarget
from growbridge.control.ledger import FLAG_INTERLOCK
from growbridge.ports import Actor, Denied
from growbridge.runtime import build_runtime
from growbridge.runtime_agents import make_dispatcher, run_agents
from growbridge.runtime_auto import stop_auto
from growbridge.sim.dev_six_chamber import (
    AI_MODE_AUTO,
    AI_MODE_LIVE,
    AI_MODE_LOCAL,
    ASSIGNMENT_FREE,
    ASSIGNMENT_TWO_PLUS_FOUR,
    DEFAULT_CHAMBER_IDS,
    DEFAULT_FAULT_CHAMBERS,
    DEFAULT_USER_A_CHAMBERS,
    DEFAULT_USER_B_CHAMBERS,
    SIM_CLOCK_FILE,
    SUPPORTED_HARNESSES,
    SUPPORTED_TEAM_SPECS,
    SixChamberWorkbench,
    SixChamberWorkbenchConfig,
    _free_chambers_provider,
    agents_workbench_forever,
    assemble_six_chamber_workbench,
    build_six_chamber_settings,
    format_smoke_summary,
    load_role_models,
    resolve_six_chamber_ai_client,
)
from growbridge.sim.fleet import ActorContext, ActorRole, PermissionDeniedError
from growbridge.sim.guided_client import GuidedDesignModelClient
from growbridge.sim.phenotyping import ImagerModality
from growbridge.workflow.model_actions import ModelActionLedger, ModelActionState
from growbridge.workflow.states import StageState, TaskState

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_SCRIPT = REPO_ROOT / "scripts" / "dev_workbench_6chamber.py"
FAST_SCRYPT = 2**10  # keep operator login quick in tests


def _parse_sse(body: str) -> list[dict]:
    events: list[dict] = []
    for block in body.split("\n\n"):
        lines = [line for line in block.splitlines() if line]
        if not lines:
            continue
        event_id = None
        event_name = None
        data_lines: list[str] = []
        for line in lines:
            if line.startswith(":"):
                continue
            if line.startswith("id:"):
                event_id = line.split(":", 1)[1].strip()
            elif line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append(
                {
                    "id": event_id,
                    "event": event_name,
                    "data": json.loads("\n".join(data_lines)),
                }
            )
    return events


async def _start_workbench(
    tmp_path: Path,
    *,
    name: str = "data",
    port: int = 0,
    fast_forward: float = 60.0,
    faults: bool = False,
    harness: str = "builtin",
    team_spec: str = "research-8",
    seed: int = 42,
    assignment: str = ASSIGNMENT_TWO_PLUS_FOUR,
    sensor_noise: bool = True,
    seed_initial_captures: bool = True,
    seed_demo_actions: bool = True,
) -> SixChamberWorkbench:
    config = SixChamberWorkbenchConfig(
        data_dir=tmp_path / name,
        port=port,
        fast_forward=fast_forward,
        faults=faults,
        harness=harness,
        team_spec=team_spec,
        seed=seed,
        assignment=assignment,
        sensor_noise=sensor_noise,
        seed_initial_captures=seed_initial_captures,
        seed_demo_actions=seed_demo_actions,
        scrypt_n=FAST_SCRYPT,
    )
    return await assemble_six_chamber_workbench(
        config,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )


def _open_fd_count() -> int | None:
    for path in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(path):
            return len(os.listdir(path))
    return None


# --- 1. Single-process 6 DeviceCells, 2+4 accounts, L2 authority & HTTP cross-user isolation -----


async def test_six_device_cells_two_plus_four_login_and_strict_http_isolation(tmp_path):
    wb = await _start_workbench(tmp_path, port=0, fast_forward=60.0)
    try:
        # 6 isolated DeviceCells in one process with SimulatedChamberDrivers attached
        assert wb.runtime.is_multi_device
        assert wb.runtime.device_ids() == DEFAULT_CHAMBER_IDS
        assert len(wb.runtime.cells) == 6
        assert wb.port >= 1024
        for cid in DEFAULT_CHAMBER_IDS:
            cell = wb.runtime.cell(cid)
            assert cell.device_id == cid
            assert cell.driver is wb.sim.drivers[cid]
            assert cell.driver.capabilities().is_simulated is True
            assert wb.runtime.workflow.active_stage(cid).state is StageState.RUNNING
            assert (wb.settings.data_dir / "devices" / cid / "control.sqlite3").exists()
            assert (wb.settings.data_dir / "devices" / cid / "growbridge.sqlite3").exists()

        # 2+4 ownership, L2 simulated authority, and secret redaction in repr()
        alice = wb.accounts["alice"]
        bob = wb.accounts["bob"]
        assert alice.chambers == DEFAULT_USER_A_CHAMBERS
        assert bob.chambers == DEFAULT_USER_B_CHAMBERS
        assert alice.secret not in repr(alice)
        assert bob.secret not in repr(bob)
        assert alice.project_id and bob.project_id and alice.project_id != bob.project_id

        autonomy = wb.runtime.workflow.autonomy
        assert autonomy is not None
        assert autonomy.is_on(alice.project_id)
        assert autonomy.is_on(bob.project_id)
        assert autonomy.sim_level(alice.project_id) is AuthorityLevel.L2
        assert autonomy.sim_level(bob.project_id) is AuthorityLevel.L2
        for cid in DEFAULT_USER_A_CHAMBERS:
            assert wb.authority.assignment_of(cid).project_id == alice.project_id
            assert wb.delegations[(alice.project_id, cid)].authority_level is AuthorityLevel.L2
        for cid in DEFAULT_USER_B_CHAMBERS:
            assert wb.authority.assignment_of(cid).project_id == bob.project_id
            assert wb.delegations[(bob.project_id, cid)].authority_level is AuthorityLevel.L2

        # Run 2 fast-forward ticks so telemetry & samples populate before HTTP inspection
        await wb.smoke_run(2)

        transport = httpx.ASGITransport(app=wb.app)
        base_url = wb.base_url
        headers = {"origin": base_url, "x-growbridge-ui": "1"}

        async with (
            httpx.AsyncClient(transport=transport, base_url=base_url) as anon_client,
            httpx.AsyncClient(transport=transport, base_url=base_url) as alice_client,
            httpx.AsyncClient(transport=transport, base_url=base_url) as bob_client,
        ):
            # Unauthenticated access is rejected with 401
            unauth = await anon_client.get(f"/wb/projects/{alice.project_id}/agents")
            assert unauth.status_code == 401
            unauth_events = await anon_client.get("/wb/me/events?follow=false")
            assert unauth_events.status_code == 401

            # Both Alice and Bob log in with their runtime-generated credentials
            r_alice = await alice_client.post(
                "/wb/login",
                json={"name": alice.username, "secret": alice.secret},
                headers=headers,
            )
            assert r_alice.status_code == 200, r_alice.text
            r_bob = await bob_client.post(
                "/wb/login",
                json={"name": bob.username, "secret": bob.secret},
                headers=headers,
            )
            assert r_bob.status_code == 200, r_bob.text

            # /wb/projects/{id}/agents: Alice sees ONLY her 2 chambers; Bob sees ONLY his 4
            alice_agents = await alice_client.get(f"/wb/projects/{alice.project_id}/agents")
            assert alice_agents.status_code == 200, alice_agents.text
            alice_body = alice_agents.json()
            assert sorted(c["device_id"] for c in alice_body["chambers"]) == list(
                DEFAULT_USER_A_CHAMBERS
            )
            assert all(c["stage_state"] == "running" for c in alice_body["chambers"])

            bob_agents = await bob_client.get(f"/wb/projects/{bob.project_id}/agents")
            assert bob_agents.status_code == 200, bob_agents.text
            bob_body = bob_agents.json()
            assert sorted(c["device_id"] for c in bob_body["chambers"]) == list(
                DEFAULT_USER_B_CHAMBERS
            )
            assert all(c["stage_state"] == "running" for c in bob_body["chambers"])

            # Cross-user /wb/projects/{id}/agents is denied identically to a missing project
            bob_on_alice = await bob_client.get(f"/wb/projects/{alice.project_id}/agents")
            bob_on_missing = await bob_client.get("/wb/projects/project_nonexistent_999/agents")
            assert bob_on_alice.status_code == 409
            assert bob_on_alice.json()["detail"]["reason"] == "record_not_found"
            assert bob_on_missing.status_code == 409
            assert bob_on_missing.json()["detail"]["reason"] == "record_not_found"

            alice_on_bob = await alice_client.get(f"/wb/projects/{bob.project_id}/agents")
            assert alice_on_bob.status_code == 409
            assert alice_on_bob.json()["detail"]["reason"] == "record_not_found"

            # Cross-user /wb/projects/{id}/events is denied
            bob_alice_sse = await bob_client.get(
                f"/wb/projects/{alice.project_id}/events?follow=false"
            )
            assert bob_alice_sse.status_code == 409
            assert "alice" not in bob_alice_sse.text

            # /wb/me/events strictly isolates Alice's and Bob's events (both default & include_all)
            alice_me = await alice_client.get("/wb/me/events?follow=false")
            assert alice_me.status_code == 200
            alice_events = _parse_sse(alice_me.text)
            assert alice_events
            assert all(e["data"]["project_id"] == alice.project_id for e in alice_events)
            assert bob.project_id not in alice_me.text

            bob_me = await bob_client.get("/wb/me/events?follow=false")
            assert bob_me.status_code == 200
            bob_events = _parse_sse(bob_me.text)
            assert bob_events
            assert all(e["data"]["project_id"] == bob.project_id for e in bob_events)
            assert alice.project_id not in bob_me.text

            bob_me_all = await bob_client.get("/wb/me/events?follow=false&include_all=true")
            assert bob_me_all.status_code == 200
            bob_all_events = _parse_sse(bob_me_all.text)
            assert len(bob_all_events) >= 2
            assert all(e["data"]["project_id"] == bob.project_id for e in bob_all_events)
            assert alice.project_id not in bob_me_all.text

            # Workbench project detail & HTML shell serve cleanly (verifies autonomy_view too)
            proj_resp = await alice_client.get(f"/wb/projects/{alice.project_id}")
            assert proj_resp.status_code == 200, proj_resp.text
            assert proj_resp.json()["autonomy"]["state"] == "on"
            page = await alice_client.get("/workbench")
            assert page.status_code == 200
            assert "workbench" in page.text.lower()
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


# --- 2. Fast-forward climate, sigmoidal crop growth, archive ingestion & shared imaging ----------


async def test_fast_forward_advances_climate_crop_growth_and_shared_imager_queue(tmp_path):
    wb = await _start_workbench(tmp_path, fast_forward=600.0, faults=False, seed=42)
    try:
        initial_weights = {
            cid: wb.sim.fleet.chambers[cid].crop.dry_weight_g for cid in DEFAULT_CHAMBER_IDS
        }
        initial_areas = {
            cid: wb.sim.fleet.chambers[cid].crop.leaf_area_cm2 for cid in DEFAULT_CHAMBER_IDS
        }

        # 6 ticks * 600s = 3600s (1 virtual hour) -> completes all queued RGB + multispectral jobs
        summary = await wb.smoke_run(6)
        assert summary["ticks_executed"] == 6
        assert summary["elapsed_sim_seconds"] == pytest.approx(3600.0)
        assert summary["device_cell_count"] == 6

        for cid in DEFAULT_CHAMBER_IDS:
            chamber = wb.sim.fleet.chambers[cid]
            info = summary["chambers"][cid]
            # Crop grew physiologically in every chamber
            assert chamber.crop.dry_weight_g > initial_weights[cid]
            assert chamber.crop.leaf_area_cm2 > initial_areas[cid]
            # Complete environmental telemetry present
            assert info["connected"] is True
            assert info["temperature_c"] is not None
            assert info["humidity_rh"] is not None
            assert info["vpd_kpa"] is not None and info["vpd_kpa"] > 0.0
            assert info["co2_ppm"] is not None
            assert info["ppfd_umol"] is not None
            assert info["soil_moisture_vwc_pct"] is not None
            # Per-device archive samples recorded
            assert info["archived_samples"] >= 6

        # Shared imager pool queued and completed both RGB and multispectral captures across users
        imager_stats = summary["imagers"]
        assert imager_stats["total_requests"] == 6
        assert imager_stats["completed"] == 6
        assert imager_stats["pending"] == 0
        assert imager_stats["contention_events"] >= 1
        assert set(imager_stats["per_user"]) == {"alice", "bob"}

        alice_actor = ActorContext(actor_id="alice", user_id="alice", role=ActorRole.HUMAN_OPERATOR)
        bob_actor = ActorContext(actor_id="bob", user_id="bob", role=ActorRole.HUMAN_OPERATOR)
        alice_rgb = wb.sim.fleet.read_captures("CH-01", alice_actor, ImagerModality.RGB)
        alice_ms = wb.sim.fleet.read_captures("CH-01", alice_actor, ImagerModality.MULTISPECTRAL)
        assert len(alice_rgb) == 1 and len(alice_rgb[0].sha256) == 64
        assert len(alice_ms) == 1 and "ndvi" in alice_ms[0].metrics

        # Cross-user capture read and request denied by ChamberFleet
        with pytest.raises(PermissionDeniedError):
            wb.sim.fleet.read_captures("CH-01", bob_actor)
        with pytest.raises(PermissionDeniedError):
            wb.sim.fleet.request_capture("CH-03", alice_actor, ImagerModality.RGB)
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


# --- 3. Deterministic fault injection reproducibility across runs --------------------------------


async def test_deterministic_fault_injection_is_observable_and_reproducible(tmp_path):
    wb1 = await _start_workbench(tmp_path, name="run1", fast_forward=60.0, faults=True, seed=12345)
    wb2 = await _start_workbench(tmp_path, name="run2", fast_forward=60.0, faults=True, seed=12345)
    try:
        assert tuple(wb1.sim.fault_script) == DEFAULT_FAULT_CHAMBERS
        # 8 ticks * 60s = 480s -> CH-02 temp stuck + lamp degraded; CH-05 humi offline + link drop
        sum1 = await wb1.smoke_run(8)
        sum2 = await wb2.smoke_run(8)

        assert sum1["faults_enabled"] is True
        assert sum1["fault_chambers"] == list(DEFAULT_FAULT_CHAMBERS)

        # CH-02 has active stuck temp + lamp degradation faults (PPFD noticeably degraded < 220)
        ch02 = sum1["chambers"]["CH-02"]
        assert "fault-ch-02-temp-stuck" in ch02["active_faults"]
        assert "fault-ch-02-lamp-degrade" in ch02["active_faults"]
        assert ch02["ppfd_umol"] is not None and ch02["ppfd_umol"] < 220.0

        # CH-05 has link drop fault active at t=480s; healthy chambers keep running unaffected
        ch05 = sum1["chambers"]["CH-05"]
        assert ch05["connected"] is False
        assert "fault-ch-05-link-drop" in ch05["active_faults"]
        for healthy in ("CH-01", "CH-03", "CH-04", "CH-06"):
            assert sum1["chambers"][healthy]["connected"] is True
            assert sum1["chambers"][healthy]["active_faults"] == []
            assert sum1["chambers"][healthy]["stage_state"] == "running"

        # Exact reproducibility across independent runs with the same seed
        for cid in DEFAULT_CHAMBER_IDS:
            c1, c2 = sum1["chambers"][cid], sum2["chambers"][cid]
            for key in (
                "connected",
                "temperature_c",
                "humidity_rh",
                "vpd_kpa",
                "co2_ppm",
                "ppfd_umol",
                "soil_moisture_vwc_pct",
                "crop_dry_weight_g",
                "crop_leaf_area_cm2",
                "active_faults",
            ):
                assert c1[key] == c2[key], f"{cid}.{key} mismatch: {c1[key]} vs {c2[key]}"

        digests1 = [r.sha256 for r in wb1.sim.completed_captures]
        digests2 = [r.sha256 for r in wb2.sim.completed_captures]
        assert digests1 and digests1 == digests2
    finally:
        await stop_auto(wb1.runtime)
        await wb1.stop()
        await stop_auto(wb2.runtime)
        await wb2.stop()


# --- 4. Harness & team-spec matrix, banner, config validation & data-dir reuse -------------------


@pytest.mark.parametrize("harness", SUPPORTED_HARNESSES)
@pytest.mark.parametrize("team_spec", SUPPORTED_TEAM_SPECS)
async def test_supported_harnesses_and_team_specs_assemble_cleanly(tmp_path, harness, team_spec):
    wb = await _start_workbench(
        tmp_path,
        name=f"{harness}-{team_spec}",
        harness=harness,
        team_spec=team_spec,
        seed_initial_captures=False,
    )
    try:
        summary = await wb.smoke_run(1)
        assert summary["harness"] == harness
        assert summary["team_spec"]["id"].startswith(team_spec)
        banner = wb.format_banner()
        assert wb.workspace_url in banner
        assert "alice" in banner and "bob" in banner
        assert harness in banner
        assert team_spec in banner
        text = format_smoke_summary(summary)
        for cid in DEFAULT_CHAMBER_IDS:
            assert cid in text
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


async def test_per_chamber_authority_enforces_takeover_interlock_isolation_and_owner_check(
    tmp_path,
):
    """Each chamber has its own AgentAuthorityService bound to its own DeviceCell ledger & gate."""
    wb = await _start_workbench(
        tmp_path, name="iso", port=0, fast_forward=60.0, seed_demo_actions=False
    )
    try:
        # Every chamber's authority service uses its own isolated DeviceCell ledger & PriorityGate
        seen_ledgers = set()
        for cid in DEFAULT_CHAMBER_IDS:
            svc = wb.authority_for(cid)
            cell = wb.runtime.cell(cid)
            assert svc.ledger is cell.control.ledger
            assert svc.gate_for(cid) is cell.control.gate
            seen_ledgers.add(id(svc.ledger))
        assert len(seen_ledgers) == 6

        alice = wb.accounts["alice"]
        bob = wb.accounts["bob"]
        assert alice.project_id and bob.project_id
        now = wb.sim.clock.now()
        alice_actor = Actor(kind="operator", id="alice", reauth_at=now, role="user")
        bob_actor = Actor(kind="operator", id="bob", reauth_at=now, role="user")
        model_actor = Actor(kind="model", id="controller")

        # 1. Cross-user project_owner_check: Alice cannot settle/handback Bob's CH-03
        with pytest.raises(Denied) as cross_settle:
            wb.authority.settle_unknown_agent_writes("CH-03", alice_actor)
        assert cross_settle.value.reason == "record_not_found"

        with pytest.raises(Denied) as cross_handback:
            wb.authority.human_handback("CH-03", alice_actor)
        assert cross_handback.value.reason == "record_not_found"

        # Bob owns CH-03's project and can settle his own chamber
        assert wb.authority.settle_unknown_agent_writes("CH-03", bob_actor) == []

        # 2. Grant L2 agent rights on CH-01 (Alice) and CH-03 (Bob)
        right_ch01 = wb.authority.grant_agent_right(
            driver=wb.sim.drivers["CH-01"],
            project_id=alice.project_id,
            agent_role="controller",
            run_id="run-ch01",
            delegation=wb.delegations[(alice.project_id, "CH-01")],
            expires_at=now + 3600.0,
            role_holds_chamber_right=True,
            actor=model_actor,
        )
        right_ch03 = wb.authority.grant_agent_right(
            driver=wb.sim.drivers["CH-03"],
            project_id=bob.project_id,
            agent_role="controller",
            run_id="run-ch03",
            delegation=wb.delegations[(bob.project_id, "CH-03")],
            expires_at=now + 3600.0,
            role_holds_chamber_right=True,
            actor=model_actor,
        )

        # 3. Interlock on CH-03 blocks CH-03 ONLY; Alice's CH-01 still succeeds
        wb.runtime.cell("CH-03").control.ledger.set_flag(FLAG_INTERLOCK, True)
        with pytest.raises(Denied) as ch03_interlocked:
            await wb.authority.submit_agent_setpoint(
                right_number=right_ch03.number,
                driver=wb.sim.drivers["CH-03"],
                target=SetpointTarget(
                    variable="air.temperature", value=21.5, reason="test ch03 interlock"
                ),
                actor=model_actor,
            )
        assert ch03_interlocked.value.reason == "pump_unconfirmed"

        ch01_ok = await wb.authority.submit_agent_setpoint(
            right_number=right_ch01.number,
            driver=wb.sim.drivers["CH-01"],
            target=SetpointTarget(
                variable="air.temperature", value=22.5, reason="ch01 unaffected by ch03"
            ),
            actor=model_actor,
        )
        assert ch01_ok.state is ActionState.CONFIRMED

        # 4. Interlock on Alice's CH-01 blocks CH-01 ONLY; Bob's CH-03 still succeeds
        wb.runtime.cell("CH-03").control.ledger.set_flag(FLAG_INTERLOCK, False)
        wb.runtime.cell("CH-01").control.ledger.set_flag(FLAG_INTERLOCK, True)
        with pytest.raises(Denied) as ch01_interlocked:
            await wb.authority.submit_agent_setpoint(
                right_number=right_ch01.number,
                driver=wb.sim.drivers["CH-01"],
                target=SetpointTarget(
                    variable="air.temperature", value=22.2, reason="test ch01 interlock"
                ),
                actor=model_actor,
            )
        assert ch01_interlocked.value.reason == "pump_unconfirmed"

        ch03_ok = await wb.authority.submit_agent_setpoint(
            right_number=right_ch03.number,
            driver=wb.sim.drivers["CH-03"],
            target=SetpointTarget(
                variable="air.temperature", value=21.5, reason="ch03 unaffected by ch01"
            ),
            actor=model_actor,
        )
        assert ch03_ok.state is ActionState.CONFIRMED
        wb.runtime.cell("CH-01").control.ledger.set_flag(FLAG_INTERLOCK, False)

        # 5. Human takeover on CH-03 (workflow.takeover writes RightKind.MANUAL to CH-03 ledger)
        #    blocks new agent rights on CH-03 while CH-02 remains unaffected
        await wb.authority.revoke_agent_right(right_ch03.number, device_id="CH-03")
        await wb.runtime.workflow.takeover("stage-ch-03", bob_actor)
        with pytest.raises(Denied) as ch03_taken:
            wb.authority.grant_agent_right(
                driver=wb.sim.drivers["CH-03"],
                project_id=bob.project_id,
                agent_role="controller",
                run_id="run-ch03-after-takeover",
                delegation=wb.delegations[(bob.project_id, "CH-03")],
                expires_at=now + 3600.0,
                role_holds_chamber_right=True,
                actor=model_actor,
            )
        assert ch03_taken.value.reason == "hand_taken"

        right_ch02 = wb.authority.grant_agent_right(
            driver=wb.sim.drivers["CH-02"],
            project_id=alice.project_id,
            agent_role="controller",
            run_id="run-ch02-unaffected",
            delegation=wb.delegations[(alice.project_id, "CH-02")],
            expires_at=now + 3600.0,
            role_holds_chamber_right=True,
            actor=model_actor,
        )
        assert right_ch02.device_id == "CH-02"
    finally:
        await wb.stop()


async def test_multi_chamber_controller_right_rotation_via_real_dispatcher(tmp_path):
    """Real research-8 controller tasks rotate rights across CH-01 and CH-03 without collision."""
    wb = await _start_workbench(tmp_path, name="r1-rotate", port=0, fast_forward=60.0)
    try:
        alice = wb.accounts["alice"]
        bob = wb.accounts["bob"]
        assert alice.project_id and bob.project_id

        class _ScriptedClient:
            def __init__(self, turns: list[ModelReply]) -> None:
                self._turns = list(turns)
                self.tool_results: list[dict] = []

            async def create(
                self,
                *,
                model: str,
                system: str,
                messages,
                tools,
                max_tokens: int,
                effort: str,
            ) -> ModelReply:
                for msg in messages:
                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                self.tool_results.append(block)
                return self._turns.pop(0)

        def _setpoint_turns(call_id: str, device_id: str, value: float, reason: str):
            call = ToolCall(
                id=call_id,
                name="propose_or_apply_sim_setpoint",
                input={
                    "device_id": device_id,
                    "variable": "air.temperature",
                    "value": value,
                    "reason": reason,
                },
            )
            return [
                ModelReply(
                    stop_reason="tool_use",
                    tool_calls=(call,),
                    content=[
                        {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}
                    ],
                ),
                ModelReply(stop_reason="end_turn", text=f"Applied {device_id}={value}"),
            ]

        client = _ScriptedClient(
            [
                *_setpoint_turns("tc-1", "CH-01", 22.5, "alice initial setpoint"),
                *_setpoint_turns("tc-2", "CH-03", 21.5, "bob initial setpoint"),
                *_setpoint_turns("tc-3", "CH-01", 22.8, "alice rotated run setpoint"),
            ]
        )
        dispatcher = make_dispatcher(
            wb.runtime,
            client,
            tmp_path / "work",
            team_spec=wb.sim.team_spec,
        )

        def _make_controller_task(task_id: str, project_id: str, trigger_id: str) -> ResearchTask:
            return wb.runtime.tasks.create(
                ResearchTask(
                    id=task_id,
                    project_id=project_id,
                    question=f"Adjust simulated chamber setpoint ({task_id})",
                    owner_role="controller",
                    budget=Budget(max_calls=8, max_cost=2.0),
                    trigger_event_id=trigger_id,
                    correlation_id=f"corr-{task_id}",
                    state=TaskState.IN_PROGRESS,
                )
            )

        # 1. Alice CH-01 first controller run
        t1 = _make_controller_task("task-ch01-1", alice.project_id, "ev-ch01-1")
        await dispatcher.run_task(t1.id)
        r_ch01_v1 = wb.authority.active_agent_right("CH-01")
        assert r_ch01_v1 is not None
        assert (await wb.sim.drivers["CH-01"].read()).setpoints["air.temperature"] == pytest.approx(
            22.5
        )

        # 2. Bob CH-03 controller run (same per-DB local sequence number, distinct global number)
        t2 = _make_controller_task("task-ch03-1", bob.project_id, "ev-ch03-1")
        await dispatcher.run_task(t2.id)
        r_ch03 = wb.authority.active_agent_right("CH-03")
        assert r_ch03 is not None
        assert r_ch03.number != r_ch01_v1.number
        assert (await wb.sim.drivers["CH-03"].read()).setpoints["air.temperature"] == pytest.approx(
            21.5
        )

        # 3. Alice CH-01 second run rotates right via revoke_agent_right(number) without device_id
        wb.sim.clock.advance(10.0)
        t3 = _make_controller_task("task-ch01-2", alice.project_id, "ev-ch01-2")
        await dispatcher.run_task(t3.id)

        assert all(not block.get("is_error") for block in client.tool_results), client.tool_results
        r_ch01_v2 = wb.authority.active_agent_right("CH-01")
        assert r_ch01_v2 is not None
        assert r_ch01_v2.number != r_ch01_v1.number
        assert r_ch01_v2.number != r_ch03.number
        old_ch01 = wb.authority.get_agent_right(r_ch01_v1.number)
        assert old_ch01 is not None and old_ch01.revoked_at is not None
        # Bob's CH-03 right remains active and untouched
        still_ch03 = wb.authority.active_agent_right("CH-03")
        assert still_ch03 is not None and still_ch03.number == r_ch03.number
        assert (await wb.sim.drivers["CH-01"].read()).setpoints["air.temperature"] == pytest.approx(
            22.8
        )

        # 4. Cross-chamber right misuse (CH-01 right number submitted against CH-03) is refused
        with pytest.raises(Denied) as wrong_chamber:
            await wb.authority.submit_agent_setpoint(
                right_number=r_ch01_v2.number,
                driver=wb.sim.drivers["CH-03"],
                target=SetpointTarget(
                    variable="air.temperature", value=21.8, reason="cross-chamber misuse"
                ),
                actor=Actor(kind="model", id="controller"),
            )
        assert wrong_chamber.value.reason == "right_unknown"
    finally:
        await wb.stop()


async def test_model_actions_cancelled_error_settles_unknown_via_ledger_adapter(
    tmp_path, monkeypatch
):
    """CancelledError during apply_setpoint or undo settles model_actions to UNKNOWN via .ledger."""
    wb = await _start_workbench(
        tmp_path, name="r2-cancel", port=0, fast_forward=60.0, seed_demo_actions=False
    )
    try:
        bob = wb.accounts["bob"]
        assert bob.project_id
        driver = wb.sim.drivers["CH-03"]
        model_actor = Actor(kind="model", id="controller")
        bob_actor = Actor(kind="operator", id="bob", reauth_at=wb.sim.clock.now(), role="user")

        right = wb.authority.grant_agent_right(
            driver=driver,
            project_id=bob.project_id,
            agent_role="controller",
            run_id="run-cancel-test",
            delegation=wb.delegations[(bob.project_id, "CH-03")],
            expires_at=wb.sim.clock.now() + 3600.0,
            role_holds_chamber_right=True,
            actor=model_actor,
        )

        # First perform one normal confirmed action so we can also test undo_action CancelledError
        ok_res = await wb.runtime.model_actions.execute_agent_setpoint(
            authority=wb.authority,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(
                variable="air.temperature", value=21.5, reason="baseline before cancel"
            ),
            actor=model_actor,
            task_id="task-ok",
            run_id="run-cancel-test",
            team_spec=wb.sim.team_spec.spec_id,
        )
        assert ok_res.action.state is ModelActionState.APPLIED

        # 1. CancelledError during execute_agent_setpoint -> settles UNKNOWN, no pending rows
        real_apply = driver.apply_setpoint

        async def _cancel_apply(_target):
            raise asyncio.CancelledError("simulated cancel during apply_setpoint")

        monkeypatch.setattr(driver, "apply_setpoint", _cancel_apply)
        with pytest.raises(asyncio.CancelledError):
            await wb.runtime.model_actions.execute_agent_setpoint(
                authority=wb.authority,
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(
                    variable="air.temperature", value=21.8, reason="cancelled apply"
                ),
                actor=model_actor,
                task_id="task-cancel-apply",
                run_id="run-cancel-test",
                team_spec=wb.sim.team_spec.spec_id,
            )

        assert wb.runtime.model_actions.pending_actions() == []
        ch03_actions = [
            a
            for a in wb.runtime.model_actions.list_for_project(bob.project_id)
            if a.device_id == "CH-03"
        ]
        cancelled_action = next(a for a in ch03_actions if a.task_id == "task-cancel-apply")
        assert cancelled_action.state is ModelActionState.UNKNOWN
        ctrl_row = wb.authority.ledger.agent_write(cancelled_action.control_request_id)
        assert ctrl_row is not None and ctrl_row.state is ActionState.UNKNOWN

        # Clear unsettled unknown on CH-03 so undo_action can proceed to driver.apply_setpoint
        wb.authority.settle_unknown_agent_writes("CH-03", bob_actor, note="cleared for undo test")

        # 2. CancelledError during undo_action -> settles undo row to UNKNOWN, no pending rows
        with pytest.raises(asyncio.CancelledError):
            await wb.runtime.model_actions.undo_action(
                action_id=ok_res.action.action_id,
                authority=wb.authority,
                driver=driver,
                actor=bob_actor,
                reason="cancelled undo",
            )

        assert wb.runtime.model_actions.pending_actions() == []
        all_actions = [
            a
            for a in wb.runtime.model_actions.list_for_project(bob.project_id)
            if a.device_id == "CH-03"
        ]
        undo_rows = [a for a in all_actions if a.reverts_action_id == ok_res.action.action_id]
        assert len(undo_rows) == 1
        assert undo_rows[0].state is ModelActionState.UNKNOWN
        monkeypatch.setattr(driver, "apply_setpoint", real_apply)
    finally:
        await wb.stop()


async def test_reused_data_dir_preserves_existing_accounts_and_projects(tmp_path):
    data_dir = tmp_path / "persistent"
    cfg = SixChamberWorkbenchConfig(
        data_dir=data_dir,
        port=0,
        fast_forward=60.0,
        assignment=ASSIGNMENT_TWO_PLUS_FOUR,
        scrypt_n=FAST_SCRYPT,
    )
    wb1 = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    alice_pid = wb1.accounts["alice"].project_id
    bob_pid = wb1.accounts["bob"].project_id
    assert alice_pid and bob_pid

    # Advance > CLOCK_TOLERANCE_SECONDS (300s) and renew autonomy so clock rollback would revoke it
    await wb1.smoke_run(10)
    t_after_run1 = wb1.sim.clock.now()
    alice_actor = Actor(kind="operator", id="alice", reauth_at=t_after_run1, role="user")
    bob_actor = Actor(kind="operator", id="bob", reauth_at=t_after_run1, role="user")
    wb1.runtime.workflow.autonomy.switch(alice_pid, alice_actor, days=14)
    wb1.runtime.workflow.autonomy.switch(bob_pid, bob_actor, days=14)
    assert len(wb1.runtime.model_actions.list_for_project(alice_pid)) == 2
    assert len(wb1.runtime.model_actions.list_for_project(bob_pid)) == 2
    # Persist an operator Harness/TeamSpec switch for Alice to verify reopen preserves it
    wb1.router.harness_store.update(
        alice_pid,
        alice_actor,
        team_spec="steward-per-chamber",
        harness="scripted",
        authority_level="L1",
    )
    await wb1.stop()
    assert (data_dir / SIM_CLOCK_FILE).is_file()

    # Reopen same data_dir: restores FakeClock, keeps L2 autonomy active, recovers stages
    wb2 = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    try:
        assert wb2.accounts["alice"].reused_existing is True
        assert wb2.accounts["bob"].reused_existing is True
        assert wb2.accounts["alice"].project_id == alice_pid
        assert wb2.accounts["bob"].project_id == bob_pid
        assert "<existing password in reused data-dir>" in wb2.format_banner()
        assert wb2.sim.clock.now() >= t_after_run1
        # Demo L2 actions are seeded ONLY on fresh init, never duplicated on reopen
        assert len(wb2.runtime.model_actions.list_for_project(alice_pid)) == 2
        assert len(wb2.runtime.model_actions.list_for_project(bob_pid)) == 2
        # Operator-saved Harness/TeamSpec is preserved for Alice; Bob retains initial config
        alice_h = wb2.router.harness_store.get(alice_pid)
        bob_h = wb2.router.harness_store.get(bob_pid)
        assert (alice_h.team_spec, alice_h.harness, alice_h.authority_level) == (
            "steward-per-chamber",
            "scripted",
            "L1",
        )
        assert (bob_h.team_spec, bob_h.harness, bob_h.authority_level) == (
            "research-8",
            "builtin",
            "L2",
        )

        autonomy2 = wb2.runtime.workflow.autonomy
        assert autonomy2.status(alice_pid).state == "on"
        assert autonomy2.status(alice_pid).end_reason is None
        assert autonomy2.status(bob_pid).state == "on"
        assert autonomy2.status(bob_pid).end_reason is None
        assert autonomy2.sim_level(alice_pid) is AuthorityLevel.L2
        assert autonomy2.sim_level(bob_pid) is AuthorityLevel.L2

        summary2 = await wb2.smoke_run(2)
        t_after_run2 = wb2.sim.clock.now()
        assert t_after_run2 > t_after_run1
        assert autonomy2.is_on(alice_pid) is True
        assert autonomy2.is_on(bob_pid) is True
        assert summary2["users"]["alice"]["sim_authority_level"] == "L2"
        assert summary2["users"]["bob"]["sim_authority_level"] == "L2"
        for cid in DEFAULT_CHAMBER_IDS:
            assert summary2["chambers"][cid]["stage_state"] == "running"
            samples = wb2.runtime.archive.samples(summary2["chambers"][cid]["experiment_id"])
            assert samples[-1].received_at >= t_after_run1
    finally:
        await wb2.stop()

    # Crash fallback: deleting sim_clock.json still recovers clock from SQLite timestamps
    (data_dir / SIM_CLOCK_FILE).unlink()
    wb3 = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    try:
        assert wb3.sim.clock.now() >= t_after_run2
        assert wb3.runtime.workflow.autonomy.is_on(alice_pid) is True
        assert wb3.runtime.workflow.autonomy.is_on(bob_pid) is True
        assert wb3.runtime.workflow.autonomy.sim_level(alice_pid) is AuthorityLevel.L2
        assert wb3.runtime.workflow.autonomy.sim_level(bob_pid) is AuthorityLevel.L2
    finally:
        await wb3.stop()


async def test_launcher_shutdown_guards_stop_auto_failure_and_closed_loop(tmp_path, monkeypatch):
    """stop_auto exceptions never skip workbench.stop(), and closed loop in handle_exit is safe."""
    spec = importlib.util.spec_from_file_location("dev_workbench_6chamber", LAUNCHER_SCRIPT)
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)

    captured_wb: list[SixChamberWorkbench] = []
    real_build = launcher.build_workbench

    async def _capturing_build(*args, **kwargs):
        wb = await real_build(*args, **kwargs)
        captured_wb.append(wb)
        return wb

    async def _failing_stop_auto(_runtime):
        raise RuntimeError("injected stop_auto failure")

    monkeypatch.setattr(launcher, "build_workbench", _capturing_build)
    monkeypatch.setattr(launcher, "stop_auto", _failing_stop_auto)

    cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "stop-guard", port=0, fast_forward=60.0, scrypt_n=FAST_SCRYPT
    )
    summary = await launcher.run_smoke(cfg, ticks=1, emit_json=True)
    assert summary["ticks_executed"] == 1
    assert len(captured_wb) == 1
    wb = captured_wb[0]
    assert wb.runtime.stopped is True
    for db in wb.runtime.databases:
        with pytest.raises(sqlite3.ProgrammingError):
            db.query("SELECT 1")

    # Closed event loop in _GracefulServer.handle_exit does not raise RuntimeError
    import uvicorn

    async def _noop_app(_scope, _receive, _send):
        return None

    called: list[str] = []
    server = launcher._make_graceful_server(
        uvicorn.Config(_noop_app, host="127.0.0.1", port=0),
        on_stop=lambda: called.append("stopped"),
    )
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    server.stop_loop = closed_loop
    server.handle_exit(signal.SIGINT, None)
    assert server.should_exit is True
    assert called == []


def test_config_validation_rejects_invalid_inputs(tmp_path):
    with pytest.raises(ValueError, match="port"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", port=80)
    with pytest.raises(ValueError, match="fast_forward"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", fast_forward=0)
    with pytest.raises(ValueError, match="unsupported assignment mode"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", assignment="3+3")
    with pytest.raises(ValueError, match="unsupported harness"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", harness="unknown-harness")
    with pytest.raises(ValueError, match="user_a_secret"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", user_a_secret="short")
    with pytest.raises(ValueError, match="unknown fault chambers"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", fault_chambers=("CH-99",))


# --- 5. Clean shutdown: zero unclosed SQLite connections or leaked file descriptors --------------


async def test_clean_shutdown_closes_all_databases_bridges_and_file_descriptors(tmp_path):
    gc.collect()
    baseline_fds = _open_fd_count()

    wb = await _start_workbench(tmp_path, name="clean", port=0, fast_forward=60.0)
    databases = tuple(wb.runtime.databases)
    stores = tuple(cell.bridge.store for cell in wb.runtime.cells.values())
    assert len(databases) == 11  # 6 per-device control DBs + 5 shared DBs
    assert len(stores) == 6

    await wb.smoke_run(3)
    await stop_auto(wb.runtime)
    await wb.stop()
    # Second stop() is a safe idempotent no-op
    await wb.stop()

    assert wb.runtime.stopped is True
    for db in databases:
        with pytest.raises(sqlite3.ProgrammingError):
            db.query("SELECT 1")
    for store in stores:
        with pytest.raises(sqlite3.ProgrammingError):
            store.db.execute("SELECT 1")
    for cell in wb.runtime.cells.values():
        assert cell.bridge.task is None or cell.bridge.task.done()

    del wb, databases, stores
    gc.collect()
    after_fds = _open_fd_count()
    if baseline_fds is not None and after_fds is not None:
        assert after_fds <= baseline_fds, (
            f"file descriptor leak detected: baseline={baseline_fds}, after_stop={after_fds}"
        )


# --- 6. CLI --smoke-ticks & --check-only subprocess end-to-end verification ----------------------


def test_cli_smoke_ticks_and_check_only_end_to_end(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    # --smoke-ticks with --preassign-2-4, --faults and --json
    done = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--data-dir",
            str(tmp_path / "cli-smoke"),
            "--preassign-2-4",
            "--fast-forward",
            "120",
            "--faults",
            "--harness",
            "scripted",
            "--team-spec",
            "research-8",
            "--seed",
            "42",
            "--smoke-ticks",
            "4",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout)
    assert payload["assignment_mode"] == ASSIGNMENT_TWO_PLUS_FOUR
    assert payload["free_chambers"] == []
    assert payload["device_cell_count"] == 6
    assert payload["ticks_executed"] == 4
    assert payload["elapsed_sim_seconds"] == pytest.approx(480.0)
    assert payload["harness"] == "scripted"
    assert payload["team_spec"]["id"].startswith("research-8")
    assert payload["faults_enabled"] is True
    assert payload["users"]["alice"]["chambers"] == list(DEFAULT_USER_A_CHAMBERS)
    assert payload["users"]["bob"]["chambers"] == list(DEFAULT_USER_B_CHAMBERS)
    assert payload["users"]["alice"]["sim_authority_level"] == "L2"
    assert payload["users"]["bob"]["sim_authority_level"] == "L2"
    assert "fault-ch-02-temp-stuck" in payload["chambers"]["CH-02"]["active_faults"]
    assert "fault-ch-05-link-drop" in payload["chambers"]["CH-05"]["active_faults"]

    # --check-only text mode with --assignment 2+4 and default temp dir
    check = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--assignment",
            "2+4",
            "--team-spec",
            "classic-5",
            "--check-only",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert check.returncode == 0, check.stderr
    assert "DiAGRI Local 6-Chamber (2+4) Simulated Multi-Bot Workbench" in check.stdout
    assert "6-Chamber Smoke Summary" in check.stdout
    assert "CH-01" in check.stdout and "CH-06" in check.stdout
    assert "alice" in check.stdout and "bob" in check.stdout

    # Invalid negative --smoke-ticks exits with status 2
    bad = subprocess.run(
        [sys.executable, str(LAUNCHER_SCRIPT), "--smoke-ticks", "-1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad.returncode == 2


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_cli_live_http_and_signal_clean_shutdown(tmp_path, stop_signal):
    """Live HTTP server enforces isolation and exits cleanly on SIGINT and SIGTERM."""
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    data_dir = tmp_path / f"live-{stop_signal.name.lower()}"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--data-dir",
            str(data_dir),
            "--preassign-2-4",
            "--fast-forward",
            "60",
            "--faults",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    output_lines: list[str] = []
    port: int | None = None
    secrets_by_user: dict[str, str] = {}
    projects_by_user: dict[str, str] = {}
    current_user: str | None = None
    started = False

    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            events = selector.select(timeout=min(0.25, remaining))
            if not events:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue
            stripped = line.rstrip()
            output_lines.append(stripped)
            port_match = re.search(r"http://localhost:(\d+)/workbench", stripped)
            if port_match:
                port = int(port_match.group(1))
            user_match = re.search(r"-\s+(alice|bob)\s+\|.*project=(\S+)", stripped)
            if user_match:
                current_user = user_match.group(1)
                projects_by_user[current_user] = user_match.group(2)
            pw_match = re.search(r"password\s*:\s*(\S+)", stripped)
            if pw_match and current_user is not None:
                secrets_by_user[current_user] = pw_match.group(1)
            if "Application startup complete" in stripped:
                started = True
                break

        log_dump = "\n".join(output_lines)
        assert started and port is not None, f"server failed to start:\n{log_dump}"
        assert set(secrets_by_user) == {"alice", "bob"}, log_dump
        assert set(projects_by_user) == {"alice", "bob"}, log_dump

        base_url = f"http://localhost:{port}"
        headers = {"origin": base_url, "x-growbridge-ui": "1"}
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            page = client.get("/workbench")
            assert page.status_code == 200
            login = client.post(
                "/wb/login",
                json={"name": "alice", "secret": secrets_by_user["alice"]},
                headers=headers,
            )
            assert login.status_code == 200, login.text
            agents = client.get(f"/wb/projects/{projects_by_user['alice']}/agents")
            assert agents.status_code == 200, agents.text
            assert sorted(c["device_id"] for c in agents.json()["chambers"]) == list(
                DEFAULT_USER_A_CHAMBERS
            )
            harness_resp = client.get(f"/wb/projects/{projects_by_user['alice']}/harness")
            assert harness_resp.status_code == 200, harness_resp.text
            h_body = harness_resp.json()
            assert h_body["current"]["team_spec"] == "research-8"
            assert h_body["current"]["harness"] == "builtin"
            assert h_body["current"]["authority_level"] == "L2"
            assert h_body["available_authority_levels"] == ["L0", "L1", "L2"]
            assert "L3" not in h_body["available_authority_levels"]
            ma_resp = client.get(f"/wb/projects/{projects_by_user['alice']}/model-actions")
            assert ma_resp.status_code == 200, ma_resp.text
            ma_body = ma_resp.json()
            assert len(ma_body["actions"]) == 2
            assert all(c["simulated"] is True for c in ma_body["chambers"])
            cross = client.get(f"/wb/projects/{projects_by_user['bob']}/agents")
            assert cross.status_code == 409
            assert cross.json()["detail"]["reason"] == "record_not_found"

        proc.send_signal(stop_signal)
        rc = proc.wait(timeout=10.0)
        rest = proc.stdout.read()
        assert rc == 0, f"expected clean exit 0 on {stop_signal.name}, got {rc}\n{rest}"
        assert "Application shutdown complete" in rest, rest
        # Databases were closed cleanly without corruption or lingering locks
        with sqlite3.connect(data_dir / "workflow.sqlite3") as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        selector.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()


# --- 7. Governance & Harness E2E HTTP regression (PR #260 x PR #261 wiring) ----------------------


async def test_governance_and_harness_routes_e2e_undo_takeover_handback_switch_and_isolation(
    tmp_path,
):
    """End-to-end HTTP browser flow for Harness switching, seeded L2 audit actions, one-click
    operator undo, atomic chamber takeover/handback, and strict Alice(2)/Bob(4) isolation."""
    wb = await _start_workbench(tmp_path, name="gov-e2e", port=0, fast_forward=60.0)
    try:
        alice = wb.accounts["alice"]
        bob = wb.accounts["bob"]
        assert alice.project_id and bob.project_id

        transport = httpx.ASGITransport(app=wb.app)
        base_url = wb.base_url
        headers = {"origin": base_url, "x-growbridge-ui": "1"}

        async with (
            httpx.AsyncClient(transport=transport, base_url=base_url) as alice_client,
            httpx.AsyncClient(transport=transport, base_url=base_url) as bob_client,
        ):
            r_a = await alice_client.post(
                "/wb/login",
                json={"name": alice.username, "secret": alice.secret},
                headers=headers,
            )
            assert r_a.status_code == 200, r_a.text
            r_b = await bob_client.post(
                "/wb/login",
                json={"name": bob.username, "secret": bob.secret},
                headers=headers,
            )
            assert r_b.status_code == 200, r_b.text

            # 1. Both Alice and Bob see research-8 / builtin / L2 and L0..L2 (never L3) on /harness
            for client, pid, expected_chambers in (
                (alice_client, alice.project_id, DEFAULT_USER_A_CHAMBERS),
                (bob_client, bob.project_id, DEFAULT_USER_B_CHAMBERS),
            ):
                h_resp = await client.get(f"/wb/projects/{pid}/harness")
                assert h_resp.status_code == 200, h_resp.text
                h_body = h_resp.json()
                assert h_body["current"]["team_spec"] == "research-8"
                assert h_body["current"]["harness"] == "builtin"
                assert h_body["current"]["mode"] == "concurrent_lanes"
                assert h_body["current"]["authority_level"] == "L2"
                assert h_body["current"]["autonomy_enabled"] is True
                assert h_body["current"]["autonomy_switch_on"] is True
                assert h_body["can_switch"] is True
                assert h_body["available_authority_levels"] == ["L0", "L1", "L2"]
                assert "L3" not in h_body["available_authority_levels"]

                # /agents mirrors research-8, L2, and active controller right
                ag_resp = await client.get(f"/wb/projects/{pid}/agents")
                assert ag_resp.status_code == 200, ag_resp.text
                ag_body = ag_resp.json()
                assert ag_body["team_spec"] == "research-8"
                assert ag_body["harness"]["name"] == "builtin"
                assert ag_body["harness"]["autonomy_level"] == "L2"
                assert ag_body["harness"]["switchable"] is True
                roles = {card["role"]: card for card in ag_body["agents"]}
                assert roles["controller"]["enabled"] is True
                assert roles["controller"]["holds_chamber_right"] is True
                assert roles["controller"]["has_agent_write_right"] is True
                assert roles["controller"]["pending"]["out_of_scope_actions"] == 1
                assert sorted(c["device_id"] for c in ag_body["chambers"]) == list(
                    expected_chambers
                )

            # 2. /model-actions returns simulated:true chambers and initial seeded L2 records
            alice_ma_resp = await alice_client.get(f"/wb/projects/{alice.project_id}/model-actions")
            assert alice_ma_resp.status_code == 200, alice_ma_resp.text
            alice_ma = alice_ma_resp.json()
            assert alice_ma["can_write"] is True
            assert alice_ma["unreviewed_out_of_scope_count"] == 1
            assert alice_ma["out_of_scope_paused"] is False
            alice_gov = {c["device_id"]: c for c in alice_ma["chambers"]}
            assert set(alice_gov) == set(DEFAULT_USER_A_CHAMBERS)
            for cid in DEFAULT_USER_A_CHAMBERS:
                assert alice_gov[cid]["simulated"] is True
                assert alice_gov[cid]["has_driver"] is True
                assert alice_gov[cid]["can_takeover"] is True
                assert alice_gov[cid]["taken_over"] is False
            ch01_active_rights = alice_gov["CH-01"]["active_agent_rights"]
            assert len(ch01_active_rights) == 1

            assert len(alice_ma["actions"]) == 2
            alice_by_var = {a["target_key"]: a for a in alice_ma["actions"]}
            assert set(alice_by_var) == {"air.temperature", "air.co2"}
            alice_temp = alice_by_var["air.temperature"]
            alice_co2 = alice_by_var["air.co2"]
            assert alice_temp["device_id"] == "CH-01"
            assert alice_temp["out_of_scope"] is False
            assert alice_temp["can_undo"] is True
            assert alice_co2["device_id"] == "CH-01"
            assert alice_co2["out_of_scope"] is True
            assert alice_co2["review_state"] == "pending_review"
            assert alice_co2["within_undo_window"] is True
            assert alice_co2["can_undo"] is True
            assert alice_co2["can_review"] is True

            bob_ma_resp = await bob_client.get(f"/wb/projects/{bob.project_id}/model-actions")
            assert bob_ma_resp.status_code == 200, bob_ma_resp.text
            bob_ma = bob_ma_resp.json()
            assert bob_ma["unreviewed_out_of_scope_count"] == 1
            bob_gov = {c["device_id"]: c for c in bob_ma["chambers"]}
            assert set(bob_gov) == set(DEFAULT_USER_B_CHAMBERS)
            for cid in DEFAULT_USER_B_CHAMBERS:
                assert bob_gov[cid]["simulated"] is True
                assert bob_gov[cid]["has_driver"] is True
                assert bob_gov[cid]["can_takeover"] is True
                assert bob_gov[cid]["taken_over"] is False
            assert len(bob_gov["CH-03"]["active_agent_rights"]) == 1
            assert len(bob_ma["actions"]) == 2
            bob_by_var = {a["target_key"]: a for a in bob_ma["actions"]}
            assert set(bob_by_var) == {"air.temperature", "air.co2"}

            # 3. One-click operator undo on Alice's out-of-scope CO2 action appends operator-signed
            #    undo row, marks original reverted, restores CH-01 setpoint, and clears review count
            undo_resp = await alice_client.post(
                f"/wb/projects/{alice.project_id}/model-actions/{alice_co2['action_id']}/undo",
                json={"reason": "revert demo CO2 enrichment"},
                headers=headers,
            )
            assert undo_resp.status_code == 200, undo_resp.text
            undo_body = undo_resp.json()
            assert undo_body["original_action"]["review_state"] == "reverted"
            assert (
                undo_body["original_action"]["reverted_by_action_id"]
                == undo_body["undo_action"]["action_id"]
            )
            assert undo_body["undo_action"]["kind"] == "undo"
            assert undo_body["undo_action"]["signed_by_operator"] == "alice"
            assert undo_body["undo_action"]["reverts_action_id"] == alice_co2["action_id"]
            assert undo_body["undo_action"]["applied_value"] == pytest.approx(800.0)
            assert undo_body["unreviewed_out_of_scope_count"] == 0
            assert (await wb.sim.drivers["CH-01"].read()).setpoints["air.co2"] == pytest.approx(
                800.0
            )
            after_undo = (
                await alice_client.get(f"/wb/projects/{alice.project_id}/model-actions")
            ).json()
            assert len(after_undo["actions"]) == 3
            assert after_undo["unreviewed_out_of_scope_count"] == 0

            # Bob independently reviews his out-of-scope CO2 edit and undoes his temperature edit
            bob_rev = await bob_client.post(
                f"/wb/projects/{bob.project_id}/model-actions/{bob_by_var['air.co2']['action_id']}/review",
                json={"decision": "approve", "note": "CO2 boost acceptable"},
                headers=headers,
            )
            assert bob_rev.status_code == 200, bob_rev.text
            assert bob_rev.json()["unreviewed_out_of_scope_count"] == 0

            bob_undo = await bob_client.post(
                f"/wb/projects/{bob.project_id}/model-actions/{bob_by_var['air.temperature']['action_id']}/undo",
                json={"reason": "restore CH-03 baseline temp"},
                headers=headers,
            )
            assert bob_undo.status_code == 200, bob_undo.text
            assert bob_undo.json()["undo_action"]["signed_by_operator"] == "bob"
            assert (await wb.sim.drivers["CH-03"].read()).setpoints[
                "air.temperature"
            ] == pytest.approx(21.0)

            # 4. Atomic human takeover on Alice's CH-01 revokes active AI write right & locks out AI
            tk_resp = await alice_client.post(
                f"/wb/projects/{alice.project_id}/chambers/CH-01/takeover",
                json={"reason": "manual inspection"},
                headers=headers,
            )
            assert tk_resp.status_code == 200, tk_resp.text
            tk_body = tk_resp.json()
            assert tk_body["taken_over"] is True
            assert tk_body["revoked_agent_rights"] == ch01_active_rights
            assert wb.authority.active_agent_right("CH-01") is None
            assert wb.authority.is_taken_over("CH-01") is True
            with pytest.raises(Denied) as locked_out:
                wb.authority.grant_agent_right(
                    driver=wb.sim.drivers["CH-01"],
                    project_id=alice.project_id,
                    agent_role="controller",
                    run_id="run-blocked-by-takeover",
                    delegation=wb.delegations[(alice.project_id, "CH-01")],
                    expires_at=wb.sim.clock.now() + 3600.0,
                    role_holds_chamber_right=True,
                    actor=Actor(kind="model", id="controller"),
                )
            assert locked_out.value.reason == "hand_taken"
            # Bob's CH-03 write right remains active and untouched
            assert wb.authority.active_agent_right("CH-03") is not None
            assert wb.authority.is_taken_over("CH-03") is False

            # 5. Explicit human handback clears CH-01 takeover state
            hb_resp = await alice_client.post(
                f"/wb/projects/{alice.project_id}/chambers/CH-01/handback",
                json={},
                headers=headers,
            )
            assert hb_resp.status_code == 200, hb_resp.text
            assert hb_resp.json()["taken_over"] is False
            assert wb.authority.is_taken_over("CH-01") is False

            # 6. Harness / TeamSpec / Authority switching on Alice's project (L3 always refused)
            for team_spec, harness, level, expected_mode in (
                ("steward-per-chamber", "scripted", "L1", "concurrent_lanes"),
                ("classic-5", "claude-agent-sdk", "L0", "single_queue"),
                ("research-8", "builtin", "L2", "concurrent_lanes"),
            ):
                sw = await alice_client.post(
                    f"/wb/projects/{alice.project_id}/harness",
                    json={
                        "team_spec": team_spec,
                        "harness": harness,
                        "authority_level": level,
                    },
                    headers=headers,
                )
                assert sw.status_code == 200, sw.text
                cur = sw.json()["current"]
                assert (cur["team_spec"], cur["harness"], cur["authority_level"], cur["mode"]) == (
                    team_spec,
                    harness,
                    level,
                    expected_mode,
                )
                assert sw.json()["available_authority_levels"] == ["L0", "L1", "L2"]

            l3_refused = await alice_client.post(
                f"/wb/projects/{alice.project_id}/harness",
                json={"authority_level": "L3"},
                headers=headers,
            )
            assert l3_refused.status_code == 403
            assert l3_refused.json()["detail"]["code"] == "model_role"

            # Bob's Harness config remained untouched throughout Alice's switches
            bob_h = (await bob_client.get(f"/wb/projects/{bob.project_id}/harness")).json()
            assert (
                bob_h["current"]["team_spec"],
                bob_h["current"]["harness"],
                bob_h["current"]["authority_level"],
            ) == ("research-8", "builtin", "L2")

            # 7. Strict cross-user isolation: Alice cannot read or mutate Bob's project or chambers
            bob_any_action = bob_by_var["air.co2"]["action_id"]
            cross_checks = [
                await alice_client.get(f"/wb/projects/{bob.project_id}/harness"),
                await alice_client.post(
                    f"/wb/projects/{bob.project_id}/harness",
                    json={"harness": "scripted"},
                    headers=headers,
                ),
                await alice_client.get(f"/wb/projects/{bob.project_id}/model-actions"),
                await alice_client.post(
                    f"/wb/projects/{bob.project_id}/model-actions/{bob_any_action}/undo",
                    json={"reason": "cross-user undo"},
                    headers=headers,
                ),
                await alice_client.post(
                    f"/wb/projects/{alice.project_id}/model-actions/{bob_any_action}/undo",
                    json={"reason": "cross-project action id"},
                    headers=headers,
                ),
                await alice_client.post(
                    f"/wb/projects/{bob.project_id}/model-actions/{bob_any_action}/review",
                    json={"decision": "veto"},
                    headers=headers,
                ),
                await alice_client.post(
                    f"/wb/projects/{bob.project_id}/chambers/CH-03/takeover",
                    json={},
                    headers=headers,
                ),
                await alice_client.post(
                    f"/wb/projects/{alice.project_id}/chambers/CH-03/takeover",
                    json={},
                    headers=headers,
                ),
                await alice_client.post(
                    f"/wb/projects/{alice.project_id}/chambers/CH-03/handback",
                    json={},
                    headers=headers,
                ),
            ]
            for resp in cross_checks:
                assert resp.status_code in (403, 404, 409), (resp.status_code, resp.text)
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


async def test_initial_harness_config_respects_startup_options(tmp_path):
    """Startup --team-spec and --harness options seed /wb/projects/{id}/harness accurately."""
    wb = await _start_workbench(
        tmp_path,
        name="custom-harness",
        harness="scripted",
        team_spec="steward-per-chamber",
        seed_initial_captures=False,
    )
    try:
        alice = wb.accounts["alice"]
        assert alice.project_id
        transport = httpx.ASGITransport(app=wb.app)
        headers = {"origin": wb.base_url, "x-growbridge-ui": "1"}
        async with httpx.AsyncClient(transport=transport, base_url=wb.base_url) as client:
            login = await client.post(
                "/wb/login",
                json={"name": alice.username, "secret": alice.secret},
                headers=headers,
            )
            assert login.status_code == 200
            h_body = (await client.get(f"/wb/projects/{alice.project_id}/harness")).json()
            assert h_body["current"]["team_spec"] == "steward-per-chamber"
            assert h_body["current"]["harness"] == "scripted"
            assert h_body["current"]["authority_level"] == "L2"
            assert h_body["available_authority_levels"] == ["L0", "L1", "L2"]

            ma_body = (await client.get(f"/wb/projects/{alice.project_id}/model-actions")).json()
            assert len(ma_body["actions"]) == 2
            assert all(a["role"] == "steward" for a in ma_body["actions"])
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


# --- 8. Default free-claim mode E2E: dynamic claim, harness, governance, release & handoff -------


async def test_default_free_claim_mode_e2e_dynamic_claim_harness_governance_release_and_isolation(
    tmp_path,
):
    """Default launcher mode starts all 6 simulated chambers free/unlocked and wires dynamic
    claim/release directly into /harness, /model-actions, /agents, L2 setpoints, undo & takeover."""
    cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "free-e2e",
        port=0,
        fast_forward=60.0,
        scrypt_n=FAST_SCRYPT,
    )
    assert cfg.assignment_mode == ASSIGNMENT_FREE
    assert cfg.is_preassigned_two_plus_four is False

    wb = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    try:
        alice = wb.accounts["alice"]
        bob = wb.accounts["bob"]
        assert alice.project_id and bob.project_id and alice.project_id != bob.project_id
        assert alice.chambers == ()
        assert bob.chambers == ()
        assert wb.runtime.device_ids() == DEFAULT_CHAMBER_IDS

        # Startup state: all 6 chambers free, no locks, no assignments, neutral chamber names
        banner = wb.format_banner()
        assert "Free-Claim" in banner
        assert "全部 6 个 chamber 当前空闲" in banner
        assert "--preassign-2-4" in banner
        assert "free to claim" in banner

        initial_summary = wb.summary()
        assert initial_summary["assignment_mode"] == ASSIGNMENT_FREE
        assert initial_summary["free_chambers"] == list(DEFAULT_CHAMBER_IDS)
        assert initial_summary["users"]["alice"]["chambers"] == []
        assert initial_summary["users"]["bob"]["chambers"] == []
        for cid in DEFAULT_CHAMBER_IDS:
            assert wb.authority.assignment_of(cid) is None
            assert initial_summary["chambers"][cid]["owner"] is None
            assert initial_summary["chambers"][cid]["locked"] is False
            assert initial_summary["chambers"][cid]["is_simulated"] is True
            assert "alice" not in wb.settings.device_config(cid).name
            assert "bob" not in wb.settings.device_config(cid).name

        transport = httpx.ASGITransport(app=wb.app)
        base_url = wb.base_url
        headers = {"origin": base_url, "x-growbridge-ui": "1"}

        async with (
            httpx.AsyncClient(transport=transport, base_url=base_url) as alice_client,
            httpx.AsyncClient(transport=transport, base_url=base_url) as bob_client,
        ):
            r_a = await alice_client.post(
                "/wb/login",
                json={"name": alice.username, "secret": alice.secret},
                headers=headers,
            )
            assert r_a.status_code == 200, r_a.text
            r_b = await bob_client.post(
                "/wb/login",
                json={"name": bob.username, "secret": bob.secret},
                headers=headers,
            )
            assert r_b.status_code == 200, r_b.text

            # 1. All 6 greenhouses start free for both users; before claiming, L1/L2 is gated
            gh_alice = (await alice_client.get("/wb/greenhouses")).json()["greenhouses"]
            assert len(gh_alice) == 6
            assert all(row["state"] == "free" for row in gh_alice)
            gh_bob = (await bob_client.get("/wb/greenhouses")).json()["greenhouses"]
            assert all(row["state"] == "free" for row in gh_bob)

            pre_h = (await alice_client.get(f"/wb/projects/{alice.project_id}/harness")).json()
            assert pre_h["current"]["team_spec"] == "research-8"
            assert pre_h["current"]["harness"] == "builtin"
            assert pre_h["available_authority_levels"] == ["L0"]
            pre_ma = (
                await alice_client.get(f"/wb/projects/{alice.project_id}/model-actions")
            ).json()
            assert pre_ma["chambers"] == []
            assert pre_ma["actions"] == []

            # 2. Alice dynamically claims non-contiguous chambers CH-01 (gh-01) & CH-04 (gh-04)
            claim_a = await alice_client.post(
                "/wb/greenhouses/lock",
                json={"greenhouse_ids": ["gh-01", "gh-04"]},
                headers=headers,
            )
            assert claim_a.status_code == 200, claim_a.text
            assert claim_a.json()["locked"] == ["gh-01", "gh-04"]

            assert wb.authority.assignment_of("CH-01").project_id == alice.project_id
            assert wb.authority.assignment_of("CH-04").project_id == alice.project_id
            assert wb.authority.assignment_of("CH-02") is None

            # Immediately after claim: /harness reflects simulated L0/L1/L2 (never L3) & switches
            h_alice = await alice_client.get(f"/wb/projects/{alice.project_id}/harness")
            assert h_alice.status_code == 200, h_alice.text
            h_body = h_alice.json()
            assert h_body["current"]["team_spec"] == "research-8"
            assert h_body["current"]["harness"] == "builtin"
            assert h_body["current"]["authority_level"] == "L2"
            assert h_body["available_authority_levels"] == ["L0", "L1", "L2"]
            assert "L3" not in h_body["available_authority_levels"]

            sw1 = await alice_client.post(
                f"/wb/projects/{alice.project_id}/harness",
                json={"team_spec": "steward-per-chamber", "authority_level": "L1"},
                headers=headers,
            )
            assert sw1.status_code == 200, sw1.text
            assert sw1.json()["current"]["team_spec"] == "steward-per-chamber"
            assert sw1.json()["current"]["authority_level"] == "L1"
            sw2 = await alice_client.post(
                f"/wb/projects/{alice.project_id}/harness",
                json={"team_spec": "research-8", "authority_level": "L2"},
                headers=headers,
            )
            assert sw2.status_code == 200, sw2.text
            assert sw2.json()["current"]["team_spec"] == "research-8"
            assert sw2.json()["current"]["authority_level"] == "L2"
            l3_denied = await alice_client.post(
                f"/wb/projects/{alice.project_id}/harness",
                json={"authority_level": "L3"},
                headers=headers,
            )
            assert l3_denied.status_code == 403
            assert l3_denied.json()["detail"]["code"] == "model_role"

            # Immediately after claim: /model-actions & /agents show CH-01 and CH-04 simulated=True
            ma_alice = (
                await alice_client.get(f"/wb/projects/{alice.project_id}/model-actions")
            ).json()
            gov_a = {c["device_id"]: c for c in ma_alice["chambers"]}
            assert set(gov_a) == {"CH-01", "CH-04"}
            for cid in ("CH-01", "CH-04"):
                assert gov_a[cid]["simulated"] is True
                assert gov_a[cid]["has_driver"] is True
                assert gov_a[cid]["can_takeover"] is True
                assert gov_a[cid]["taken_over"] is False

            ag_alice = (await alice_client.get(f"/wb/projects/{alice.project_id}/agents")).json()
            assert sorted(c["device_id"] for c in ag_alice["chambers"]) == ["CH-01", "CH-04"]

            # 3. Dynamic L2 setpoint write, HTTP undo, takeover & handback on claimed CH-04
            model_actor = Actor(kind="model", id="controller")
            ch04_delegation = wb.delegations[(alice.project_id, "CH-04")]
            assert ch04_delegation.authority_level is AuthorityLevel.L2
            right_a_ch04 = wb.authority.grant_agent_right(
                driver=wb.sim.drivers["CH-04"],
                project_id=alice.project_id,
                agent_role="controller",
                run_id="run-free-alice-ch04",
                delegation=ch04_delegation,
                expires_at=wb.sim.clock.now() + 3600.0,
                role_holds_chamber_right=True,
                actor=model_actor,
            )
            res_a = await wb.runtime.model_actions.execute_agent_setpoint(
                authority=wb.authority,
                right_number=right_a_ch04.number,
                driver=wb.sim.drivers["CH-04"],
                target=SetpointTarget(
                    variable="air.temperature", value=23.2, reason="dynamic CH-04 trim"
                ),
                actor=model_actor,
                task_id="task-free-ch04",
                run_id="run-free-alice-ch04",
                team_spec=wb.sim.team_spec.spec_id,
            )
            assert res_a.action.state is ModelActionState.APPLIED
            assert (await wb.sim.drivers["CH-04"].read()).setpoints[
                "air.temperature"
            ] == pytest.approx(23.2)

            undo_a = await alice_client.post(
                f"/wb/projects/{alice.project_id}/model-actions/{res_a.action.action_id}/undo",
                json={"reason": "restore CH-04 baseline"},
                headers=headers,
            )
            assert undo_a.status_code == 200, undo_a.text
            assert (await wb.sim.drivers["CH-04"].read()).setpoints[
                "air.temperature"
            ] == pytest.approx(22.5)

            tk_a = await alice_client.post(
                f"/wb/projects/{alice.project_id}/chambers/CH-04/takeover",
                json={"reason": "alice check"},
                headers=headers,
            )
            assert tk_a.status_code == 200, tk_a.text
            assert tk_a.json()["taken_over"] is True
            assert tk_a.json()["revoked_agent_rights"] == [right_a_ch04.number]
            assert wb.authority.active_agent_right("CH-04") is None

            hb_a = await alice_client.post(
                f"/wb/projects/{alice.project_id}/chambers/CH-04/handback",
                json={},
                headers=headers,
            )
            assert hb_a.status_code == 200, hb_a.text
            assert hb_a.json()["taken_over"] is False

            # 4. Bob cannot steal/release/operate Alice's chambers; Bob claims the remaining 4
            steal_single = await bob_client.post(
                "/wb/greenhouses/lock",
                json={"greenhouse_ids": ["gh-01"]},
                headers=headers,
            )
            assert steal_single.status_code == 409
            assert steal_single.json()["detail"]["reason"] == "greenhouses_taken"

            steal_mixed = await bob_client.post(
                "/wb/greenhouses/lock",
                json={"greenhouse_ids": ["gh-01", "gh-02"]},
                headers=headers,
            )
            assert steal_mixed.status_code == 409
            assert steal_mixed.json()["detail"]["reason"] == "greenhouses_taken"

            bob_rel_alice = await bob_client.post(
                "/wb/greenhouses/gh-01/release",
                json={"plants_removed": True},
                headers=headers,
            )
            assert bob_rel_alice.status_code == 403
            assert bob_rel_alice.json()["detail"]["reason"] == "greenhouse_not_held"

            bob_tk_alice = await bob_client.post(
                f"/wb/projects/{bob.project_id}/chambers/CH-01/takeover",
                json={},
                headers=headers,
            )
            assert bob_tk_alice.status_code == 403
            assert bob_tk_alice.json()["detail"]["reason"] == "local_greenhouse_not_held"

            claim_b = await bob_client.post(
                "/wb/greenhouses/lock",
                json={"greenhouse_ids": ["gh-02", "gh-03", "gh-05", "gh-06"]},
                headers=headers,
            )
            assert claim_b.status_code == 200, claim_b.text

            h_bob = (await bob_client.get(f"/wb/projects/{bob.project_id}/harness")).json()
            assert h_bob["available_authority_levels"] == ["L0", "L1", "L2"]
            ma_bob = (await bob_client.get(f"/wb/projects/{bob.project_id}/model-actions")).json()
            assert {c["device_id"] for c in ma_bob["chambers"]} == {
                "CH-02",
                "CH-03",
                "CH-05",
                "CH-06",
            }
            assert all(c["simulated"] is True and c["can_takeover"] for c in ma_bob["chambers"])
            assert ma_bob["actions"] == []

            # 5. Alice releases CH-04 (with an active AI right -> auto-revoked) -> Bob claims CH-04
            right_a_before_release = wb.authority.grant_agent_right(
                driver=wb.sim.drivers["CH-04"],
                project_id=alice.project_id,
                agent_role="controller",
                run_id="run-alice-before-release",
                delegation=wb.delegations[(alice.project_id, "CH-04")],
                expires_at=wb.sim.clock.now() + 3600.0,
                role_holds_chamber_right=True,
                actor=model_actor,
            )
            assert wb.authority.active_agent_right("CH-04").number == right_a_before_release.number

            rel_unconfirmed = await alice_client.post(
                "/wb/greenhouses/gh-04/release",
                json={"plants_removed": False},
                headers=headers,
            )
            assert rel_unconfirmed.status_code == 409
            assert rel_unconfirmed.json()["detail"]["reason"] == "plants_not_removed"
            # Failed release did not disturb the active right
            assert wb.authority.active_agent_right("CH-04") is not None

            rel_ok = await alice_client.post(
                "/wb/greenhouses/gh-04/release",
                json={"plants_removed": True},
                headers=headers,
            )
            assert rel_ok.status_code == 200, rel_ok.text
            assert wb.authority.active_agent_right("CH-04") is None
            assert wb.authority.assignment_of("CH-04") is None
            assert (alice.project_id, "CH-04") not in wb.delegations

            # Alice no longer sees or controls CH-04; CH-01 remains hers
            ma_alice_after = (
                await alice_client.get(f"/wb/projects/{alice.project_id}/model-actions")
            ).json()
            assert [c["device_id"] for c in ma_alice_after["chambers"]] == ["CH-01"]
            alice_tk_released = await alice_client.post(
                f"/wb/projects/{alice.project_id}/chambers/CH-04/takeover",
                json={},
                headers=headers,
            )
            assert alice_tk_released.status_code == 403
            assert alice_tk_released.json()["detail"]["reason"] == "local_greenhouse_not_held"

            # Bob claims released CH-04 and operates it with full isolation from Alice
            claim_b_ch04 = await bob_client.post(
                "/wb/greenhouses/lock",
                json={"greenhouse_ids": ["gh-04"]},
                headers=headers,
            )
            assert claim_b_ch04.status_code == 200, claim_b_ch04.text
            assert wb.authority.assignment_of("CH-04").project_id == bob.project_id
            assert (bob.project_id, "CH-04") in wb.delegations

            ma_bob_after = (
                await bob_client.get(f"/wb/projects/{bob.project_id}/model-actions")
            ).json()
            bob_gov_after = {c["device_id"]: c for c in ma_bob_after["chambers"]}
            assert set(bob_gov_after) == {"CH-02", "CH-03", "CH-04", "CH-05", "CH-06"}
            assert bob_gov_after["CH-04"]["simulated"] is True
            assert bob_gov_after["CH-04"]["taken_over"] is False
            assert bob_gov_after["CH-04"]["active_agent_rights"] == []
            assert ma_bob_after["actions"] == []  # zero leakage of Alice's prior CH-04 actions

            right_b_ch04 = wb.authority.grant_agent_right(
                driver=wb.sim.drivers["CH-04"],
                project_id=bob.project_id,
                agent_role="controller",
                run_id="run-bob-ch04",
                delegation=wb.delegations[(bob.project_id, "CH-04")],
                expires_at=wb.sim.clock.now() + 3600.0,
                role_holds_chamber_right=True,
                actor=model_actor,
            )
            res_b = await wb.runtime.model_actions.execute_agent_setpoint(
                authority=wb.authority,
                right_number=right_b_ch04.number,
                driver=wb.sim.drivers["CH-04"],
                target=SetpointTarget(
                    variable="air.temperature", value=21.8, reason="bob CH-04 setpoint"
                ),
                actor=model_actor,
                task_id="task-bob-ch04",
                run_id="run-bob-ch04",
                team_spec=wb.sim.team_spec.spec_id,
            )
            assert res_b.action.state is ModelActionState.APPLIED

            tk_b = await bob_client.post(
                f"/wb/projects/{bob.project_id}/chambers/CH-04/takeover",
                json={"reason": "bob manual check"},
                headers=headers,
            )
            assert tk_b.status_code == 200, tk_b.text
            assert tk_b.json()["taken_over"] is True
            hb_b = await bob_client.post(
                f"/wb/projects/{bob.project_id}/chambers/CH-04/handback",
                json={},
                headers=headers,
            )
            assert hb_b.status_code == 200, hb_b.text
            assert hb_b.json()["taken_over"] is False

            # Live summary reflects Alice=1 (CH-01) and Bob=5 (CH-02..CH-06)
            live_sum = wb.summary()
            assert live_sum["free_chambers"] == []
            assert live_sum["users"]["alice"]["chambers"] == ["CH-01"]
            assert live_sum["users"]["bob"]["chambers"] == [
                "CH-02",
                "CH-03",
                "CH-04",
                "CH-05",
                "CH-06",
            ]
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


async def test_free_mode_reused_data_dir_preserves_dynamic_claims(tmp_path):
    """Reopening a persisted free-claim --data-dir restores dynamically claimed locks."""
    data_dir = tmp_path / "free-persist"
    cfg = SixChamberWorkbenchConfig(
        data_dir=data_dir,
        port=0,
        fast_forward=60.0,
        scrypt_n=FAST_SCRYPT,
    )
    wb1 = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    alice_pid = wb1.accounts["alice"].project_id
    assert alice_pid
    transport = httpx.ASGITransport(app=wb1.app)
    headers = {"origin": wb1.base_url, "x-growbridge-ui": "1"}
    async with httpx.AsyncClient(transport=transport, base_url=wb1.base_url) as client:
        login = await client.post(
            "/wb/login",
            json={"name": "alice", "secret": wb1.accounts["alice"].secret},
            headers=headers,
        )
        assert login.status_code == 200
        lock_resp = await client.post(
            "/wb/greenhouses/lock",
            json={"greenhouse_ids": ["gh-01", "gh-04"]},
            headers=headers,
        )
        assert lock_resp.status_code == 200
    await wb1.stop()

    wb2 = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    try:
        assert wb2.accounts["alice"].chambers == ("CH-01", "CH-04")
        assert wb2.accounts["bob"].chambers == ()
        assert wb2.authority.assignment_of("CH-01").project_id == alice_pid
        assert wb2.authority.assignment_of("CH-04").project_id == alice_pid
        assert wb2.authority.assignment_of("CH-02") is None
        summary = wb2.summary()
        assert summary["free_chambers"] == ["CH-02", "CH-03", "CH-05", "CH-06"]
        assert summary["users"]["alice"]["chambers"] == ["CH-01", "CH-04"]
        assert summary["users"]["bob"]["chambers"] == []
    finally:
        await wb2.stop()


def test_cli_default_free_mode_smoke_and_flag_validation(tmp_path):
    """Default CLI runs in free-claim mode; --preassign-2-4 / --assignment 2+4 toggle 2+4."""
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    # Default (no assignment flag): all 6 chambers free
    free_json = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--data-dir",
            str(tmp_path / "cli-free"),
            "--smoke-ticks",
            "3",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert free_json.returncode == 0, free_json.stderr
    payload = json.loads(free_json.stdout)
    assert payload["assignment_mode"] == ASSIGNMENT_FREE
    assert payload["ticks_executed"] == 3
    assert payload["free_chambers"] == list(DEFAULT_CHAMBER_IDS)
    assert payload["users"]["alice"]["chambers"] == []
    assert payload["users"]["bob"]["chambers"] == []
    for cid in DEFAULT_CHAMBER_IDS:
        assert payload["chambers"][cid]["owner"] is None
        assert payload["chambers"][cid]["locked"] is False
        assert payload["chambers"][cid]["is_simulated"] is True

    # Default text mode prints Free-Claim banner & Chinese free-claim hint
    free_text = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--smoke-ticks",
            "2",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert free_text.returncode == 0, free_text.stderr
    assert "DiAGRI Local 6-Chamber (Free-Claim) Simulated Multi-Bot Workbench" in free_text.stdout
    assert "全部 6 个 chamber 当前空闲" in free_text.stdout
    assert "free to claim" in free_text.stdout
    assert "mode=free" in free_text.stdout

    # Conflicting --preassign-2-4 and --assignment free is rejected with exit code 2
    conflict = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--preassign-2-4",
            "--assignment",
            "free",
            "--smoke-ticks",
            "1",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert conflict.returncode == 2
    assert "cannot combine --preassign-2-4 with --assignment free" in conflict.stderr


# --- 9. Interactive local AI guided design engine, HTTP goals & live background agent loop ------


async def test_ai_mode_resolution_and_banner_summary(tmp_path, monkeypatch):
    """--ai-mode auto/local/live selects GuidedDesignModelClient or live client cleanly."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    wb = await _start_workbench(
        tmp_path,
        name="ai-mode-auto",
        assignment=ASSIGNMENT_FREE,
        seed_initial_captures=False,
        seed_demo_actions=False,
    )
    try:
        assert isinstance(wb.client, GuidedDesignModelClient)
        assert wb.config.ai_mode == AI_MODE_AUTO
        assert "local-guided" in wb.ai_engine_label
        summary = wb.summary()
        assert summary["ai_mode"] == AI_MODE_AUTO
        assert "local-guided" in summary["ai_engine"]
        banner = wb.format_banner()
        assert "AI Engine" in banner and "local-guided" in banner

        # Explicit local mode always chooses GuidedDesignModelClient even when API key is set
        local_cfg = SixChamberWorkbenchConfig(
            data_dir=tmp_path / "ai-mode-local",
            port=0,
            ai_mode=AI_MODE_LOCAL,
            scrypt_n=FAST_SCRYPT,
        )
        local_client, local_label, local_poll = resolve_six_chamber_ai_client(
            local_cfg,
            wb.runtime,
            env={"ANTHROPIC_API_KEY": "sk-ant-fake-key"},
        )
        assert isinstance(local_client, GuidedDesignModelClient)
        assert "local-guided" in local_label
        assert local_poll == pytest.approx(0.5)

        # Explicit live mode without credentials or custom client fails clearly
        live_cfg = SixChamberWorkbenchConfig(
            data_dir=tmp_path / "ai-mode-live",
            port=0,
            ai_mode=AI_MODE_LIVE,
            scrypt_n=FAST_SCRYPT,
        )
        with pytest.raises(ValueError, match="--ai-mode live requires"):
            resolve_six_chamber_ai_client(live_cfg, wb.runtime, env={})

        # Invalid ai_mode is rejected by config validation
        with pytest.raises(ValueError, match="unsupported ai_mode"):
            SixChamberWorkbenchConfig(data_dir=tmp_path / "bad-ai", ai_mode="magic")
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


async def test_six_chamber_http_goals_background_agents_and_sse_realtime_reply(
    tmp_path, monkeypatch
):
    """Create project + set budget -> POST /wb/goals -> background run_agents consumes within <1s
    -> GET /wb/projects/{id}/conversation returns real Orchestrator + Planner replies & SSE."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "guided-http",
        port=0,
        fast_forward=60.0,
        assignment=ASSIGNMENT_FREE,
        ai_mode=AI_MODE_LOCAL,
        agent_poll_seconds=0.1,
        scrypt_n=FAST_SCRYPT,
    )
    wb = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    agents_task = asyncio.create_task(agents_workbench_forever(wb, interval_seconds=0.1))
    try:
        alice = wb.accounts["alice"]
        transport = httpx.ASGITransport(app=wb.app)
        base_url = wb.base_url
        headers = {"origin": base_url, "x-growbridge-ui": "1"}

        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            login = await client.post(
                "/wb/login",
                json={"name": alice.username, "secret": alice.secret},
                headers=headers,
            )
            assert login.status_code == 200, login.text

            # 1. Create a brand-new project and set its budget
            created = await client.post(
                "/wb/projects",
                json={"name": "Interactive Lettuce Trial"},
                headers=headers,
            )
            assert created.status_code == 200, created.text
            project_id = created.json()["project_id"]

            reauth = await client.post(
                "/wb/reauth",
                json={"secret": alice.secret},
                headers=headers,
            )
            assert reauth.status_code == 200, reauth.text
            budget_resp = await client.post(
                f"/wb/projects/{project_id}/budget",
                json={"max_calls": 40, "max_cost": 10.0},
                headers=headers,
            )
            assert budget_resp.status_code == 200, budget_resp.text

            async def _wait_for_reply(min_replies: int, *, role: str | None = None) -> list[dict]:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    resp = await client.get(f"/wb/projects/{project_id}/conversation")
                    assert resp.status_code == 200, resp.text
                    entries = resp.json()["entries"]
                    replies = [
                        e
                        for e in entries
                        if e["kind"] == "reply" and (role is None or e["role"] == role)
                    ]
                    if len(replies) >= min_replies:
                        return entries
                    await asyncio.sleep(0.05)
                raise AssertionError(
                    f"timed out waiting for {min_replies} reply(s) (role={role!r})"
                )

            # 2. Before claiming chambers: POST /wb/goals -> Orchestrator replies with Step 1
            g1 = await client.post(
                "/wb/goals",
                json={
                    "project_id": project_id,
                    "goal": "你好，我想设计一个生菜实验",
                    "language": "zh",
                    "request_id": "wb-guided-turn-001",
                },
                headers=headers,
            )
            assert g1.status_code == 200, g1.text
            entries1 = await _wait_for_reply(1, role="orchestrator")
            r1 = [e["text"] for e in entries1 if e["kind"] == "reply"][-1]
            assert "CH-01 ~ CH-06" in r1
            assert "认领" in r1

            # 3. Claim CH-01 & CH-02 and ask for a light intensity trial -> Step 3 structured draft
            lock_resp = await client.post(
                "/wb/greenhouses/lock",
                json={"greenhouse_ids": ["gh-01", "gh-02"]},
                headers=headers,
            )
            assert lock_resp.status_code == 200, lock_resp.text

            g2 = await client.post(
                "/wb/goals",
                json={
                    "project_id": project_id,
                    "goal": "已认领两台箱子，对比光照强度 220 和 380 μmol/m²/s，周期 21 天",
                    "language": "zh",
                    "request_id": "wb-guided-turn-002",
                },
                headers=headers,
            )
            assert g2.status_code == 200, g2.text
            entries2 = await _wait_for_reply(2, role="orchestrator")
            r2 = [e["text"] for e in entries2 if e["kind"] == "reply"][-1]
            assert "实验设计方案草稿" in r2
            assert "CH-01" in r2 and "CH-02" in r2
            assert "220" in r2 and "380" in r2

            # 4. Confirm draft -> real delegate_task -> Planner + Orchestrator follow-up
            g3 = await client.post(
                "/wb/goals",
                json={
                    "project_id": project_id,
                    "goal": "确认方案，交给规划助手",
                    "language": "zh",
                    "request_id": "wb-guided-turn-003",
                },
                headers=headers,
            )
            assert g3.status_code == 200, g3.text
            # Wait until planner replied AND orchestrator wrote its follow-up summary
            entries3 = await _wait_for_reply(1, role="planner")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                resp = await client.get(f"/wb/projects/{project_id}/conversation")
                entries3 = resp.json()["entries"]
                if any(
                    e["kind"] == "reply"
                    and e["role"] == "orchestrator"
                    and "下一步建议" in e["text"]
                    for e in entries3
                ):
                    break
                await asyncio.sleep(0.05)
            assert any(e["kind"] == "reply" and e["role"] == "planner" for e in entries3), entries3
            assert any(
                e["kind"] == "reply" and e["role"] == "orchestrator" and "下一步建议" in e["text"]
                for e in entries3
            ), entries3

            # 5. SSE event stream contains instant bot.state events emitted by Dispatcher
            sse_resp = await client.get(f"/wb/projects/{project_id}/events?follow=false")
            assert sse_resp.status_code == 200
            sse_events = _parse_sse(sse_resp.text)
            bot_events = [e for e in sse_events if e["event"] == "bot.state"]
            assert any(e["data"]["payload"].get("has_reply") is True for e in bot_events)
            assert any(e["data"]["payload"].get("role") == "planner" for e in bot_events)
    finally:
        agents_task.cancel()
        await asyncio.gather(agents_task, return_exceptions=True)
        await stop_auto(wb.runtime)
        await wb.stop()


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_cli_live_guided_orchestrator_replies_within_seconds_and_exits_cleanly(
    tmp_path, stop_signal
):
    """Subprocess launcher with --ai-mode local answers POST /wb/goals via background agents_task
    and shuts down cleanly on SIGINT and SIGTERM without hanging."""
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    env.pop("ANTHROPIC_API_KEY", None)
    data_dir = tmp_path / f"live-guided-{stop_signal.name.lower()}"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--data-dir",
            str(data_dir),
            "--ai-mode",
            "local",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    output_lines: list[str] = []
    port: int | None = None
    alice_secret: str | None = None
    alice_project: str | None = None
    current_user: str | None = None
    started = False

    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            events = selector.select(timeout=min(0.25, remaining))
            if not events:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue
            stripped = line.rstrip()
            output_lines.append(stripped)
            port_match = re.search(r"http://localhost:(\d+)/workbench", stripped)
            if port_match:
                port = int(port_match.group(1))
            user_match = re.search(r"-\s+(alice|bob)\s+\|.*project=(\S+)", stripped)
            if user_match:
                current_user = user_match.group(1)
                if current_user == "alice":
                    alice_project = user_match.group(2)
            pw_match = re.search(r"password\s*:\s*(\S+)", stripped)
            if pw_match and current_user == "alice":
                alice_secret = pw_match.group(1)
            if "Application startup complete" in stripped:
                started = True
                break

        log_dump = "\n".join(output_lines)
        assert started and port is not None, f"server failed to start:\n{log_dump}"
        assert "AI Engine" in log_dump and "local-guided" in log_dump, log_dump
        assert alice_secret and alice_project, log_dump

        base_url = f"http://localhost:{port}"
        headers = {"origin": base_url, "x-growbridge-ui": "1"}
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            login = client.post(
                "/wb/login",
                json={"name": "alice", "secret": alice_secret},
                headers=headers,
            )
            assert login.status_code == 200, login.text
            posted = client.post(
                "/wb/goals",
                json={
                    "project_id": alice_project,
                    "goal": "你好，帮我规划一个生菜光照实验",
                    "language": "zh",
                    "request_id": "wb-subproc-goal-001",
                },
                headers=headers,
            )
            assert posted.status_code == 200, posted.text

            reply_text = ""
            wait_deadline = time.monotonic() + 3.0
            while time.monotonic() < wait_deadline:
                conv = client.get(f"/wb/projects/{alice_project}/conversation")
                assert conv.status_code == 200, conv.text
                replies = [
                    e["text"]
                    for e in conv.json()["entries"]
                    if e["kind"] == "reply" and e["role"] == "orchestrator"
                ]
                if replies:
                    reply_text = replies[-1]
                    break
                time.sleep(0.1)
            assert "CH-01 ~ CH-06" in reply_text, f"missing guided reply: {reply_text!r}"

        proc.send_signal(stop_signal)
        rc = proc.wait(timeout=10.0)
        rest = proc.stdout.read()
        assert rc == 0, f"expected clean exit 0 on {stop_signal.name}, got {rc}\n{rest}"
        assert "Application shutdown complete" in rest, rest
    finally:
        selector.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()


async def test_local_mode_disables_outbound_network_and_guide_advisor(tmp_path):
    """--ai-mode local must disable ncbi_lookup, literature_search, roles, and GuideAdvisor."""
    bad_roles = tmp_path / "roles.toml"
    bad_roles.write_text('[orchestrator]\nmodel = "claude-opus-5-5"\n', encoding="utf-8")
    cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "local-offline",
        port=0,
        ai_mode=AI_MODE_LOCAL,
        roles_path=bad_roles,
        scrypt_n=FAST_SCRYPT,
    )
    settings = build_six_chamber_settings(cfg)
    assert settings.ncbi_lookup is False
    assert settings.literature_search is False
    assert settings.roles == {}

    wb = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
        agents_runner=run_agents,
    )
    try:
        assert wb.settings.ncbi_lookup is False
        assert wb.settings.literature_search is False
        transport = httpx.ASGITransport(app=wb.app)
        headers = {"origin": wb.base_url, "x-growbridge-ui": "1"}
        async with httpx.AsyncClient(transport=transport, base_url=wb.base_url) as client:
            login = await client.post(
                "/wb/login",
                json={"name": "alice", "secret": wb.accounts["alice"].secret},
                headers=headers,
            )
            assert login.status_code == 200
            guide_create = await client.post(
                "/wb/guide/sessions",
                json={"project_id": wb.accounts["alice"].project_id},
                headers=headers,
            )
            assert guide_create.status_code == 200, guide_create.text
            session_id = guide_create.json()["session_id"]
            guide_get = await client.get(f"/wb/guide/sessions/{session_id}")
            assert guide_get.status_code == 200, guide_get.text
            sheet = guide_get.json()["sheet"]
            # Offline local mode disables both live Protocol Guide LLM advisor and NCBI lookup
            assert sheet["model"] is False
            assert sheet["lookup"] is False
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


def test_secret_redaction_in_roles_validation_and_live_client_errors(tmp_path, monkeypatch, caplog):
    """Accidental secrets in --roles TOML or SDK init exceptions must never leak to stderr/logs."""
    secret = "sk-ant-SECRET-TOKEN-DO-NOT-ECHO-987654"
    roles_toml = tmp_path / "bad_roles.toml"
    roles_toml.write_text(
        f'[orchestrator]\nmodel = "claude-opus-5-5"\napi_key = "{secret}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc_info:
        load_role_models(roles_toml)
    assert secret not in str(exc_info.value)
    assert "api_key" in str(exc_info.value)

    def _boom_builder(_provider, **_kwargs):
        raise RuntimeError(f"upstream rejected credential {secret}")

    monkeypatch.setattr(
        "growbridge.sim.dev_six_chamber.build_model_client",
        _boom_builder,
    )
    live_cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "redact-live",
        port=0,
        ai_mode=AI_MODE_LIVE,
        scrypt_n=FAST_SCRYPT,
    )
    with pytest.raises(ValueError) as live_err:
        resolve_six_chamber_ai_client(
            live_cfg,
            runtime=object(),
            env={"ANTHROPIC_API_KEY": secret},
        )
    assert secret not in str(live_err.value)
    assert "RuntimeError" in str(live_err.value)

    auto_cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "redact-auto",
        port=0,
        ai_mode=AI_MODE_AUTO,
        scrypt_n=FAST_SCRYPT,
    )
    with caplog.at_level("WARNING"):
        client, label, _poll = resolve_six_chamber_ai_client(
            auto_cfg,
            runtime=object(),
            env={"ANTHROPIC_API_KEY": secret},
        )
    assert isinstance(client, GuidedDesignModelClient)
    assert "local-guided" in label
    assert secret not in caplog.text


def test_provider_dispatch_and_credential_checks(tmp_path):
    """resolve_six_chamber_ai_client checks provider credentials and supports openai_compatible."""
    anth_roles = tmp_path / "anth_roles.toml"
    anth_roles.write_text('[orchestrator]\nprovider = "anthropic"\n', encoding="utf-8")

    # auto mode with roles.toml but NO API key must fall back cleanly to local guided engine
    auto_no_key = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "auto-nokey",
        port=0,
        ai_mode=AI_MODE_AUTO,
        roles_path=anth_roles,
        scrypt_n=FAST_SCRYPT,
    )
    client, label, _poll = resolve_six_chamber_ai_client(auto_no_key, runtime=object(), env={})
    assert isinstance(client, GuidedDesignModelClient)
    assert "local-guided" in label

    # live mode with claude_code=True but client=None must fail loudly (never fall to Anthropic)
    live_cc = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "live-cc",
        port=0,
        ai_mode=AI_MODE_LIVE,
        claude_code=True,
        scrypt_n=FAST_SCRYPT,
    )
    with pytest.raises(ValueError, match="ClaudeCodeClient"):
        resolve_six_chamber_ai_client(live_cc, runtime=object(), env={})

    # live mode with openai_compatible roles + OPENAI_API_KEY builds OpenAICompatibleClient
    oai_roles = tmp_path / "oai_roles.toml"
    oai_roles.write_text(
        '[orchestrator]\nprovider = "openai_compatible"\nmodel = "gpt-4o-mini"\n'
        "input_per_mtok = 0.15\noutput_per_mtok = 0.6\n",
        encoding="utf-8",
    )
    live_oai = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "live-oai",
        port=0,
        ai_mode=AI_MODE_LIVE,
        roles_path=oai_roles,
        scrypt_n=FAST_SCRYPT,
    )
    oai_client, oai_label, _oai_poll = resolve_six_chamber_ai_client(
        live_oai,
        runtime=object(),
        env={"OPENAI_API_KEY": "sk-test-openai-key"},
    )
    assert isinstance(oai_client, OpenAICompatibleClient)
    assert oai_label == "live (openai_compatible)"


async def test_run_agents_once_preserves_team_spec_harness_and_free_chamber_zero(tmp_path):
    """run_agents_once preserves research-8 (consuming controller tasks) and scripted harness,
    caches Dispatcher, and reports 0 free chambers honestly when all 6 are occupied."""
    cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / "preserve-spec",
        port=0,
        assignment=ASSIGNMENT_TWO_PLUS_FOUR,
        harness="scripted",
        team_spec="research-8",
        ai_mode=AI_MODE_LOCAL,
        seed_initial_captures=False,
        seed_demo_actions=False,
        scrypt_n=FAST_SCRYPT,
    )
    wb = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
        agents_runner=run_agents,
    )
    try:
        # All 6 chambers are locked in 2+4 mode -> free_chambers_provider MUST return ()
        assert _free_chambers_provider(wb.runtime)() == ()

        # Cached dispatcher uses research-8 + ScriptedHarness
        d1 = wb._dispatcher_for()
        d2 = wb._dispatcher_for()
        assert d1 is d2
        assert d1.team_spec is not None and d1.team_spec.name == "research-8"
        assert d1.harness.name == "scripted"
        assert "controller" in d1.role_registry.names

        # A controller task (not present in classic-5) is consumed by run_agents_once()
        alice_pid = wb.accounts["alice"].project_id
        assert alice_pid
        ctrl_task = wb.runtime.tasks.create(
            ResearchTask(
                id="task_ctrl_r8",
                project_id=alice_pid,
                question="Check CH-01 climate tracking",
                owner_role="controller",
                budget=Budget(max_calls=4, max_cost=1.0),
                trigger_event_id="ev-ctrl-r8",
                correlation_id="corr-ctrl-r8",
                state=TaskState.IN_PROGRESS,
            )
        )
        assert await wb.run_agents_once() == 1
        assert wb.runtime.tasks.get(ctrl_task.id).state is TaskState.DONE
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()


async def test_agents_workbench_forever_recovers_after_transient_error():
    """agents_workbench_forever logs transient exceptions and keeps consuming on the next pass."""
    calls = 0

    class _FlakyWorkbench:
        agent_poll_seconds = 0.01

        async def run_agents_once(self) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient sqlite busy")
            if calls >= 3:
                raise asyncio.CancelledError()
            return 1

    with pytest.raises(asyncio.CancelledError):
        await agents_workbench_forever(_FlakyWorkbench(), interval_seconds=0.001)
    assert calls == 3


@pytest.mark.parametrize("use_runner", [True, False])
async def test_cross_project_team_spec_and_harness_policy_isolation(tmp_path, use_runner):
    """User A switching to classic-5/scripted is strictly isolated from User B on
    research-8/builtin: Bob's research-8 dispatcher never executes Alice's tasks (including a
    controller task disallowed by classic-5), no fallback to default_dispatcher runs disallowed
    tasks, and Alice's allowed tasks run strictly under classic-5 + scripted."""
    cfg = SixChamberWorkbenchConfig(
        data_dir=tmp_path / f"policy-iso-{use_runner}",
        port=0,
        assignment=ASSIGNMENT_TWO_PLUS_FOUR,
        harness="builtin",
        team_spec="research-8",
        ai_mode=AI_MODE_LOCAL,
        seed_initial_captures=False,
        seed_demo_actions=False,
        scrypt_n=FAST_SCRYPT,
    )
    wb = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
        agents_runner=run_agents if use_runner else None,
    )
    try:
        alice_pid = wb.accounts["alice"].project_id
        bob_pid = wb.accounts["bob"].project_id
        assert alice_pid and bob_pid
        alice_actor = Actor(kind="operator", id="alice", reauth_at=wb.sim.clock.now(), role="user")
        # Alice downgrades her project to classic-5 + scripted (controller role disallowed)
        wb.router.harness_store.update(
            alice_pid,
            alice_actor,
            team_spec="classic-5",
            harness="scripted",
        )

        # Case 1: Only Alice has a disallowed controller task -> must NOT fall back to research-8
        alice_ctrl = wb.runtime.tasks.create(
            ResearchTask(
                id="task_alice_ctrl_disallowed",
                project_id=alice_pid,
                question="Disallowed controller task for classic-5",
                owner_role="controller",
                budget=Budget(max_calls=4, max_cost=1.0),
                trigger_event_id="ev-alice-ctrl-disallowed",
                correlation_id="corr-alice-ctrl",
                state=TaskState.IN_PROGRESS,
            )
        )
        assert await wb.run_agents_once() == 0
        assert wb.runtime.tasks.get(alice_ctrl.id).state is TaskState.IN_PROGRESS

        # Case 2: Bob (research-8/builtin) has an orchestrator task while Alice still has her
        # disallowed controller task AND an allowed orchestrator task -> strict per-project policy
        bob_orch = wb.runtime.tasks.create(
            ResearchTask(
                id="task_bob_orch_r8",
                project_id=bob_pid,
                question="Hello, plan a lettuce trial",
                owner_role="orchestrator",
                budget=Budget(max_calls=4, max_cost=1.0),
                trigger_event_id="goal:bob-orch-r8",
                correlation_id="corr-bob-orch",
                state=TaskState.IN_PROGRESS,
                language="en",
            )
        )
        alice_orch = wb.runtime.tasks.create(
            ResearchTask(
                id="task_alice_orch_c5",
                project_id=alice_pid,
                question="Hello, plan a tomato trial",
                owner_role="orchestrator",
                budget=Budget(max_calls=4, max_cost=1.0),
                trigger_event_id="goal:alice-orch-c5",
                correlation_id="corr-alice-orch",
                state=TaskState.IN_PROGRESS,
                language="en",
            )
        )

        ran = await wb.run_agents_once()
        assert ran == 2
        # Alice's disallowed controller task was NEVER executed by Bob's research-8 dispatcher
        assert wb.runtime.tasks.get(alice_ctrl.id).state is TaskState.IN_PROGRESS
        assert wb.runtime.tasks.get(bob_orch.id).state is TaskState.DONE
        assert wb.runtime.tasks.get(alice_orch.id).state is TaskState.DONE

        # Verify each cached dispatcher executed ONLY its own project's policy
        alice_spec, alice_harness = wb._policy_for_project(alice_pid)
        bob_spec, bob_harness = wb._policy_for_project(bob_pid)
        assert alice_spec.name == "classic-5" and alice_harness == "scripted"
        assert bob_spec.name == "research-8" and bob_harness == "builtin"

        alice_disp = wb._dispatcher_for(team_spec=alice_spec, harness_name=alice_harness)
        bob_disp = wb._dispatcher_for(team_spec=bob_spec, harness_name=bob_harness)
        assert alice_disp is not bob_disp
        assert alice_disp.harness.name == "scripted"
        assert bob_disp.harness.name == "builtin_tool_loop"
        assert alice_disp.last_permit is not None
        assert alice_disp.last_permit.project_id == alice_pid
        assert alice_disp.last_permit.team_spec.startswith("classic-5")
        assert bob_disp.last_permit is not None
        assert bob_disp.last_permit.project_id == bob_pid
        assert bob_disp.last_permit.team_spec.startswith("research-8")
    finally:
        await stop_auto(wb.runtime)
        await wb.stop()
