"""The manual device panel through the app ``serve`` builds, on the simulated AC5 (design
2026-12-07): a hand session sets the fan, switches its power outlet, and the panel shows the
controller's read-back of both."""

import httpx
import pytest
import pytest_asyncio

from growbridge.api import create_app
from growbridge.config import Greenhouse

LAN_HOST = "lan.test"
LAN_PORT = 9443
BASE = f"http://{LAN_HOST}:{LAN_PORT}"
PAGE = {"Origin": BASE, "x-growbridge-ui": "1"}
SECRET = "correct horse battery staple"  # obviously fake
HOUSES = [
    Greenhouse(id="gh-01", name="Greenhouse 1", device_id="SIMULATED"),
    Greenhouse(id="gh-02", name="Greenhouse 2", device_id="AC5-02"),
]
PANEL = "/wb/greenhouses/gh-01"


@pytest.fixture
def settings(settings):
    entry = {"lan_port": LAN_PORT, "lan_hosts": [LAN_HOST]}
    return settings.model_copy(update={**entry, "multi_user": True, "greenhouses": HOUSES})


@pytest_asyncio.fixture
async def site(world):
    runtime = await world.boot()
    runtime.operators.add("alice", SECRET, "user")
    app = create_app(world.settings, bridge=runtime.bridge, workbench=runtime.workbench())
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)
    login = await client.post("/wb/login", json={"name": "alice", "secret": SECRET}, headers=PAGE)
    assert login.status_code == 200
    await world.beat(runtime)
    yield runtime, client
    await client.aclose()


async def test_hand_session_sets_the_fan_and_reads_it_back(world, site):
    runtime, alice = site
    assert runtime.access_parts.hand.protected == runtime.executor.protected_channels
    lock = await alice.post(
        "/wb/greenhouses/lock", json={"greenhouse_ids": ["gh-01"]}, headers=PAGE
    )
    assert lock.status_code == 200, lock.text
    taken = await alice.post(f"{PANEL}/hand", headers=PAGE)
    assert taken.status_code == 200, taken.text

    body = {"level": 4, "request_id": "e2e-hand-001"}
    level = await alice.post(f"{PANEL}/devices/level/fan", json=body, headers=PAGE)
    view = (await alice.get(f"{PANEL}/devices", headers=PAGE)).json()

    assert level.status_code == 200, level.text
    assert level.json()["state"] == "confirmed"
    assert (view["mode"], view["state_error"]) == ("hand", None)
    assert view["state"]["levels"]["fan"] == 4
    assert [action["request_id"] for action in view["actions"]] == ["e2e-hand-001"]
    fan = next(row for row in view["outlets"] if row["channel"] == "fan")
    assert fan["role"] == "switch" and fan["on"] is True

    body = {"on": False, "request_id": "e2e-hand-002"}
    off = await alice.post(f"{PANEL}/devices/outlet/{fan['number']}", json=body, headers=PAGE)
    view = (await alice.get(f"{PANEL}/devices", headers=PAGE)).json()

    assert off.status_code == 200 and off.json()["state"] == "confirmed", off.text
    assert next(row for row in view["outlets"] if row["channel"] == "fan")["on"] is False
