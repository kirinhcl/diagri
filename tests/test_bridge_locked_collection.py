"""The device's answer reaches its command whatever happens to the reading that came with it."""

import asyncio
import sqlite3
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from growbridge import service
from growbridge.archive.db import is_busy
from growbridge.protocol import encode
from growbridge.service import Bridge, BridgeError
from growbridge.sim.device import SimulatedTransport
from growbridge.store import BUSY_SECONDS, Store

FULL_WAIT = BUSY_SECONDS  # the least a wait for the lock takes; without one, milliseconds
WAIT_SECONDS = 10.0


@pytest.fixture
def waits(monkeypatch) -> list[int]:
    """How long (ms) each write that met the lock was allowed to wait for it: 0 for one that gave
    up at once. Unlike a measured time, it does not depend on the machine's speed."""
    allowed, transaction = [], Store._transaction

    @contextmanager
    def noted(store):
        try:
            with transaction(store):
                yield
        except sqlite3.Error as error:
            if is_busy(error):
                allowed.append(store.db.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    monkeypatch.setattr(Store, "_transaction", noted)
    return allowed


@pytest.fixture
def blocker(bridge):
    """Another program that holds the collection database's write lock."""
    other = sqlite3.connect(bridge[0].store.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    yield other
    other.close()


def stored(core) -> int:
    return core.store.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]


async def until(condition) -> None:
    async with asyncio.timeout(WAIT_SECONDS):
        while not condition():
            await asyncio.sleep(0.01)


# --- the answer ----------------------------------------------------------------------------------


async def test_a_command_gets_its_answer_while_the_database_is_locked(bridge, blocker, waits):
    core, device = bridge
    before = stored(core)
    device.set_sensor("temp", 31.0)
    started = time.monotonic()

    reply = await core.request("getDevSta")

    assert time.monotonic() - started < FULL_WAIT
    assert set(waits) == {0}
    assert reply["data"]["sensor"]["temp"] == 31.0
    assert core.data["sensor"]["temp"] == 31.0
    assert core.last_error is None and core.connected
    blocker.execute("ROLLBACK")
    await core.request("getDevSta")
    assert stored(core) == before + 2


async def test_a_refusal_by_the_device_arrives_while_the_database_is_locked(bridge, blocker, waits):
    core, device = bridge
    device.reject_keys = {"O4"}
    await core.request("getDevSta")  # a reading that waits
    started = time.monotonic()

    with pytest.raises(BridgeError, match="Device rejected setConfigField: code 500"):
        await core.set_outlet(4, False)

    assert time.monotonic() - started < FULL_WAIT
    assert set(waits) == {0}


def _fail(*_args, **_kwargs):
    raise RuntimeError("not an error of SQLite's")


@pytest.mark.parametrize("where", ["sample", "save_waiting", "prune", "archive cursor"])
async def test_no_error_of_storing_reaches_the_command_or_the_connection(
    bridge, monkeypatch, where
):
    core, _ = bridge
    core.last_prune = time.monotonic() - 2 * 3600  # pruning is due
    if where == "archive cursor":
        core.store.history_guard = (_fail, core.clock)
    else:
        monkeypatch.setattr(core.store, where, _fail)

    reply = await core.request("getDevSta")

    assert reply["code"] == 200
    assert core.last_error is None and core.connected


async def test_the_answer_is_handed_over_before_the_store_is_touched(bridge, monkeypatch):
    core, _ = bridge
    core.last_prune = time.monotonic() - 2 * 3600
    answer = asyncio.get_running_loop().create_future()
    core.pending["m-1", "getDevSta"] = answer
    touched = []

    class Watched:
        """The connection, noting whether the answer was out at each use of it."""

        def __getattr__(self, name):
            touched.append(answer.done())
            return getattr(real, name)

    real = core.store.db
    monkeypatch.setattr(core.store, "db", Watched())

    for frame in encode({"method": "getDevSta", "msgId": "m-1", "code": 200, "data": {"a": 1}}):
        core.packet(frame)

    assert touched and all(touched)


async def test_a_reading_is_in_the_table_when_its_command_goes_on(bridge):
    core, _ = bridge
    for _ in range(3):
        before = stored(core)
        await core.request("getDevSta")
        assert stored(core) == before + 1


async def test_a_full_disk_does_not_keep_an_answer(bridge):
    core, _ = bridge
    db = core.store.db
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    limit = db.execute("PRAGMA max_page_count").fetchone()[0]
    db.execute(f"PRAGMA max_page_count = {pages}")
    before = stored(core)
    for _ in range(40):
        await core.request("getDevSta")
    assert core.store.waiting > 0 and core.connected

    db.execute(f"PRAGMA max_page_count = {limit}")
    await core.request("getDevSta")

    assert stored(core) == before + 41


# --- when the readings are tried again -----------------------------------------------------------


async def test_waiting_readings_are_stored_without_a_new_one_while_connected(bridge, blocker):
    core, _ = bridge
    before = stored(core)
    await core.request("getDevSta")
    blocker.execute("ROLLBACK")

    await until(lambda: stored(core) == before + 1)

    assert core.connected


async def test_waiting_readings_are_stored_after_the_device_is_gone(bridge, blocker):
    core, device = bridge
    before = stored(core)
    await core.request("getDevSta")
    device.drop(refuse_connect=True)
    await until(lambda: core.last_error is not None)
    blocker.execute("ROLLBACK")

    await until(lambda: stored(core) == before + 1)


async def test_a_long_queue_is_stored_between_two_tries_to_reconnect(bridge, blocker, monkeypatch):
    monkeypatch.setattr("growbridge.store.BATCH", 1)
    core, device = bridge
    before = stored(core)
    for _ in range(20):
        await core.request("getDevSta")
    device.drop(refuse_connect=True)
    await until(lambda: core.last_error is not None)
    blocker.execute("ROLLBACK")

    await until(lambda: stored(core) == before + 20)  # one a try would take minutes


@pytest.mark.parametrize(
    ("delay", "saves", "pause"), [(1, 4, 1.2), (4, 4, 4.0)], ids=["first try", "later try"]
)
async def test_storing_a_long_queue_does_not_put_off_the_reconnect(
    settings, monkeypatch, delay, saves, pause
):
    """It takes its time out of the pause before the reconnect, at most a second of it (and the
    batch under way), and lets other tasks run after every batch."""
    core = Bridge(settings, lambda _: SimulatedTransport())  # not started
    now, sleeps, tries = [0.0], [], []

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    def slow_batch():
        tries.append(now[0])
        now[0] += 0.3
        return True

    with monkeypatch.context() as patch:
        patch.setattr(service, "time", SimpleNamespace(monotonic=lambda: now[0]))
        patch.setattr(service, "asyncio", SimpleNamespace(sleep=sleep))
        patch.setattr(type(core.store), "waiting", 1)  # there is always more
        patch.setattr(core.store, "save_waiting", slow_batch)
        await core.pause(delay)

    assert len(tries) == saves
    assert sleeps[: saves - 1] == [0] * (saves - 1)
    assert now[0] == pytest.approx(pause)
    await core.stop()


async def test_the_interlocks_pump_off_goes_before_the_waiting_readings(bridge, monkeypatch):
    core, _ = bridge
    order = []

    async def recover():
        order.append("recover")

    monkeypatch.setattr(core, "recover", recover)
    monkeypatch.setattr(core.store, "save_waiting", lambda: order.append("save") or True)
    core.interlock = True  # the stand-in never clears it

    await until(lambda: len(order) >= 4)

    assert order[:4] == ["recover", "save", "recover", "save"]


async def test_an_unexpected_error_while_trying_again_does_not_end_the_connection(
    bridge, monkeypatch
):
    core, _ = bridge
    calls = []

    def failing():
        calls.append(1)
        raise RuntimeError("not an error of SQLite's")

    monkeypatch.setattr(core.store, "save_waiting", failing)
    await until(lambda: len(calls) >= 2)

    assert core.connected and core.last_error is None


# --- stopping ------------------------------------------------------------------------------------


@pytest.mark.parametrize("locked", [True, False])
async def test_a_stop_stores_what_it_can_and_does_not_wait(settings, locked, waits, caplog):
    core = Bridge(settings, lambda _: SimulatedTransport())
    await core.start()
    await until(lambda: core.connected and core.identity)
    before = stored(core)
    other = sqlite3.connect(core.store.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    for _ in range(3):
        await core.request("getDevSta")
    if not locked:
        other.execute("ROLLBACK")
    waits.clear()
    started = time.monotonic()

    await core.stop()

    assert time.monotonic() - started < FULL_WAIT
    assert set(waits) == ({0} if locked else set())
    if locked:
        other.execute("ROLLBACK")
    assert other.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == before + 3 * (not locked)
    assert bool([r for r in caplog.records if "lost" in r.getMessage()]) is locked
    other.close()


# --- pruning -------------------------------------------------------------------------------------


async def test_a_failed_prune_is_tried_again_after_five_minutes(bridge, monkeypatch):
    core, _ = bridge
    now, tries = [1_000_000.0], []
    fake = SimpleNamespace(monotonic=lambda: now[0], time=time.time, time_ns=time.time_ns)
    monkeypatch.setattr(service, "time", fake)

    def failing(days):
        tries.append(now[0])
        raise sqlite3.OperationalError("database is locked")

    core.last_prune = 0.0
    monkeypatch.setattr(core.store, "prune", failing)
    (frame,) = encode({"method": "getDevSta", "code": 200, "data": {"a": 1}}, chunk_size=400)

    for seconds in (0, 1, 298, 2):  # 0, 1, 299 and 301 seconds after the first try
        now[0] += seconds
        core.packet(frame)

    assert tries == [1_000_000.0, 1_000_301.0]
    monkeypatch.setattr(core.store, "prune", lambda days: tries.append(now[0]))
    for seconds in (301, 3599, 2):  # once it succeeds, an hour
        now[0] += seconds
        core.packet(frame)
    assert tries[2:] == [1_000_602.0, 1_004_203.0]


async def test_nothing_is_pruned_while_readings_wait(bridge, blocker, monkeypatch):
    core, _ = bridge
    core.last_prune = time.monotonic() - 2 * 3600
    tries = []
    monkeypatch.setattr(core.store, "prune", tries.append)

    await core.request("getDevSta")
    assert tries == []
    blocker.execute("ROLLBACK")
    await core.request("getDevSta")

    assert len(tries) == 1
