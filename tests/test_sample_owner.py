"""Each reading is stored with its owner: the device it came from and the stage under way when it
was received. Both are known at that moment only, so they are asked for once and stored with it."""

import json
import logging
import sqlite3
import time

import pytest

from growbridge.archive.source import LegacySampleSource, protect_history
from growbridge.ports import UNKNOWN_DEVICE, WHOLE_FILE
from growbridge.reading_queue import RowOwner
from growbridge.sim.clock import START
from growbridge.store import Store

DAY = 86400
A = RowOwner("A", True, "exp-1", "veg")
NO_STAGE = RowOwner("A", True)
UNREAD = RowOwner("A", False)
OLD_TABLES = """
    CREATE TABLE samples(at REAL NOT NULL, data TEXT NOT NULL);
    CREATE INDEX samples_at ON samples(at);
"""


@pytest.fixture
def store(tmp_path):
    made = Store(tmp_path / "growbridge.sqlite3")
    yield made
    made.close()


@pytest.fixture
def blocker(store):
    """Another program's connection to the same file."""
    other = sqlite3.connect(store.path, isolation_level=None)
    yield other
    other.close()


class BrokenConnection:
    """The store's connection, but statements that start with ``sql`` raise while ``broken``."""

    def __init__(self, real, sql):
        self.real, self.sql, self.broken = real, sql, True

    def __getattr__(self, name):
        method = getattr(self.real, name)
        if name not in ("execute", "executemany"):
            return method

        def call(sql, *args):
            if self.broken and sql.startswith(self.sql):
                raise sqlite3.OperationalError("disk I/O error")
            return method(sql, *args)

        return call


def owners(store) -> list[tuple]:
    """(row, device, stage known, experiment, stage) of every stored owner."""
    sql = "SELECT sample, device_id, stage_known, experiment_id, stage_id FROM sample_owners"
    return store.db.execute(sql + " ORDER BY sample").fetchall()


def sample_rows(store) -> list[int]:
    return [row for (row,) in store.db.execute("SELECT rowid FROM samples ORDER BY rowid")]


# --- the table -----------------------------------------------------------------------------------


def test_an_old_database_opens_with_its_rows_as_they_were(tmp_path, clock):
    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    old.executescript(OLD_TABLES)
    old.executemany("INSERT INTO samples VALUES(?,?)", [(START, '{"n": 1}'), (START, '{"n": 2}')])
    old.commit()
    old.close()

    for _ in range(2):  # opening it again changes nothing either
        store = Store(path)
        rows = store.db.execute("SELECT rowid, at, data FROM samples ORDER BY rowid").fetchall()
        read = LegacySampleSource(store, clock).read_after(0, 10)
        assert rows == [(1, START, '{"n": 1}'), (2, START, '{"n": 2}')]
        assert owners(store) == []
        assert [(r.device_id, r.experiment_id, r.stage_id) for r in read] == [
            (UNKNOWN_DEVICE, None, None)
        ] * 2
        store.close()


def test_the_program_before_this_one_still_writes_its_readings(store, clock):
    """Going back to it alone, without the database, is an allowed way back."""
    store.sample({"n": 1}, START, A)
    store.db.execute("INSERT INTO samples VALUES(?,?)", (START + 1, '{"n": 2}'))
    store.sample({"n": 3}, START + 2, A)

    read = LegacySampleSource(store, clock).read_after(0, 10)

    assert [row.device_id for row in read] == ["A", UNKNOWN_DEVICE, "A"]


# --- a reading and its owner are stored together -------------------------------------------------


def test_a_reading_is_stored_with_its_owner(store):
    store.sample({"n": 1}, START, A)
    store.sample({"n": 2}, START, NO_STAGE)
    store.sample({"n": 3}, START, UNREAD)
    store.sample({"n": 4}, START)

    assert owners(store) == [
        (1, "A", 1, "exp-1", "veg"),
        (2, "A", 1, None, None),
        (3, "A", 0, None, None),
    ]
    assert sample_rows(store) == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "sql", ["INSERT INTO samples", "INSERT OR REPLACE INTO sample_owners"], ids=["first", "second"]
)
def test_when_either_insert_fails_neither_is_stored_and_the_next_try_stores_both(store, sql):
    store.sample({"n": 1}, START, A)
    real = store.db
    store.db = BrokenConnection(real, sql)

    store.sample({"n": 2}, START + 1, NO_STAGE)

    assert real.in_transaction is False
    assert sample_rows(store) == [1] and len(owners(store)) == 1
    assert store.waiting == 1
    store.db.broken = False
    store.save_waiting()
    assert store.waiting == 0
    assert owners(store) == [(1, "A", 1, "exp-1", "veg"), (2, "A", 1, None, None)]


def test_readings_that_waited_keep_the_owner_they_were_received_with(store, blocker, monkeypatch):
    monkeypatch.setattr("growbridge.store.BATCH", 3)
    later = RowOwner("A", True, "exp-2", "bloom")
    given = [A, A, None, NO_STAGE, UNREAD, later, later]
    blocker.execute("BEGIN IMMEDIATE")
    for n, owner in enumerate(given):
        store.sample({"n": n}, START - 60 * n, owner)  # the clock runs backwards
    blocker.execute("ROLLBACK")

    while store.waiting:
        assert store.save_waiting()

    stored = store.db.execute(
        "SELECT s.data, s.at, o.at, o.device_id, o.stage_known, o.experiment_id, o.stage_id"
        " FROM samples s LEFT JOIN sample_owners o ON o.sample = s.rowid ORDER BY s.rowid"
    ).fetchall()
    for n, (row, owner) in enumerate(zip(stored, given, strict=True)):
        at = START - 60 * n
        assert (json.loads(row[0])["n"], row[1]) == (n, at)
        if owner is None:
            assert row[2:] == (None,) * 5
        else:
            known = (owner.device_id, owner.stage_known, owner.experiment_id, owner.stage_id)
            assert row[2:] == (at, *known)


