"""Adversarial security and contract regression tests for PR #260 Wave 4A:

1. Harness real-hardware authority guard (L1/L2 strictly require verified simulated drivers
   via ``is_driver_simulated``; real AC5, spoofed drivers, mixed projects, and empty locks refused).
2. Default ``ChamberGovernance.authority_for()`` handback works in single-user and multi-user
   modes without explicitly injected ``authorities``.
3. ``chamber_takeover`` / ``chamber_handback`` enforce project-to-chamber assignment binding.
4. Multi-device ``POST /wb/pump/off`` routing + ``OperatorPumpOff.press`` ``is_local`` guard.
5. ``HandControl.switch_outlet`` enforces lock & locality before capability/outlet checks.
6. ``GET /wb/receipts/{request_id:path}`` avoids cross-cell shadowing of same ``request_id``.
7. Idempotent protocol deviation approval does not emit duplicate SSE events.
"""

from __future__ import annotations

import asyncio

import pytest
from test_workbench_multidevice_l2 import _seed_l2_project, _setup_2_plus_4
from workbench_support import ROLE_TOKENS, SECRET, Bench, RecordingControl

from growbridge.archive.models import (
    ActionRecord,
    ActionState,
    Channel,
    RightKind,
    Treatment,
)
from growbridge.config import DeviceConfig, Greenhouse, Settings
from growbridge.control.driver import (
    ApplyReceipt,
    DriverCapabilities,
    SetpointTarget,
    VariableSpec,
    is_driver_simulated,
)
from growbridge.ports import Actor, Denied
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.workbench.api import create_workbench
from growbridge.workflow.access import Access
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.operator_pump_off import OperatorPumpOff


class _SpoofedSimulatedDriver:
    """Adversarial fake driver that claims ``is_simulated=True`` in both class attribute and
    capabilities WITHOUT being birth-time registered in ``control/driver.py``."""

    is_simulated = True

    def __init__(self, driver_id: str) -> None:
        self.driver_id = driver_id

    def capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            driver_id=self.driver_id,
            profile_id="fake",
            is_simulated=True,
            variables=(
                VariableSpec(
                    key="air.temperature",
                    unit="C",
                    kind="setpoint",
                    hard_min=10.0,
                    hard_max=35.0,
                    supports_setpoint=True,
                ),
            ),
        )

    async def read_state(self):
        raise NotImplementedError

    async def apply_setpoint(self, target: SetpointTarget, **kwargs) -> ApplyReceipt:
        raise NotImplementedError


# --- 1. Harness real-hardware authority guard ---------------------------------------------------


