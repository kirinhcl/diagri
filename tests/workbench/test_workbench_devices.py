"""The manual device panel's routes of the multi-user workbench (design 2026-12-07)."""

import asyncio

import pytest
from workbench_support import Bench

from growbridge.archive.models import LEVEL_RANGES, Channel
from growbridge.ports import Capabilities
from growbridge.workbench.auth import SESSION_SECONDS
from growbridge.workbench.devices import PumpIn

# the production tent: O1 light power (switched with the light), O2 exhaust, O3 fan, O4 pump
CAPABILITIES = Capabilities(
    version="v",
    sensors={},
    level_ranges=dict(LEVEL_RANGES),
    outlets={Channel.LIGHT: 1, Channel.EXHAUST: 2, Channel.FAN: 3, Channel.PUMP: 4},
    light_power_outlet=1,
)
BASE = "/wb/greenhouses/gh-01"
VIEW_KEYS = {
    "greenhouse_id",
    "mode",
    "refusal",
    "session",
    "stage_id",
    "state",
    "state_error",
    "outlets",
    "ranges",
    "min_running_levels",
    "max_pump_seconds",
    "pump_cooldown_seconds",
    "protected",
    "actions",
}


@pytest.fixture
def bench(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    for name, role in (("alice", "user"), ("bob", "user"), ("root", "admin")):
        bench.user(name, role)
    bench.lock("alice", "gh-01", "gh-02")
    bench.control.capabilities = lambda: CAPABILITIES
    return bench


def view(client) -> dict:
    reply = client.get(f"{BASE}/devices")
    assert reply.status_code == 200, reply.text
    return reply.json()


def reason(reply) -> str:
    return reply.json()["detail"]["reason"]


def take(bench, client) -> dict:
    reply = bench.post(client, f"{BASE}/hand")
    assert reply.status_code == 200, reply.text
    return reply.json()["session"]


def endpoint(bench, path: str):
    return next(route.endpoint for route in bench.router.routes if route.path == path)


def test_devices_view_closed_until_taken(bench):
    body = view(bench.user("alice"))

    assert set(body) == VIEW_KEYS
    assert body["mode"] == "closed" and body["refusal"]["reason"] == "hand_not_taken"
    assert body["session"] is None and body["actions"] == [] and body["state_error"] is None
    assert [(o["number"], o["role"], o["channel"]) for o in body["outlets"]] == [
        (1, "with_light", "light"),
        (2, "switch", "exhaust"),
        (3, "switch", "fan"),
        (4, "pump", "pump"),
        (5, "none", None),
    ]
    assert body["ranges"] == {"light": [0, 100], "exhaust": [0, 100], "fan": [0, 10]}
    assert body["max_pump_seconds"] == bench.settings.max_pump_seconds
    assert body["min_running_levels"] == {}
    assert body["protected"] == []


def test_the_view_states_the_controllers_running_minimum(bench):
    """The panel keeps the exhaust slider off 1-24 (design 2026-12-07-exhaust-minimum)."""
    minimum = CAPABILITIES.model_copy(update={"min_running_levels": {Channel.EXHAUST: 25}})
    bench.control.capabilities = lambda: minimum

    assert view(bench.user("alice"))["min_running_levels"] == {"exhaust": 25}


def test_only_the_holder_and_administrators_read_the_panel(bench):
    assert bench.user("bob").get(f"{BASE}/devices").status_code == 403

    assert view(bench.user("root"))["refusal"]["reason"] == "greenhouse_not_held"


def test_a_login_covers_taking_the_device_for_the_whole_session(bench):
    alice = bench.user("alice")
    bench.clock.advance(SESSION_SECONDS - 1)

    reply = bench.post(alice, f"{BASE}/hand")

    assert reply.status_code == 200, reply.text
    assert bench.hand.open_session("SIMULATED") is not None


def test_level_outlet_and_pump_off_round_trip(bench):
    alice = bench.user("alice")
    session = take(bench, alice)

    level = bench.post(
        alice,
        f"{BASE}/devices/level/light",
        {"level": 40, "request_id": "hand-req-001", "note": "dim"},
    )
    outlet = bench.post(
        alice, f"{BASE}/devices/outlet/2", {"on": False, "request_id": "hand-req-002"}
    )
    off = bench.post(alice, f"{BASE}/devices/pump/off", {"request_id": "hand-req-003"})

    assert [reply.status_code for reply in (level, outlet, off)] == [200, 200, 200]
    assert level.json()["trigger"] == f"hand:{session['session_id']}: dim"
    assert (outlet.json()["outlet"], outlet.json()["channel"]) == (2, "exhaust")
    body = view(alice)
    assert (body["mode"], body["refusal"]) == ("hand", None)
    assert body["session"]["session_id"] == session["session_id"]
    assert [action["request_id"] for action in body["actions"]] == [
        "hand-req-003",
        "hand-req-002",
        "hand-req-001",
    ]


def test_a_level_outside_its_range_is_refused(bench):
    alice = bench.user("alice")
    take(bench, alice)

    reply = bench.post(
        alice, f"{BASE}/devices/level/fan", {"level": 11, "request_id": "hand-req-004"}
    )

    assert reply.status_code == 422 and reason(reply) == "level_out_of_range"
    assert bench.control.submitted == []


def test_the_pump_has_no_level_route(bench):
    alice = bench.user("alice")
    take(bench, alice)

    reply = bench.post(
        alice, f"{BASE}/devices/level/pump", {"level": 1, "request_id": "hand-req-005"}
    )

    assert reply.status_code == 422 and bench.control.submitted == []


def test_pump_needs_the_on_site_entry(bench):
    alice = bench.user("alice")
    take(bench, alice)
    assert bench.login(bench.overlay, "alice").status_code == 200
    body = {"seconds": 2, "request_id": "hand-pump-001"}

    remote = bench.post(bench.overlay, f"{BASE}/devices/pump", body)
    on_site = bench.post(alice, f"{BASE}/devices/pump", body)

    assert remote.status_code == 403 and reason(remote) == "onsite_only"
    assert on_site.status_code == 200, on_site.text
    assert [(request.request_id, seconds) for request, seconds in bench.control.irrigated] == [
        ("hand-pump-001", 2)
    ]


def test_a_model_token_is_refused_everywhere(bench):
    take(bench, bench.user("alice"))
    model = Bench.model()
    writes = {
        f"{BASE}/hand": {},
        f"{BASE}/hand/back": {},
        f"{BASE}/devices/level/light": {"level": 5, "request_id": "model-req-01"},
        f"{BASE}/devices/outlet/2": {"on": True, "request_id": "model-req-02"},
        f"{BASE}/devices/pump/off": {"request_id": "model-req-03"},
        f"{BASE}/devices/pump": {"seconds": 1, "request_id": "model-req-04"},
    }

    assert bench.lan.get(f"{BASE}/devices", headers=model).status_code == 403
    for path, body in writes.items():
        assert bench.post(bench.lan, path, body, headers=model).status_code == 403, path
    assert bench.control.submitted == [] and bench.control.irrigated == []
    assert bench.hand.open_session("SIMULATED") is not None


def test_write_after_hand_back_is_refused(bench):
    alice = bench.user("alice")
    take(bench, alice)

    back = bench.post(alice, f"{BASE}/hand/back")
    reply = bench.post(
        alice, f"{BASE}/devices/level/light", {"level": 5, "request_id": "hand-req-006"}
    )

    assert back.status_code == 200 and back.json()["session"]["end_reason"] == "hand_back"
    assert reason(reply) == "hand_not_taken" and bench.control.submitted == []
    assert view(alice)["mode"] == "closed"


def test_a_running_stage_closes_the_panel_and_a_takeover_opens_it(bench):
    bench.pending_as("alice")
    alice = bench.user("alice")
    bench.approve(alice)
    assert bench.post(alice, "/wb/stages/stage-1/start").status_code == 200
    closed = view(alice)
    assert bench.post(alice, "/wb/stages/stage-1/takeover").status_code == 200

    reply = bench.post(
        alice, f"{BASE}/devices/level/fan", {"level": 4, "request_id": "hand-req-007"}
    )

    assert (closed["mode"], closed["refusal"]["reason"]) == ("closed", "devices_stage_running")
    assert closed["stage_id"] == "stage-1"
    assert reply.status_code == 200 and reply.json()["trigger"] == "manual"
    assert (view(alice)["mode"], view(alice)["stage_id"]) == ("takeover", "stage-1")


async def test_pump_run_survives_a_client_disconnect(bench):
    session = await bench.hand.take("gh-01", bench.actor("alice"))
    gate = asyncio.Event()
    real = bench.control.irrigate

    async def held(request, seconds, planned=False):
        await gate.wait()
        return await real(request, seconds, planned)

    bench.control.irrigate = held
    run = endpoint(bench, "/wb/greenhouses/{greenhouse_id}/devices/pump")
    body = PumpIn(seconds=2, request_id="hand-pump-002")
    request = asyncio.create_task(run(greenhouse_id="gh-01", body=body, actor=bench.actor("alice")))
    for _ in range(5):
        await asyncio.sleep(0)

    request.cancel()  # the browser went away
    gate.set()
    for _ in range(100):
        await asyncio.sleep(0)

    assert bench.control.receipt("hand-pump-002") is not None
    assert [action.request_id for action in bench.hand.recent_actions(session.session_id)] == [
        "hand-pump-002"
    ]


def test_routes_absent_without_multi_user(tmp_path):
    bench = Bench(tmp_path)
    alice = bench.user("alice")

    assert alice.get(f"{BASE}/devices").status_code == 404
    assert bench.post(alice, f"{BASE}/hand").status_code == 404


def test_the_greenhouse_row_says_tests_wait_for_the_hand_back(bench):
    alice = bench.user("alice")

    def test_state():
        rows = alice.get("/wb/greenhouses").json()["greenhouses"]
        row = next(r for r in rows if r["id"] == "gh-01")
        return row["testable"], row["test_by_hand"]

    assert test_state() == (True, False)

    take(bench, alice)

    assert test_state() == (False, True)