# --- no owner can hold up the queue --------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        (None, True, None, None),
        (7, True, None, None),
        ("\ud800", True, None, None),  # SQLite takes no lone surrogate
        ("A", None, None, None),
        ("A", True, 5, "veg"),
        ("A", True, "exp-1", object()),
        ("A", True, "\ud800", "veg"),
        ("A", False, "exp-1", "veg"),  # unknown, and yet named
        (UNKNOWN_DEVICE, True, None, None),  # the name of rows without an owner
        (WHOLE_FILE, True, None, None),  # the name of the file's progress
    ],
)
def test_an_owner_the_table_would_refuse_cannot_be_made(fields):
    with pytest.raises((TypeError, ValueError)):
        RowOwner(*fields)


def test_an_owner_left_behind_for_the_same_row_number_is_replaced(store):
    store.db.execute("INSERT INTO sample_owners VALUES(1, 5.0, 'B', 1, 'exp-9', 'old')")

    store.sample({"n": 1}, START, A)

    assert store.waiting == 0
    assert owners(store) == [(1, "A", 1, "exp-1", "veg")]


# --- deleting old readings -----------------------------------------------------------------------


def test_pruning_deletes_the_owners_of_the_deleted_rows_only(store, clock):
    for age in (45, 40, 35, 1):
        store.sample({"age": age}, START - age * DAY, A)
    protect_history(store, lambda: 2, clock)  # the third is old, but not archived yet

    store.prune(30)

    assert sample_rows(store) == [3, 4]
    assert [row[0] for row in owners(store)] == [3, 4]


def test_a_row_number_used_again_does_not_get_the_old_owner(store, clock):
    store.sample({"n": 1}, time.time() - 40 * DAY, A)
    store.prune(30)
    assert sample_rows(store) == [] and owners(store) == []

    store.sample({"n": 2}, START)

    assert LegacySampleSource(store, clock).read_after(0, 10)[0].device_id == UNKNOWN_DEVICE


def test_a_failed_prune_deletes_neither(store):
    store.sample({"n": 1}, time.time() - 40 * DAY, A)
    real = store.db
    store.db = BrokenConnection(real, "DELETE FROM sample_owners")

    with pytest.raises(sqlite3.OperationalError):
        store.prune(30)

    assert real.in_transaction is False
    assert sample_rows(store) == [1] and len(owners(store)) == 1


# --- the bridge asks when it receives ------------------------------------------------------------


async def test_the_bridge_stores_its_device_and_the_stage_under_way(bridge):
    core, _ = bridge
    core.stage_now = lambda: ("exp-1", "veg")
    await core.request("getDevSta")
    core.stage_now = lambda: (None, None)
    await core.request("getDevSta")

    assert [row[1:] for row in owners(core.store)[-2:]] == [
        ("SIMULATED", 1, "exp-1", "veg"),
        ("SIMULATED", 1, None, None),
    ]


def _raises():
    raise RuntimeError("the stage cannot be read")


@pytest.mark.parametrize("stage_now", [None, _raises, lambda: None, lambda: (1, 2)])
async def test_a_stage_that_cannot_be_read_is_stored_as_unknown(bridge, stage_now):
    core, _ = bridge
    core.stage_now = lambda: ("exp-1", "veg")
    await core.request("getDevSta")
    core.stage_now = stage_now

    reply = await core.request("getDevSta")

    assert reply["code"] == 200
    assert core.last_error is None and core.connected
    assert owners(core.store)[-1][1:] == ("SIMULATED", 0, None, None)
    assert len(owners(core.store)) == len(sample_rows(core.store))


async def test_a_pump_off_is_confirmed_while_the_stage_cannot_be_read(bridge):
    core, device = bridge
    device.external_change("outlet", "O4", mOnOff=1)
    core.stage_now = _raises

    await core.set_outlet(4, False)

    assert device.config["outlet"]["O4"]["mOnOff"] == 0


async def test_the_answer_is_handed_on_before_the_stage_is_asked_for(bridge):
    core, _ = bridge
    answered = []

    def stage_now():
        answered.append([future.done() for future in core.pending.values()])
        return None, None

    core.stage_now = stage_now
    await core.request("getDevSta")

    assert answered == [[True]]


async def test_the_log_tells_the_start_and_the_end_of_unread_stages_once(bridge, caplog):
    core, _ = bridge
    caplog.set_level(logging.INFO, "growbridge.service")
    core.stage_now = _raises
    for _ in range(3):
        await core.request("getDevSta")
    assert len(caplog.records) == 1
    assert "the stage cannot be read" in caplog.records[0].getMessage()
    core.stage_now = lambda: (None, None)
    for _ in range(3):
        await core.request("getDevSta")

    assert len(caplog.records) == 2


async def test_the_stage_is_asked_for_once_a_reading_and_not_again_when_it_is_stored(bridge):
    core, _ = bridge
    asked, stage = [], ["veg"]

    def stage_now():
        asked.append(stage[0])
        return "exp-1", stage[0]

    core.stage_now = stage_now
    before = len(owners(core.store))
    other = sqlite3.connect(core.store.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    await core.request("getDevSta")
    stage[0] = "bloom"
    await core.request("getDevSta")
    other.close()

    core.save_waiting()

    assert asked == ["veg", "bloom"]
    assert [row[4] for row in owners(core.store)[before:]] == ["veg", "bloom"]
