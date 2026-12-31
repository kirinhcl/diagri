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

import gc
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

from growbridge.api import create_app
from growbridge.archive.models import AuthorityLevel
from growbridge.runtime import build_runtime
from growbridge.runtime_auto import stop_auto
from growbridge.sim.dev_six_chamber import (
    DEFAULT_CHAMBER_IDS,
    DEFAULT_FAULT_CHAMBERS,
    DEFAULT_USER_A_CHAMBERS,
    DEFAULT_USER_B_CHAMBERS,
    SUPPORTED_HARNESSES,
    SUPPORTED_TEAM_SPECS,
    SixChamberWorkbench,
    SixChamberWorkbenchConfig,
    assemble_six_chamber_workbench,
    format_smoke_summary,
)
from growbridge.sim.fleet import ActorContext, ActorRole, PermissionDeniedError
from growbridge.sim.phenotyping import ImagerModality
from growbridge.workflow.model_actions import ModelActionLedger
from growbridge.workflow.states import StageState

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
    sensor_noise: bool = True,
    seed_initial_captures: bool = True,
) -> SixChamberWorkbench:
    config = SixChamberWorkbenchConfig(
        data_dir=tmp_path / name,
        port=port,
        fast_forward=fast_forward,
        faults=faults,
        harness=harness,
        team_spec=team_spec,
        seed=seed,
        sensor_noise=sensor_noise,
        seed_initial_captures=seed_initial_captures,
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


async def test_reused_data_dir_preserves_existing_accounts_and_projects(tmp_path):
    data_dir = tmp_path / "persistent"
    cfg = SixChamberWorkbenchConfig(data_dir=data_dir, port=0, scrypt_n=FAST_SCRYPT)
    wb1 = await assemble_six_chamber_workbench(
        cfg,
        runtime_builder=build_runtime,
        app_builder=create_app,
        model_actions_builder=ModelActionLedger,
    )
    alice_pid = wb1.accounts["alice"].project_id
    bob_pid = wb1.accounts["bob"].project_id
    await wb1.smoke_run(1)
    await stop_auto(wb1.runtime)
    await wb1.stop()

    # Reopen same data_dir: must reuse projects & not print a fake fresh password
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
    finally:
        await stop_auto(wb2.runtime)
        await wb2.stop()


def test_config_validation_rejects_invalid_inputs(tmp_path):
    with pytest.raises(ValueError, match="port"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", port=80)
    with pytest.raises(ValueError, match="fast_forward"):
        SixChamberWorkbenchConfig(data_dir=tmp_path / "d", fast_forward=0)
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

    # --smoke-ticks with --faults and --json
    done = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
            "--data-dir",
            str(tmp_path / "cli-smoke"),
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

    # --check-only text mode with default temp dir
    check = subprocess.run(
        [
            sys.executable,
            str(LAUNCHER_SCRIPT),
            "--port",
            "0",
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
