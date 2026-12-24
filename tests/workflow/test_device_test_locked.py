"""A device test while another program locks the control ledger: its answer says what the simulated
device received, the test value is put back once the ledger is free, and no right stays behind."""

import copy
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))

from e2e_support import World, local

from growbridge.archive.models import Channel
from growbridge.config import Greenhouse, Settings
from growbridge.ports import Actor, Denied
from growbridge.sim.clock import FakeClock

HOUSE = "gh-01"
BEFORE, TEST = 20, 100  # the light's level before a test, and the test value


@pytest_asyncio.fixture
async def world(tmp_path):
    house = Greenhouse(id=HOUSE, name="One", device_id="SIMULATED", idle={"exhaust": 10})
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        auto_research=True,
        multi_user=True,
        greenhouses=[house],
    )
    instance = World(settings, FakeClock(now=local("10:00")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def runtime(world):
    """The light runs on the controller's own program (mode 2)."""
    instance = await world.boot(channels={})
    instance.access_parts.locks.lock("alice", [HOUSE])
    instance.access_parts.tests.sleep = no_wait
    world.sim.external_change("device", "light", modeType=2)
    await world.beat(instance)
    return instance


@pytest.fixture
def lock(runtime):
    """``lock()`` holds the control ledger as another program would; returns the release."""
    held = []

    def take():
        held.append(sqlite3.connect(runtime.control.db.path, isolation_level=None))
        held[-1].execute("BEGIN IMMEDIATE")
        return held[-1].close  # rolls back

    yield take
    for connection in held:
        connection.close()


async def no_wait(_seconds: float) -> None:
    return None


def alice(world) -> Actor:
    return Actor(kind="operator", id="alice", role="user", reauth_at=world.clock.now())


def light(world) -> list[int]:
    """The light levels the simulated device was sent."""
    sent = [c["params"] for c in world.sim.commands if c["method"] == "setConfigField"]
    return [params["light"]["mLevel"] for params in sent if "light" in params]


def block(world) -> dict:
    return copy.deepcopy(world.sim.config["device"]["light"])


def valid(runtime) -> list[int]:
    return [right.number for right in runtime.control.rights_at_rest()]


def device_tests(runtime):
    return runtime.access_parts.tests


def kinds(runtime) -> set[str]:
    return {alert.kind for alert in runtime.book.open()}


async def settled(world, runtime) -> None:
    """Some ticks later only idle care holds a right and the greenhouse can be tested again."""
    for _ in range(3):
        await world.beat(runtime)
    assert valid(runtime) == [runtime.workflow.idle_care.right]
    assert device_tests(runtime).open_test("SIMULATED") is None and runtime.failing == set()
    assert "device_test_restore_failed" not in kinds(runtime)
    sent = len(light(world))
    reply = await device_tests(runtime).run(HOUSE, Channel.LIGHT, alice(world))
    assert reply["result"] == "restored" and light(world)[sent:] == [TEST, BEFORE]


@pytest.mark.parametrize("when", ["before the test", "before its right", "before its write"])
async def test_a_lock_before_the_write_sends_nothing_and_leaves_no_record(
    world, runtime, lock, monkeypatch, when
):
    tests, before, releases = device_tests(runtime), block(world), []
    if when == "before the test":
        releases.append(lock())
    else:
        name = "handover" if when == "before its right" else "grant"
        call = getattr(runtime.control, name)

        async def handed(*args):
            await call(*args)
            releases.append(lock())

        def granted(*args):
            number = call(*args)
            releases.append(lock())
            return number

        monkeypatch.setattr(runtime.control, name, handed if name == "handover" else granted)

    with pytest.raises(Denied) as refused:
        await tests.run(HOUSE, Channel.LIGHT, alice(world))

    monkeypatch.undo()
    assert refused.value.reason == "ledger_locked"
    assert light(world) == [] and tests.history(HOUSE) == []
    releases[0]()
    for _ in range(3):
        await world.beat(runtime)
    assert light(world) == [] and block(world) == before
    await settled(world, runtime)


async def test_a_lock_during_the_wait_says_that_the_value_is_not_put_back_yet(world, runtime, lock):
    tests, before, releases = device_tests(runtime), block(world), []

    async def locked(_seconds):
        releases.append(lock())

    tests.sleep = locked
    with pytest.raises(Denied) as refused:
        await tests.run(HOUSE, Channel.LIGHT, alice(world))

    [record] = tests.history(HOUSE)
    assert (refused.value.code, refused.value.reason) == ("unsettled", "device_test_not_put_back")
    assert refused.value.params == {
        "greenhouse_id": HOUSE,
        "channel": "light",
        "test_id": record.test_id,
    }
    assert record.state == "running" and light(world) == [TEST]
    for _ in range(3):  # still locked: it waits, and nothing else is written
        await world.beat(runtime)
    assert light(world) == [TEST] and runtime.failing == set()
    assert "device_test_restore_failed" not in kinds(runtime)

    releases[0]()
    for _ in range(2):
        await world.beat(runtime)
    assert light(world) == [TEST, BEFORE] and block(world) == before
    assert tests.record(record.test_id).result == "restored"
    tests.sleep = no_wait
    await settled(world, runtime)


async def test_a_lock_after_the_value_is_back_keeps_the_true_result(
    world, runtime, lock, monkeypatch
):
    tests, before, releases = device_tests(runtime), block(world), []
    restore = runtime.control.restore

    async def then_locked(*args):
        record = await restore(*args)
        releases.append(lock())
        return record

    with monkeypatch.context() as patch:
        patch.setattr(runtime.control, "restore", then_locked)
        reply = await tests.run(HOUSE, Channel.LIGHT, alice(world))

    assert reply["result"] == "restored" and light(world) == [TEST, BEFORE]
    assert tests.record(reply["test_id"]).state == "done"
    releases[0]()
    for _ in range(3):
        await world.beat(runtime)
    assert light(world) == [TEST, BEFORE] and block(world) == before  # not written once more
    await settled(world, runtime)


async def test_a_retry_whose_right_cannot_be_handed_back_keeps_its_result(
    world, runtime, lock, monkeypatch
):
    tests, releases = device_tests(runtime), []
    world.sim.reject_keys.clear()

    async def unplugged(_seconds):
        world.sim.ignore_keys.add("light")  # answered but not applied: the restore fails

    tests.sleep = unplugged
    reply = await tests.run(HOUSE, Channel.LIGHT, alice(world))
    assert reply["result"] == "restore_failed" and block(world)["mLevel"] == TEST
    assert "device_test_restore_failed" in kinds(runtime)
    world.sim.ignore_keys.clear()
    restore = runtime.control.restore

    async def then_locked(*args):
        record = await restore(*args)
        releases.append(lock())
        return record

    with monkeypatch.context() as patch:
        patch.setattr(runtime.control, "restore", then_locked)
        again = await tests.retry(HOUSE, reply["test_id"], alice(world))

    assert again["result"] == "restored" and block(world)["mLevel"] == BEFORE
    releases[0]()
    tests.sleep = no_wait
    await settled(world, runtime)


async def test_any_other_refusal_of_the_restore_is_a_failed_restore(world, runtime, monkeypatch):
    tests = device_tests(runtime)

    async def refused(*_args):
        raise Denied("right_invalid", "refused", reason="right_revoked")

    monkeypatch.setattr(runtime.control, "restore", refused)
    reply = await tests.run(HOUSE, Channel.LIGHT, alice(world))

    assert reply["result"] == "restore_failed" and light(world) == [TEST]
    assert tests.record(reply["test_id"]).state == "restore_failed"
    assert "device_test_restore_failed" in kinds(runtime)