def test_harness_refuses_l1_l2_on_real_ac5_hardware(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    alice = bench.user("alice")
    bench.lock("alice", "gh-01")
    pid = bench.post(alice, "/wb/projects", {"name": "Real AC5"}).json()["project_id"]

    # Real AC5 deployment (default kind="ac5", no simulated driver) exposes L0 only
    view = alice.get(f"/wb/projects/{pid}/harness")
    assert view.status_code == 200
    assert view.json()["available_authority_levels"] == ["L0"]

    for level in ("L1", "L2", "L3"):
        res = bench.post(alice, f"/wb/projects/{pid}/harness", {"authority_level": level})
        assert res.status_code == 403, (
            f"expected 403 for {level}, got {res.status_code}: {res.text}"
        )
        assert res.json()["detail"]["code"] == "model_role"
        assert res.json()["detail"]["reason"] == "model_no_controls"

    # Switching TeamSpec / Harness while staying at L0 remains allowed on real hardware
    ok = bench.post(
        alice,
        f"/wb/projects/{pid}/harness",
        {"team_spec": "research-8", "harness": "scripted", "authority_level": "L0"},
    )
    assert ok.status_code == 200
    assert ok.json()["current"]["authority_level"] == "L0"
    assert ok.json()["current"]["team_spec"] == "research-8"


def test_harness_refuses_l1_l2_with_spoofed_unregistered_driver(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    spoof = _SpoofedSimulatedDriver("SIM-01")
    assert spoof.is_simulated is True
    assert spoof.capabilities().is_simulated is True
    assert is_driver_simulated(spoof) is False

    # Replace Alice's SIM-01 driver with a spoofed unregistered driver
    bench.router.governance._explicit_drivers["SIM-01"] = spoof
    alice = bench.user("alice")
    pid = bench.post(alice, "/wb/projects", {"name": "Spoof Test"}).json()["project_id"]

    assert alice.get(f"/wb/projects/{pid}/harness").json()["available_authority_levels"] == ["L0"]
    res = bench.post(alice, f"/wb/projects/{pid}/harness", {"authority_level": "L2"})
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "model_role"
    assert res.json()["detail"]["reason"] == "model_no_controls"


def test_harness_refuses_l1_l2_on_mixed_real_and_simulated_or_empty_locks(tmp_path):
    # Mixed deployment: SIM-01 (simulated) + AC5-02 (real hardware)
    base = Bench(tmp_path, multi_user=True)
    settings = Settings(
        device="SIM-01",
        devices=[
            DeviceConfig(id="SIM-01", kind="simulated"),
            DeviceConfig(id="AC5-02", kind="ac5"),
        ],
        greenhouses=[
            Greenhouse(id="gh-01", name="Sim 1", device_id="SIM-01"),
            Greenhouse(id="gh-02", name="Real AC5 2", device_id="AC5-02"),
        ],
        token="t" * 32,
        data_dir=tmp_path,
        port=base.settings.port,
        lan_port=base.settings.lan_port,
        auto_research=True,
        multi_user=True,
        lan_hosts=base.settings.lan_hosts,
        overlay_hosts=base.settings.overlay_hosts,
    )
    ctrl_sim = RecordingControl(base.clock)
    ctrl_ac5 = RecordingControl(base.clock)
    base.workflow.register_device("SIM-01", ctrl_sim, default=True)
    base.workflow.register_device("AC5-02", ctrl_ac5)
    locks = GreenhouseLocks(
        base.db,
        base.clock,
        settings.greenhouse_registry(),
        base.workflow.store,
        ctrl_sim,
        base.workflow.control_for,
    )
    access = Access(base.workflow.store, locks, "SIM-01", local_devices=settings.device_ids)
    base.workflow.access = access
    sim_driver = SimulatedChamberDriver(chamber_id="SIM-01", clock=base.clock)
    router = create_workbench(
        base.workflow,
        ctrl_sim,
        base.archive,
        base.operators,
        settings,
        ROLE_TOKENS,
        access=access,
        locks=locks,
        drivers={"SIM-01": sim_driver},
    )
    from fastapi.testclient import TestClient

    from growbridge.api import create_app

    app = create_app(settings, bridge=object(), workbench=router)
    headers = {
        "origin": f"http://{settings.lan_hosts[0]}:{settings.lan_port}",
        "x-growbridge-ui": "1",
    }

    def login(name: str) -> TestClient:
        base.operators.add(name, SECRET)
        c = TestClient(app, base_url=f"http://{settings.lan_hosts[0]}:{settings.lan_port}")
        assert c.post(
            "/wb/login", json={"name": name, "secret": SECRET}, headers=headers
        ).is_success
        return c

    alice = login("alice_mix")
    pid = alice.post("/wb/projects", json={"name": "Mix"}, headers=headers).json()["project_id"]

    # Holding zero chambers -> L2 refused
    r_none = alice.post(
        f"/wb/projects/{pid}/harness", json={"authority_level": "L2"}, headers=headers
    )
    assert r_none.status_code == 403 and r_none.json()["detail"]["code"] == "model_role"

    # Holding only SIM-01 -> L2 allowed
    assert (
        alice.post(
            "/wb/greenhouses/lock", json={"greenhouse_ids": ["gh-01"]}, headers=headers
        ).status_code
        == 200
    )
    r_sim = alice.post(
        f"/wb/projects/{pid}/harness", json={"authority_level": "L2"}, headers=headers
    )
    assert r_sim.status_code == 200 and r_sim.json()["current"]["authority_level"] == "L2"

    # Also locking real AC5-02 -> mixed project refuses L1/L2
    assert (
        alice.post(
            "/wb/greenhouses/lock", json={"greenhouse_ids": ["gh-02"]}, headers=headers
        ).status_code
        == 200
    )
    r_mix = alice.post(
        f"/wb/projects/{pid}/harness", json={"authority_level": "L1"}, headers=headers
    )
    assert r_mix.status_code == 403 and r_mix.json()["detail"]["code"] == "model_role"


# --- 2. Default ChamberGovernance.authority_for() handback (single & multi-user) ----------------


@pytest.mark.parametrize("multi_user", [False, True])
def test_default_governance_takeover_and_handback_succeed_without_injected_authorities(
    tmp_path, multi_user
):
    bench = Bench(tmp_path, multi_user=multi_user)
    if multi_user:
        alice = bench.user("alice")
        bob = bench.user("bob")
        root = bench.user("root", "admin")
        bench.lock("alice", "gh-01")
    else:
        alice = bench.user("alice")

    pid = bench.post(alice, "/wb/projects", {"name": "Default Wiring"}).json()["project_id"]

    # Takeover succeeds through default ChamberGovernance.authority_for()
    tk = bench.post(
        alice, f"/wb/projects/{pid}/chambers/SIMULATED/takeover", {"reason": "manual check"}
    )
    assert tk.status_code == 200, tk.text
    assert tk.json()["taken_over"] is True

    # Handback MUST succeed (previously failed with 403 unknown_device!)
    hb = bench.post(alice, f"/wb/projects/{pid}/chambers/SIMULATED/handback")
    assert hb.status_code == 200, hb.text
    assert hb.json()["taken_over"] is False

    if multi_user:
        # Cross-user and read-only admin protections still hold
        assert bench.post(bob, f"/wb/projects/{pid}/chambers/SIMULATED/takeover").status_code == 409
        assert bench.post(bob, f"/wb/projects/{pid}/chambers/SIMULATED/handback").status_code == 409
        assert (
            bench.post(root, f"/wb/projects/{pid}/chambers/SIMULATED/takeover").status_code == 403
        )
        assert (
            bench.post(root, f"/wb/projects/{pid}/chambers/SIMULATED/handback").status_code == 403
        )


# --- 3. Chamber takeover / handback project assignment binding ----------------------------------


def test_chamber_takeover_and_handback_enforce_project_assignment_binding(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice = bench.user("alice")
    pid_a, _right = _seed_l2_project(bench, alice, "SIM-02")
    pid_b = bench.post(alice, "/wb/projects", {"name": "Unrelated Project"}).json()["project_id"]

    # SIM-02 is explicitly assigned to pid_a, so pid_b cannot take over or hand it back
    bad_tk = bench.post(alice, f"/wb/projects/{pid_b}/chambers/SIM-02/takeover", {"reason": "x"})
    assert bad_tk.status_code == 409
    assert bad_tk.json()["detail"]["reason"] == "record_not_found"

    # Taking over via the assigned project pid_a works
    ok_tk = bench.post(alice, f"/wb/projects/{pid_a}/chambers/SIM-02/takeover", {"reason": "ok"})
    assert ok_tk.status_code == 200 and ok_tk.json()["taken_over"] is True

    # Attempting handback via pid_b is refused and leaves chamber taken over
    bad_hb = bench.post(alice, f"/wb/projects/{pid_b}/chambers/SIM-02/handback")
    assert bad_hb.status_code == 409
    assert bad_hb.json()["detail"]["reason"] == "record_not_found"
    assert bench.authorities["SIM-02"].is_taken_over("SIM-02") is True

    # Handback via pid_a succeeds
    ok_hb = bench.post(alice, f"/wb/projects/{pid_a}/chambers/SIM-02/handback")
    assert ok_hb.status_code == 200 and ok_hb.json()["taken_over"] is False


# --- 4. Multi-device POST /wb/pump/off + OperatorPumpOff.press is_local -------------------------


def test_multidevice_global_pump_off_routing_and_is_local(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice, bob = bench.user("alice"), bench.user("bob")

    # Alice targets SIM-02 via device_id -> routes strictly to SIM-02, not primary SIM-01
    r_a = bench.post(alice, "/wb/pump/off", {"request_id": "poff-global-02", "device_id": "SIM-02"})
    assert r_a.status_code == 200, r_a.text
    assert any(e == ("operator_pump_off", "poff-global-02") for e in bench.controls["SIM-02"].log)
    assert not any(e[1] == "poff-global-02" for e in bench.controls["SIM-01"].log)

    # Bob (who does NOT hold gh-01) targets his gh-04 via greenhouse_id -> 200 on SIM-04
    r_b = bench.post(
        bob, "/wb/pump/off", {"request_id": "poff-global-04", "greenhouse_id": "gh-04"}
    )
    assert r_b.status_code == 200, r_b.text
    assert any(e == ("operator_pump_off", "poff-global-04") for e in bench.controls["SIM-04"].log)

    # Cross-user pump-off targeting Alice's SIM-02 or gh-02 is refused (403)
    assert (
        bench.post(
            bob, "/wb/pump/off", {"request_id": "poff-cross-01", "device_id": "SIM-02"}
        ).status_code
        == 403
    )
    assert (
        bench.post(
            bob, "/wb/pump/off", {"request_id": "poff-cross-02", "greenhouse_id": "gh-02"}
        ).status_code
        == 403
    )

    # Remote gh-07 / REMOTE-07 is refused
    r_rem_gh = bench.post(
        bob, "/wb/pump/off", {"request_id": "poff-rem-01", "greenhouse_id": "gh-07"}
    )
    assert (
        r_rem_gh.status_code == 409 and r_rem_gh.json()["detail"]["reason"] == "devices_not_local"
    )
    r_rem_dev = bench.post(
        bob, "/wb/pump/off", {"request_id": "poff-rem-02", "device_id": "REMOTE-07"}
    )
    assert (
        r_rem_dev.status_code == 409 and r_rem_dev.json()["detail"]["reason"] == "record_not_found"
    )

    # Direct OperatorPumpOff.press also enforces is_local when called directly
    pump_off = OperatorPumpOff(
        bench.primary_control,
        bench.workflow.store,
        bench.clock,
        "SIM-01",
        bench.access,
        bench.hand,
        control_for=bench.workflow.control_for,
        local_devices=bench.local_ids,
    )
    bob_actor = Actor(kind="operator", id="bob", role="user", reauth_at=bench.clock.now())
    with pytest.raises(Denied) as exc_info:
        asyncio.run(pump_off.press("poff-direct-rem", bob_actor, device_id="REMOTE-07"))
    assert exc_info.value.reason == "devices_not_local"


# --- 5. HandControl.switch_outlet authz before capabilities -------------------------------------


def test_switch_outlet_checks_lock_and_local_before_outlet_role(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice, bob = bench.user("alice"), bench.user("bob")

    # Alice submitting non-switchable outlet 4 (pump) to Bob's gh-03 gets not_held first
    r_cross = bench.post(
        alice,
        "/wb/greenhouses/gh-03/devices/outlet/4",
        {"on": False, "request_id": "outlet-cross-01"},
    )
    assert r_cross.status_code == 403
    assert r_cross.json()["detail"]["reason"] == "greenhouse_not_held"

    # Bob submitting non-switchable outlet 4 to remote gh-07 gets devices_not_local first
    r_rem = bench.post(
        bob,
        "/wb/greenhouses/gh-07/devices/outlet/4",
        {"on": False, "request_id": "outlet-rem-01"},
    )
    assert r_rem.status_code == 409
    assert r_rem.json()["detail"]["reason"] == "devices_not_local"


# --- 6. GET /wb/receipts/{request_id} cross-cell non-shadowing ----------------------------------


def test_receipt_lookup_does_not_shadow_across_cells_for_same_request_id(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice, bob = bench.user("alice"), bench.user("bob")
    carol = bench.user("carol")

    def make_stage(client, name: str, device_id: str) -> str:
        pid = bench.post(client, "/wb/projects", {"name": name}).json()["project_id"]
        proto = make_protocol(project_id=pid, id=f"p-{name}", version=1)
        assert (
            bench.post(
                client, "/wb/protocols", {"protocol": proto.model_dump(mode="json")}
            ).status_code
            == 200
        )
        rid = bench.post(client, "/wb/rounds", {"project_id": pid, "protocol_id": proto.id}).json()[
            "round_id"
        ]
        sheet = make_run_sheet(
            id=f"sheet-{name}",
            project_id=pid,
            protocol_id=proto.id,
            experiment_id=f"exp-{name}",
            stage_id=f"stage-{name}",
            device_id=device_id,
        )
        assert (
            bench.post(
                client,
                "/wb/drafts/run-sheet",
                {"round_id": rid, "run_sheet": sheet.model_dump(mode="json")},
            ).status_code
            == 200
        )
        return sheet.stage_id

    stage_a = make_stage(alice, "alice-s1", "SIM-01")
    stage_b = make_stage(bob, "bob-s3", "SIM-03")
    shared_req = "shared-req-0001"
    bench.controls["SIM-01"].receipts[shared_req] = ActionRecord(
        request_id=shared_req,
        right_number=1,
        right_kind=RightKind.MANUAL,
        channel=Channel.LIGHT,
        planned_level=50,
        confirmed_level=50,
        state=ActionState.CONFIRMED,
        trigger="manual",
        experiment_id="exp-alice-s1",
        stage_id=stage_a,
        operator="alice",
        created_at=bench.clock.now(),
        confirmed_at=bench.clock.now(),
    )
    bench.controls["SIM-03"].receipts[shared_req] = ActionRecord(
        request_id=shared_req,
        right_number=2,
        right_kind=RightKind.MANUAL,
        channel=Channel.FAN,
        planned_level=4,
        confirmed_level=4,
        state=ActionState.CONFIRMED,
        trigger="manual",
        experiment_id="exp-bob-s3",
        stage_id=stage_b,
        operator="bob",
        created_at=bench.clock.now(),
        confirmed_at=bench.clock.now(),
    )

    # Alice gets her SIM-01 receipt; Bob gets his SIM-03 receipt (not shadowed by SIM-01!)
    ra = alice.get(f"/wb/receipts/{shared_req}")
    rb = bob.get(f"/wb/receipts/{shared_req}")
    rc = carol.get(f"/wb/receipts/{shared_req}")
    assert ra.status_code == 200 and ra.json()["stage_id"] == stage_a
    assert rb.status_code == 200 and rb.json()["stage_id"] == stage_b
    assert rc.status_code == 404


# --- 7. Idempotent protocol deviation approval does not emit duplicate SSE ----------------------


def test_idempotent_deviation_approval_emits_sse_once(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice = bench.user("alice")
    pid, right = _seed_l2_project(bench, alice, "SIM-02")
    proto = make_protocol(
        project_id=pid,
        id="proto-idem",
        treatments=(
            Treatment(id="low", name="Low", factors={"light.ppfd": 200}),
            Treatment(id="high", name="High", factors={"light.ppfd": 350}),
        ),
    )
    res_dev = asyncio.run(
        bench.model_actions.execute_agent_setpoint(
            authority=bench.authorities["SIM-02"],
            right_number=right.number,
            driver=bench.drivers["SIM-02"],
            target=SetpointTarget(variable="light.ppfd", value=300.0, reason="Test"),
            actor=Actor(kind="model", id="controller"),
            task_id="t-dev",
            run_id="run-l2-1",
            protocol=proto,
        )
    )
    assert res_dev.deviation is not None
    did = res_dev.deviation.deviation_id

    before = bench.router.events.latest_seq()
    r1 = bench.post(alice, f"/wb/projects/{pid}/deviations/{did}/approve", {"note": "ok"})
    assert r1.status_code == 200
    after_first = bench.router.events.latest_seq()
    assert after_first > before

    r2 = bench.post(alice, f"/wb/projects/{pid}/deviations/{did}/approve", {"note": "ok again"})
    assert r2.status_code == 200
    assert bench.router.events.latest_seq() == after_first
