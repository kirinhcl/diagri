"""``POST /wb/pump/off`` and the device panel's pump-off: who may, from where, in which state
(design 2026-12-22-operator-pump-off-always)."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from test_workbench_stages import act, running
from workbench_support import Bench

from growbridge.archive.models import Channel
from growbridge.ports import Denied
from growbridge.workbench.devices import PumpOffIn

PATH = "/wb/pump/off"
PANEL = "/wb/greenhouses/gh-01/devices/pump/off"
BODY = {"request_id": "pump-off-0001"}


@pytest.fixture
def many(tmp_path):
    """Several operators: alice holds gh-01 (this installation's) and gh-02; bob holds none."""
    bench = Bench(tmp_path, multi_user=True)
    for name, role in (("alice", "user"), ("bob", "user"), ("root", "admin")):
        bench.user(name, role)
    bench.lock("alice", "gh-01", "gh-02")
    yield bench
    bench.db.close()


def sent(bench) -> list[str]:
    return [entry[1] for entry in bench.control.log if entry[0] == "operator_pump_off"]


def detail(reply) -> dict:
    return reply.json()["detail"]


def anonymous(bench) -> TestClient:
    return TestClient(bench.app, base_url=str(bench.lan.base_url))


# --- one operator --------------------------------------------------------------------------------


def test_it_needs_no_stage_and_no_takeover(bench, operator):
    reply = bench.post(operator, PATH, BODY)

    assert reply.status_code == 200, reply.text
    record = reply.json()
    assert (record["state"], record["channel"], record["planned_level"]) == ("confirmed", "pump", 0)
    assert (record["right_number"], record["operator"]) == (0, "alice")
    assert (record["trigger"], record["stage_id"]) == ("operator", None)
    assert sent(bench) == ["pump-off-0001"] and bench.control.submitted == []


def test_during_a_running_stage_it_names_the_stage_and_leaves_it_running(bench, operator):
    running(bench, operator)
    rights = list(bench.control.grants)

    record = bench.post(operator, PATH, BODY).json()

    assert record["stage_id"] == "stage-1" and bench.state() == "running"
    assert bench.control.grants == rights and bench.control.handovers == []


def test_what_the_body_claims_does_not_count(bench, operator):
    claims = {"operator": "mallory", "channel": "light", "level": 100, "right_number": 7}

    record = bench.post(operator, PATH, {**BODY, **claims, "stage_id": "stage-9"}).json()

    assert (record["operator"], record["channel"], record["planned_level"]) == ("alice", "pump", 0)
    assert (record["right_number"], record["stage_id"]) == (0, None)


def test_it_works_on_the_remote_entry(bench, operator):
    assert bench.login(bench.overlay).status_code == 200

    assert bench.post(bench.overlay, PATH, BODY).status_code == 200


def test_a_model_token_and_a_stranger_are_refused(bench, operator):
    model = bench.post(anonymous(bench), PATH, BODY, headers=bench.model())
    stranger = bench.post(anonymous(bench), PATH, BODY)

    assert model.status_code == 403 and detail(model)["code"] == "model_role"
    assert stranger.status_code == 401 and sent(bench) == []


def test_a_request_from_another_page_is_refused(bench, operator):
    reply = operator.post(PATH, json=BODY, headers={"Origin": "http://elsewhere.test"})

    assert reply.status_code == 403 and sent(bench) == []


def test_a_request_needs_a_request_id(bench, operator):
    assert bench.post(operator, PATH, {}).status_code == 422
    assert bench.post(operator, PATH, {"request_id": "short"}).status_code == 422
    assert sent(bench) == []


def test_the_servers_refusal_is_passed_on(bench, operator):
    bench.control.refuse["operator_pump_off"] = Denied(
        "not_connected", "no link", reason="no_live_link", params={"device_id": "SIMULATED"}
    )

    reply = bench.post(operator, PATH, BODY)

    assert reply.status_code == 403 and detail(reply)["reason"] == "no_live_link"


def test_the_manual_route_still_needs_the_takeover(bench, operator):
    running(bench, operator)
    body = {"stage_id": "stage-1", "request_id": "manual-0001", "level": 0}

    before = bench.post(operator, "/wb/manual/pump", body)
    assert act(bench, operator, "takeover").status_code == 200
    after = bench.post(operator, "/wb/manual/pump", body)

    assert before.status_code == 409 and after.status_code == 200
    assert [(r.channel, r.level) for r in bench.control.submitted] == [(Channel.PUMP, 0)]


@pytest.mark.parametrize("path", [PATH, "/wb/greenhouses/{greenhouse_id}/devices/pump/off"])
async def test_it_survives_a_client_disconnect(many, path):
    gate, begun = asyncio.Event(), asyncio.Event()
    real = many.control.operator_pump_off

    async def held(request):
        begun.set()
        await gate.wait()
        return await real(request)

    many.control.operator_pump_off = held
    route = next(route.endpoint for route in many.router.routes if route.path == path)
    where = {} if path == PATH else {"greenhouse_id": "gh-01"}
    body = PumpOffIn(**BODY)
    request = asyncio.create_task(route(**where, body=body, actor=many.actor("alice")))
    async with asyncio.timeout(10):
        await begun.wait()

    request.cancel()  # the browser went away
    with pytest.raises(asyncio.CancelledError):
        await request
    gate.set()
    for _ in range(100):
        await asyncio.sleep(0)

    assert sent(many) == ["pump-off-0001"]


# --- several operators ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [PATH, PANEL])
@pytest.mark.parametrize("name", ["alice", "root"])
def test_the_holder_and_an_administrator_may_without_a_hand_session(many, path, name):
    reply = many.post(many.user(name), path, BODY)

    assert reply.status_code == 200, reply.text
    assert (reply.json()["operator"], reply.json()["trigger"]) == (name, "operator")
    assert many.hand.open_session("SIMULATED") is None


@pytest.mark.parametrize("path", [PATH, PANEL])
def test_another_operator_a_model_and_a_stranger_may_not(many, path):
    other = many.post(many.user("bob"), path, BODY)
    model = many.post(anonymous(many), path, BODY, headers=many.model())
    stranger = many.post(anonymous(many), path, BODY)

    assert other.status_code == 403 and detail(other)["code"] == "not_lock_holder"
    assert model.status_code == 403 and detail(model)["code"] == "model_role"
    assert stranger.status_code == 401 and sent(many) == []


@pytest.mark.parametrize("name", ["alice", "root"])
def test_a_greenhouse_driven_elsewhere_is_refused(many, name):
    reply = many.post(many.user(name), "/wb/greenhouses/gh-02/devices/pump/off", BODY)

    assert reply.status_code == 409 and detail(reply)["reason"] == "devices_not_local"
    assert sent(many) == []


@pytest.mark.parametrize("path", [PATH, PANEL])
def test_the_holder_may_during_their_running_stage(many, path):
    many.pending_as("alice")
    alice = many.user("alice")
    many.approve(alice)
    assert many.post(alice, "/wb/stages/stage-1/start").status_code == 200

    reply = many.post(alice, path, BODY)

    assert reply.status_code == 200 and reply.json()["stage_id"] == "stage-1"
    assert many.state() == "running"
