"""The tick step that completes the archive's action records has two alerts to store. While another
program holds the alert database, neither waits for the lock, so the event loop goes on."""

import sqlite3
from types import SimpleNamespace

import pytest

from growbridge.archive.db import Database
from growbridge.control.action_archive import ActionArchive, Refusal
from growbridge.observer.alerts import AlertBook
from growbridge.runtime import Runtime
from growbridge.runtime_mirror import ActionCopies


class NoGaps:
    """A ledger with nothing left to compare."""

    def actions_after(self, rowid, limit):
        return []


@pytest.fixture
def book(tmp_path, clock):
    db = Database(tmp_path / "observer.sqlite3")
    made = AlertBook(db, clock, "SIMULATED")
    db.never_wait(clock.monotonic)  # as ``Runtime.start`` leaves it
    yield made
    db.close()


def test_neither_alert_of_the_copies_waits_for_a_locked_alert_database(book, clock, database_waits):
    copies, raised = ActionArchive(NoGaps(), object(), clock), []
    runtime = SimpleNamespace(
        control=SimpleNamespace(action_archive=copies),
        book=book,
        _announce=lambda alert: raised.append(alert.key),
        _safely=Runtime._safely,
    )
    runtime._alert = lambda *args, **kwargs: Runtime._alert(runtime, *args, **kwargs)
    runtime.resolve_alert = lambda *args: Runtime.resolve_alert(runtime, *args)
    step = ActionCopies()
    blocker = sqlite3.connect(book.db.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")

    copies.missed.add("a")
    copies.refused["b"] = Refusal("experiment-1", 1000.0, "refused")
    step.step(runtime)  # raises both, and closes the first: nothing waits any more
    copies.refused.clear()
    step.step(runtime)  # closes the second

    blocker.close()
    database_waits.assert_none_waited()
    assert raised == ["waiting", "refused"] and book.open() == ()
