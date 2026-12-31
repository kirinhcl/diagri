"""Wave 4A integration tests:
1. Multi-user 2+4 6-chamber DeviceCell routing & isolation (no single-device not_local limit
   for local DeviceCells; remote/unattached chambers still refused).
2. L2 AI setpoint audit, post-hoc review, 30-min undo window, 8-item cap, operator-signed
   one-click undo (+ conflict force-undo), protocol deviation approval, and atomic human
   takeover / handback with SSE event emission.
3. Harness & TeamSpec view and project-owner switching (classic-5, research-8,
   steward-per-chamber; builtin, scripted, claude-agent-sdk; L0/L1/L2, L3 refused).
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from vocab_support import TEST_CATALOG
from workbench_support import (
    FAST_SCRYPT,
    LAN_HOST,
    LAN_PORT,
    MAIN_PORT,
    OVERLAY_HOST,
    ROLE_TOKENS,
    SECRET,
    RecordingControl,
    Sleeper,
)

from growbridge.agents.budget import CallBudget
from growbridge.agents.conversation import ConversationLog
from growbridge.api import create_app
from growbridge.archive.db import Database
from growbridge.archive.models import (
    AuthorityLevel,
    SampleRecord,
    Treatment,
)
from growbridge.archive.store import Archive
from growbridge.config import DeviceConfig, Greenhouse, Settings
from growbridge.control.agent_authority import (
    AgentAuthorityService,
    ChamberAssignment,
    ChamberDelegation,
    VariableSoftBound,
)
from growbridge.control.driver import SetpointTarget
from growbridge.control.ledger import Ledger as ControlLedger
from growbridge.observer.alerts import AlertBook
from growbridge.observer.device_notes import DeviceNotes
from growbridge.ports import Actor
from growbridge.sim.chamber_driver import SimulatedChamberDriver
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_protocol, make_safety
from growbridge.workbench.api import create_workbench
from growbridge.workbench.auth import Operators
from growbridge.workflow.access import Access
from growbridge.workflow.device_test import DeviceTests
from growbridge.workflow.hand_control import HandControl
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.model_actions import UNDO_WINDOW_SECONDS, ModelActionLedger
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.tasks import TaskBoard


class MultiChamberBench:
    """Six local simulated DeviceCells + one remote greenhouse (gh-07) with two operators."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.clock = FakeClock(1_800_000_000.0)
        self.db = Database(tmp_path / "workbench.sqlite3")
        self.local_ids = tuple(f"SIM-{i:02d}" for i in range(1, 7))
        self.greenhouses = [
            *(
                Greenhouse(id=f"gh-{i:02d}", name=f"Chamber {i}", device_id=f"SIM-{i:02d}")
                for i in range(1, 7)
            ),
            Greenhouse(id="gh-07", name="Remote Chamber 7", device_id="REMOTE-07"),
        ]
        self.settings = Settings(
            device="SIM-01",
            devices=[DeviceConfig(id=dev, kind="simulated") for dev in self.local_ids],
            greenhouses=self.greenhouses,
            token="t" * 32,
            data_dir=tmp_path,
            port=MAIN_PORT,
            lan_port=LAN_PORT,
            auto_research=True,
            multi_user=True,
            lan_hosts=[LAN_HOST],
            overlay_hosts=[OVERLAY_HOST],
        )
        self.controls: dict[str, RecordingControl] = {
            dev: RecordingControl(self.clock) for dev in self.local_ids
        }
        self.primary_control = self.controls["SIM-01"]
        self.workflow = WorkflowService(
            self.db,
            self.clock,
            self.primary_control,
            check_treatments=False,
            catalog=TEST_CATALOG,
        )
        for dev, ctrl in self.controls.items():
            self.workflow.register_device(dev, ctrl, default=(dev == "SIM-01"))
        self.archive = Archive(self.db, tmp_path / "archive", self.clock)
        self.alerts = AlertBook(self.db, self.clock, "SIM-01")
        self.notes = DeviceNotes(self.db, self.clock)
        self.tasks = TaskBoard(self.db, self.clock)
        self.budget = CallBudget(self.db, self.clock)
        self.operators = Operators(self.db, self.clock, scrypt_n=FAST_SCRYPT)
        self.conversation = ConversationLog(self.db, self.clock)

        registry = self.settings.greenhouse_registry()
        self.locks = GreenhouseLocks(
            self.db,
            self.clock,
            registry,
            self.workflow.store,
            self.primary_control,
            self.workflow.control_for,
        )
        self.access = Access(
            self.workflow.store,
            self.locks,
            self.settings.device,
            local_devices=self.settings.device_ids,
        )
        self.workflow.access = self.access
        self.sleeper = Sleeper()
        self.tests = DeviceTests(
            self.db,
            self.clock,
            self.primary_control,
            self.locks,
            self.access,
            self.workflow.store,
            None,
            sleep=self.sleeper,
            max_pump_seconds=self.settings.max_pump_seconds,
            control_for=self.workflow.control_for,
        )
        self.hand = HandControl(
            self.db,
            self.clock,
            self.primary_control,
            self.locks,
            self.access,
            self.workflow.store,
            None,
            control_for=self.workflow.control_for,
        )
        self.hand.tests = self.tests
        self.locks.tests = self.workflow.device_tests = self.tests
        self.locks.hand = self.tests.hand = self.workflow.hand_control = self.hand

        # Real L2 simulated drivers, authorities, and ModelActionLedger
        self.autonomy_flags: dict[str, bool] = {}
        self.ctrl_ledgers: dict[str, ControlLedger] = {}
        self.authorities: dict[str, AgentAuthorityService] = {}
        self.drivers: dict[str, SimulatedChamberDriver] = {}
        for dev in self.local_ids:
            cdb = Database(tmp_path / f"ctrl-{dev}.sqlite3")
            ledger = ControlLedger(cdb)
            self.ctrl_ledgers[dev] = ledger
            self.authorities[dev] = AgentAuthorityService(
                ledger,
                self.clock,
                autonomy_check=lambda pid: self.autonomy_flags.get(pid, False),
            )
            self.drivers[dev] = SimulatedChamberDriver(chamber_id=dev, clock=self.clock)

        self.model_actions = ModelActionLedger(
            self.db,
            self.clock,
            autonomy_check=lambda pid: self.autonomy_flags.get(pid, False),
            access=self.access,
        )
        self.router = create_workbench(
            self.workflow,
            self.primary_control,
            self.archive,
            self.operators,
            self.settings,
            ROLE_TOKENS,
            alerts=self.alerts,
            tasks=self.tasks,
            budget=self.budget,
            conversation=self.conversation,
            access=self.access,
            locks=self.locks,
            notes=self.notes,
            tests=self.tests,
            hand=self.hand,
            model_actions=self.model_actions,
            authorities=self.authorities,
            drivers=self.drivers,
        )
        self.app = create_app(self.settings, bridge=object(), workbench=self.router)
        self.lan = TestClient(self.app, base_url=f"http://{LAN_HOST}:{LAN_PORT}")
        self._clients: dict[str, TestClient] = {}

    def user(self, name: str, role: str = "user") -> TestClient:
        if name not in self._clients:
            self.operators.add(name, SECRET, role=role)
            client = TestClient(self.app, base_url=f"http://{LAN_HOST}:{LAN_PORT}")
            headers = {"origin": f"http://{LAN_HOST}:{LAN_PORT}", "x-growbridge-ui": "1"}
            resp = client.post("/wb/login", json={"name": name, "secret": SECRET}, headers=headers)
            assert resp.status_code == 200, resp.text
            self._clients[name] = client
        return self._clients[name]

    def post(self, client: TestClient, path: str, body: dict | None = None):
        headers = {"origin": f"http://{LAN_HOST}:{LAN_PORT}", "x-growbridge-ui": "1"}
        return client.post(path, json=body or {}, headers=headers)

    def add_sample(self, device_id: str, at: float, temp: float, humi: float = 60.0) -> None:
        self.archive.append_sample(
            SampleRecord(
                id=f"samp-{device_id}-{int(at)}",
                experiment_id=None,
                stage_id=None,
                device_id=device_id,
                captured_at=at,
                received_at=at,
                clock_synced=True,
                data={
                    "sensor": {"temp": temp, "humi": humi, "co2": 500},
                    "light": {"level": 40, "on": 1},
                    "blower": {"level": 20, "on": 1},
                    "fan": {"level": 2, "on": 1},
                    "outlet": {"O4": {"on": 0}},
                },
            )
        )


