import asyncio
import sqlite3
from contextlib import contextmanager

import pytest
import pytest_asyncio

from growbridge import api
from growbridge.archive.db import Database, is_busy
from growbridge.archive.store import Archive
from growbridge.config import Settings
from growbridge.service import Bridge
from growbridge.sim.clock import FakeClock
from growbridge.sim.device import SimulatedTransport
from growbridge.store import Store


@pytest.fixture(autouse=True)
def trusted_test_host():
    """The one place that makes the app answer the test clients' default host: the server itself
    never trusts it. A patch of its own, so a test's ``monkeypatch`` keeps its teardown order."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, "LOCAL_HOSTS", (*api.LOCAL_HOSTS, "testserver"))
        yield


@pytest.fixture
def settings(tmp_path):
    return Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path,
        controls_enabled=True,
        pump_cooldown_seconds=0,
    )


@pytest_asyncio.fixture
async def bridge(settings):
    simulator = SimulatedTransport()
    instance = Bridge(settings, lambda _: simulator)
    await instance.start()
    for _ in range(50):
        if instance.identity:
            break
        await asyncio.sleep(0.01)
    yield instance, simulator
    await instance.stop()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "archive.db")
    yield database
    database.close()


@pytest.fixture
def archive(db, tmp_path, clock):
    return Archive(db, tmp_path / "archive", clock)


class LockWaits(list):
    """How long (ms) each statement that met another program's lock was allowed to wait for it: 0
    for one that gave up at once. Unlike a measured time, it does not depend on the machine's
    speed."""

    def assert_none_waited(self) -> None:
        assert self, "no statement met the lock"
        assert set(self) == {0}


@pytest.fixture
def database_waits(monkeypatch) -> LockWaits:
    """The ``LockWaits`` of every ``Database``: single statements and starts of transactions."""
    waits, met = LockWaits(), Database._met

    def noted(db, error):
        if is_busy(error):
            waits.append(db.connection.execute("PRAGMA busy_timeout").fetchone()[0])
        met(db, error)

    monkeypatch.setattr(Database, "_met", noted)
    return waits


@pytest.fixture
def store_waits(monkeypatch) -> LockWaits:
    """The ``LockWaits`` of the transactions of every ``Store``, the collection database."""
    waits, transaction = LockWaits(), Store._transaction

    @contextmanager
    def noted(store):
        try:
            with transaction(store):
                yield
        except sqlite3.Error as error:
            if is_busy(error):
                waits.append(store.db.execute("PRAGMA busy_timeout").fetchone()[0])
            raise

    monkeypatch.setattr(Store, "_transaction", noted)
    return waits