def _setup_2_plus_4(tmp_path) -> MultiChamberBench:
    bench = MultiChamberBench(tmp_path)
    alice = bench.user("alice")
    bob = bench.user("bob")
    bench.user("root", "admin")
    assert (
        bench.post(
            alice, "/wb/greenhouses/lock", {"greenhouse_ids": ["gh-01", "gh-02"]}
        ).status_code
        == 200
    )
    assert (
        bench.post(
            bob,
            "/wb/greenhouses/lock",
            {"greenhouse_ids": ["gh-03", "gh-04", "gh-05", "gh-06", "gh-07"]},
        ).status_code
        == 200
    )
    return bench


# --- 1. Multi-device 2+4 DeviceCell routing & strict isolation ----------------------------------


def test_multidevice_2_plus_4_chambers_controlled_and_isolated(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice, bob, root = bench.user("alice"), bench.user("bob"), bench.user("root", "admin")

    # Greenhouses list marks all 6 local DeviceCells as controlled, remote gh-07 as False
    rows = {r["id"]: r for r in alice.get("/wb/greenhouses").json()["greenhouses"]}
    assert [rows[f"gh-{i:02d}"]["controlled"] for i in range(1, 7)] == [True] * 6
    assert rows["gh-07"]["controlled"] is False

    # Alice can read/control/test/pump-off/notes/safety on BOTH gh-01 and gh-02 (no not_local!)
    for gh_id, dev_id in (("gh-01", "SIM-01"), ("gh-02", "SIM-02")):
        dev_resp = alice.get(f"/wb/greenhouses/{gh_id}/devices")
        assert dev_resp.status_code == 200 and dev_resp.json()["state"] is not None
        assert bench.post(alice, f"/wb/greenhouses/{gh_id}/hand").status_code == 200
        lvl = bench.post(
            alice,
            f"/wb/greenhouses/{gh_id}/devices/level/light",
            {"level": 55, "request_id": f"req-{gh_id}-lvl"},
        )
        assert lvl.status_code == 200, lvl.text
        assert bench.controls[dev_id].submitted[-1].request_id == f"req-{gh_id}-lvl"
        assert bench.post(alice, f"/wb/greenhouses/{gh_id}/hand/back").status_code == 200

        # Device test works on non-primary local chamber gh-02 too
        tested = bench.post(alice, f"/wb/greenhouses/{gh_id}/test/light")
        assert tested.status_code == 200, tested.text
        assert tested.json()["result"] == "restored"

        # Operator pump-off routes to that exact DeviceCell
        poff = bench.post(
            alice, f"/wb/greenhouses/{gh_id}/devices/pump/off", {"request_id": f"poff-{gh_id}"}
        )
        assert poff.status_code == 200, poff.text

        # Notes & safety work per chamber
        assert (
            bench.post(alice, f"/wb/devices/{dev_id}/notes", {"text": f"note-{dev_id}"}).status_code
            == 200
        )
        assert (
            alice.get(f"/wb/devices/{dev_id}/notes").json()["notes"][0]["text"] == f"note-{dev_id}"
        )
        safety_cfg = make_safety(version=1).model_dump(mode="json")
        assert (
            bench.post(
                alice, "/wb/safety/approve", {"config": safety_cfg, "greenhouse_id": gh_id}
            ).status_code
            == 200
        )
        assert alice.get(f"/wb/safety?greenhouse_id={gh_id}").json()["highest_version"] == 1

    # Bob can operate all 4 of his local chambers gh-03..gh-06
    for idx in range(3, 7):
        gh_id, dev_id = f"gh-{idx:02d}", f"SIM-{idx:02d}"
        assert bench.post(bob, f"/wb/greenhouses/{gh_id}/hand").status_code == 200
        lvl = bench.post(
            bob,
            f"/wb/greenhouses/{gh_id}/devices/level/fan",
            {"level": 4, "request_id": f"req-{gh_id}-fan"},
        )
        assert lvl.status_code == 200
        assert bench.controls[dev_id].submitted[-1].request_id == f"req-{gh_id}-fan"
        assert bench.post(bob, f"/wb/greenhouses/{gh_id}/hand/back").status_code == 200
        assert bench.post(bob, f"/wb/greenhouses/{gh_id}/test/fan").status_code == 200
        assert (
            bench.post(
                bob, f"/wb/greenhouses/{gh_id}/devices/pump/off", {"request_id": f"poff-{gh_id}"}
            ).status_code
            == 200
        )

    # Remote / unattached gh-07 is STILL refused with devices_not_local / device_test_not_local
    assert (
        bench.post(bob, "/wb/greenhouses/gh-07/hand").json()["detail"]["reason"]
        == "devices_not_local"
    )
    assert (
        bench.post(bob, "/wb/greenhouses/gh-07/test/light").json()["detail"]["reason"]
        == "device_test_not_local"
    )
    assert (
        bench.post(
            bob, "/wb/greenhouses/gh-07/devices/pump/off", {"request_id": "poff-gh07"}
        ).json()["detail"]["reason"]
        == "devices_not_local"
    )
    assert (
        bob.get("/wb/environment?greenhouse_id=gh-07").json()["detail"]["reason"]
        == "devices_not_local"
    )

    # Strict cross-user isolation: Alice cannot touch any of Bob's 4 chambers (gh-03..gh-06)
    for idx in range(3, 7):
        gh_id, dev_id = f"gh-{idx:02d}", f"SIM-{idx:02d}"
        assert alice.get(f"/wb/greenhouses/{gh_id}/devices").status_code == 403
        assert bench.post(alice, f"/wb/greenhouses/{gh_id}/hand").status_code == 403
        assert bench.post(alice, f"/wb/greenhouses/{gh_id}/test/light").status_code == 403
        assert (
            bench.post(
                alice,
                f"/wb/greenhouses/{gh_id}/devices/pump/off",
                {"request_id": f"poff-x-{gh_id}"},
            ).status_code
            == 403
        )
        assert alice.get(f"/wb/environment?greenhouse_id={gh_id}").status_code == 403
        assert alice.get(f"/wb/devices/{dev_id}/notes").status_code == 403
        assert alice.get(f"/wb/safety?greenhouse_id={gh_id}").status_code == 403

    # Samples are isolated per DeviceCell in /wb/environment and /wb/projects/{id}/agents
    bench.clock.advance(10)
    now = bench.clock.now()
    for idx in range(1, 7):
        bench.add_sample(f"SIM-{idx:02d}", now, temp=20.0 + idx)

    env1 = alice.get("/wb/environment?greenhouse_id=gh-01").json()
    env2 = alice.get("/wb/environment?greenhouse_id=gh-02").json()
    assert env1["device_id"] == "SIM-01" and env1["latest"]["sensors"]["temp"] == 21.0
    assert env2["device_id"] == "SIM-02" and env2["latest"]["sensors"]["temp"] == 22.0

    # Bob without query param gets his first locally held chamber (SIM-03), NOT Alice's SIM-01!
    bob_default = bob.get("/wb/environment").json()
    assert bob_default["device_id"] == "SIM-03" and bob_default["latest"]["sensors"]["temp"] == 23.0
    env6 = bob.get("/wb/environment?greenhouse_id=gh-06").json()
    assert env6["device_id"] == "SIM-06" and env6["latest"]["sensors"]["temp"] == 26.0

    # Admin sees all chambers' receipts & environments
    assert (
        root.get("/wb/environment?greenhouse_id=gh-06").json()["latest"]["sensors"]["temp"] == 26.0
    )
    assert root.get("/wb/receipts/req-gh-02-lvl").status_code == 200
    assert root.get("/wb/receipts/req-gh-06-fan").status_code == 200

    # Agents status cards expose live readings for ALL of Alice's 2 chambers, never Bob's 4
    pid_a = bench.post(alice, "/wb/projects", {"name": "Alice Lab"}).json()["project_id"]
    agents_a = alice.get(f"/wb/projects/{pid_a}/agents").json()
    devs_a = {c["device_id"]: c for c in agents_a["chambers"]}
    assert set(devs_a) == {"SIM-01", "SIM-02"}
    assert devs_a["SIM-01"]["latest"]["sensors"]["temp"] == 21.0
    assert devs_a["SIM-02"]["latest"]["sensors"]["temp"] == 22.0


# --- 2. L2 AI setpoint audit, review, one-click undo, deviations, takeover & handback -----------


def _seed_l2_project(bench: MultiChamberBench, client: TestClient, device_id: str = "SIM-02"):
    pid = bench.post(client, "/wb/projects", {"name": "L2 Sim Project"}).json()["project_id"]
    bench.autonomy_flags[pid] = True
    auth = bench.authorities[device_id]
    auth.assign_chamber(ChamberAssignment(device_id=device_id, project_id=pid))
    delegation = ChamberDelegation(
        project_id=pid,
        device_id=device_id,
        authority_level=AuthorityLevel.L2,
        soft_bounds={
            "air.temperature": VariableSoftBound(
                variable="air.temperature", soft_min=20.0, soft_max=24.0
            ),
            "air.humidity": VariableSoftBound(
                variable="air.humidity", soft_min=55.0, soft_max=65.0
            ),
            "light.ppfd": VariableSoftBound(variable="light.ppfd", soft_min=200.0, soft_max=350.0),
        },
    )
    right = auth.grant_agent_right(
        project_id=pid,
        delegation=delegation,
        driver=bench.drivers[device_id],
        agent_role="controller",
        run_id="run-l2-1",
        expires_at=bench.clock.now() + 3600.0,
        role_holds_chamber_right=True,
    )
    return pid, right


def test_l2_audit_review_undo_deviation_and_takeover_flow(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice, bob = bench.user("alice"), bench.user("bob")
    pid, right = _seed_l2_project(bench, alice, "SIM-02")
    driver = bench.drivers["SIM-02"]
    auth = bench.authorities["SIM-02"]
    model_actor = Actor(kind="model", id="controller")

    # Seed protocol with light.ppfd as a treatment factor
    proto = make_protocol(
        project_id=pid,
        id="proto-l2",
        treatments=(
            Treatment(id="low", name="Low", factors={"light.ppfd": 200}),
            Treatment(id="high", name="High", factors={"light.ppfd": 350}),
        ),
    )

    # Execute an out-of-scope L2 edit on air.temperature (22 -> 24.4, soft max is 24.0)
    res_oos = asyncio.run(
        bench.model_actions.execute_agent_setpoint(
            authority=auth,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="air.temperature", value=24.4, reason="Heat boost test"),
            actor=model_actor,
            task_id="task-1",
            run_id="run-l2-1",
            team_spec="research-8",
        )
    )
    assert res_oos.action.out_of_scope is True

    # Execute a treatment-factor edit on light.ppfd -> records ProtocolDeviation
    res_dev = asyncio.run(
        bench.model_actions.execute_agent_setpoint(
            authority=auth,
            right_number=right.number,
            driver=driver,
            target=SetpointTarget(variable="light.ppfd", value=300.0, reason="Adjust canopy light"),
            actor=model_actor,
            task_id="task-2",
            run_id="run-l2-1",
            protocol=proto,
        )
    )
    assert res_dev.deviation is not None

    # Advance 5 minutes inside the 30-min undo window
    bench.clock.advance(300.0)

    # GET /wb/projects/{pid}/model-actions shows out_of_scope, remaining window, deviation, rights
    audit = alice.get(f"/wb/projects/{pid}/model-actions").json()
    assert audit["unreviewed_out_of_scope_count"] == 1
    assert audit["max_unreviewed_out_of_scope"] == 8
    assert audit["out_of_scope_paused"] is False
    by_id = {a["action_id"]: a for a in audit["actions"]}
    oos_view = by_id[res_oos.action.action_id]
    assert oos_view["out_of_scope"] is True
    assert oos_view["within_undo_window"] is True
    assert oos_view["undo_remaining_seconds"] == pytest.approx(UNDO_WINDOW_SECONDS - 300.0)
    assert oos_view["can_undo"] is True and oos_view["can_review"] is True
    assert len(audit["deviations"]) == 1
    assert audit["deviations"][0]["conclusion_label"] == "exploratory"
    sim2_gov = next(c for c in audit["chambers"] if c["device_id"] == "SIM-02")
    assert sim2_gov["active_agent_rights"] == [right.number]
    assert sim2_gov["taken_over"] is False

    # Bob cannot read or mutate Alice's L2 actions, deviations, or chambers
    assert bob.get(f"/wb/projects/{pid}/model-actions").status_code == 409
    assert (
        bench.post(
            bob, f"/wb/projects/{pid}/model-actions/{res_oos.action.action_id}/undo", {}
        ).status_code
        == 409
    )
    assert (
        bench.post(
            bob,
            f"/wb/projects/{pid}/model-actions/{res_oos.action.action_id}/review",
            {"decision": "approve"},
        ).status_code
        == 409
    )
    assert bench.post(bob, f"/wb/projects/{pid}/chambers/SIM-02/takeover", {}).status_code == 409

    # Model role token is refused with 403 model_role
    assert (
        bench.lan.get(
            f"/wb/projects/{pid}/model-actions",
            headers={"authorization": f"Bearer {ROLE_TOKENS['planner']}"},
        ).status_code
        == 403
    )

    # Conflict check on undo: external change returns 409 with current diff,
    # then force=True succeeds and records a NEW operator-signed undo action + emits SSE!
    asyncio.run(
        driver.apply_setpoint(
            SetpointTarget(variable="air.temperature", value=24.2, reason="drift")
        )
    )
    conflict = bench.post(
        alice,
        f"/wb/projects/{pid}/model-actions/{res_oos.action.action_id}/undo",
        {"reason": "revert"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["reason"] == "device_differs_from_run_sheet"
    assert conflict.json()["detail"]["params"]["diffs"][0]["current"] == pytest.approx(24.2)

    seq_before = bench.router.events.latest_seq()
    undone = bench.post(
        alice,
        f"/wb/projects/{pid}/model-actions/{res_oos.action.action_id}/undo",
        {"reason": "force revert to baseline", "force": True},
    )
    assert undone.status_code == 200, undone.text
    undo_body = undone.json()
    assert undo_body["original_action"]["review_state"] == "reverted"
    assert undo_body["undo_action"]["kind"] == "undo"
    assert undo_body["undo_action"]["signed_by_operator"] == "alice"
    assert undo_body["unreviewed_out_of_scope_count"] == 0
    assert asyncio.run(driver.read()).setpoints["air.temperature"] == pytest.approx(
        res_oos.action.previous_value
    )
    new_events = bench.router.events.after(seq_before, project_id=pid)
    assert any(ev.event_type == "action.reverted" for ev in new_events)

    # Approve protocol deviation
    dev_id = res_dev.deviation.deviation_id
    approved_dev = bench.post(
        alice, f"/wb/projects/{pid}/deviations/{dev_id}/approve", {"note": "accepted"}
    )
    assert approved_dev.status_code == 200
    assert approved_dev.json()["deviation"]["approved_by"] == "alice"

    # Human takeover atomically revokes active RightKind.AGENT right, emits chamber.takeover SSE,
    # and locks out re-grant until explicit handback!
    seq_tk = bench.router.events.latest_seq()
    tk = bench.post(
        alice, f"/wb/projects/{pid}/chambers/SIM-02/takeover", {"reason": "check sensor"}
    )
    assert tk.status_code == 200, tk.text
    assert tk.json()["taken_over"] is True
    assert tk.json()["revoked_agent_rights"] == [right.number]
    assert auth.active_agent_right("SIM-02") is None
    assert auth.is_taken_over("SIM-02") is True
    tk_events = bench.router.events.after(seq_tk, project_id=pid)
    assert any(ev.event_type == "chamber.takeover" and ev.needs_you for ev in tk_events)

    # Handback explicitly restores eligibility and emits chamber.takeover (needs_you=False)
    hb = bench.post(alice, f"/wb/projects/{pid}/chambers/SIM-02/handback", {})
    assert hb.status_code == 200 and hb.json()["taken_over"] is False
    assert auth.is_taken_over("SIM-02") is False


def test_l2_review_clears_8_item_unreviewed_pause(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice = bench.user("alice")
    pid, right = _seed_l2_project(bench, alice, "SIM-01")
    driver = bench.drivers["SIM-01"]
    auth = bench.authorities["SIM-01"]
    model_actor = Actor(kind="model", id="controller")

    action_ids = []
    for i in range(8):
        bench.clock.advance(5)
        res = asyncio.run(
            bench.model_actions.execute_agent_setpoint(
                authority=auth,
                right_number=right.number,
                driver=driver,
                target=SetpointTarget(
                    variable="air.temperature", value=25.0 + 0.1 * i, reason=f"step {i}"
                ),
                actor=model_actor,
                task_id=f"t-{i}",
                run_id="run-l2-1",
            )
        )
        action_ids.append(res.action.action_id)

    before = alice.get(f"/wb/projects/{pid}/model-actions").json()
    assert before["unreviewed_out_of_scope_count"] == 8
    assert before["out_of_scope_paused"] is True

    reviewed = bench.post(
        alice,
        f"/wb/projects/{pid}/model-actions/{action_ids[0]}/review",
        {"decision": "approve", "note": "looks good"},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["unreviewed_out_of_scope_count"] == 7
    assert reviewed.json()["out_of_scope_paused"] is False


# --- 3. Harness & TeamSpec switching ------------------------------------------------------------


def test_harness_and_team_spec_view_switch_and_permissions(tmp_path):
    bench = _setup_2_plus_4(tmp_path)
    alice, bob, root = bench.user("alice"), bench.user("bob"), bench.user("root", "admin")
    pid = bench.post(alice, "/wb/projects", {"name": "Harness Project"}).json()["project_id"]

    # Initial defaults
    initial = alice.get(f"/wb/projects/{pid}/harness")
    assert initial.status_code == 200, initial.text
    body = initial.json()
    assert body["current"]["team_spec"] == "classic-5"
    assert body["current"]["harness"] == "builtin"
    assert body["current"]["authority_level"] == "L0"
    assert body["can_switch"] is True
    assert {s["name"] for s in body["available_team_specs"]} == {
        "classic-5",
        "research-8",
        "steward-per-chamber",
    }
    assert {h["name"] for h in body["available_harnesses"]} >= {
        "builtin",
        "scripted",
        "claude-agent-sdk",
    }
    assert body["available_authority_levels"] == ["L0", "L1", "L2"]

    # Project owner switches to research-8 + claude-agent-sdk + L2
    seq_before = bench.router.events.latest_seq()
    switched = bench.post(
        alice,
        f"/wb/projects/{pid}/harness",
        {"team_spec": "research-8", "harness": "claude-agent-sdk", "authority_level": "L2"},
    )
    assert switched.status_code == 200, switched.text
    cur = switched.json()["current"]
    assert (cur["team_spec"], cur["harness"], cur["authority_level"], cur["mode"]) == (
        "research-8",
        "claude-agent-sdk",
        "L2",
        "concurrent_lanes",
    )
    assert any(
        ev.event_type == "bot.state" for ev in bench.router.events.after(seq_before, project_id=pid)
    )

    # Agents endpoint immediately reflects research-8 roles and harness metadata
    agents = alice.get(f"/wb/projects/{pid}/agents").json()
    assert agents["team_spec"] == "research-8"
    assert agents["harness"]["name"] == "claude-agent-sdk"
    assert agents["harness"]["autonomy_level"] == "L2"
    assert agents["harness"]["switchable"] is True
    roles = {c["role"]: c for c in agents["agents"]}
    assert (
        roles["controller"]["enabled"] is True
        and roles["controller"]["holds_chamber_right"] is True
    )
    assert roles["phenotyper"]["enabled"] is True
    assert roles["coordinator"]["enabled"] is True

    # Switching to steward-per-chamber updates lead role to chief
    steward = bench.post(
        alice,
        f"/wb/projects/{pid}/harness",
        {"team_spec": "steward-per-chamber", "harness": "scripted"},
    )
    assert steward.status_code == 200
    steward_agents = alice.get(f"/wb/projects/{pid}/agents").json()
    steward_roles = {c["role"]: c for c in steward_agents["agents"]}
    assert steward_roles["chief"]["is_lead"] is True
    assert steward_roles["steward"]["holds_chamber_right"] is True

    # L3 is unconditionally refused!
    l3 = bench.post(alice, f"/wb/projects/{pid}/harness", {"authority_level": "L3"})
    assert l3.status_code == 403 and l3.json()["detail"]["code"] == "model_role"

    # Invalid team_spec or harness is refused with param_not_in_choices
    bad_spec = bench.post(alice, f"/wb/projects/{pid}/harness", {"team_spec": "unknown-team"})
    assert (
        bad_spec.status_code == 403
        and bad_spec.json()["detail"]["reason"] == "param_not_in_choices"
    )
    bad_h = bench.post(alice, f"/wb/projects/{pid}/harness", {"harness": "unknown-harness"})
    assert bad_h.status_code == 403 and bad_h.json()["detail"]["reason"] == "param_not_in_choices"

    # Bob gets 409 record_not_found; admin sees can_switch=False and gets 403 not_owner on POST
    assert bob.get(f"/wb/projects/{pid}/harness").status_code == 409
    assert bench.post(bob, f"/wb/projects/{pid}/harness", {"harness": "builtin"}).status_code == 409
    admin_view = root.get(f"/wb/projects/{pid}/harness")
    assert admin_view.status_code == 200 and admin_view.json()["can_switch"] is False
    assert (
        bench.post(root, f"/wb/projects/{pid}/harness", {"harness": "builtin"}).json()["detail"][
            "code"
        ]
        == "not_owner"
    )
