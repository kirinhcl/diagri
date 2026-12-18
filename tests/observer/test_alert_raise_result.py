"""raise_alert hands back what it wrote, so a read that fails after the commit cannot lose it."""

import sqlite3
from datetime import UTC, datetime

import pytest

from growbridge.observer.alerts import AlertBook
from growbridge.ports import Actor


@pytest.fixture
def reads_fail_after_commit(db, monkeypatch):
    """Make every read outside a transaction fail, the way a busy or broken store would after the
    write has already committed. Returns a switch to turn the failure on."""
    state = {"on": False}
    real_one, real_query = db.one, db.query

    def guarded(real):
        def read(sql, params=()):
            if state["on"] and db.depth == 0:
                raise sqlite3.OperationalError("database is locked")
            return real(sql, params)

        return read

    monkeypatch.setattr(db, "one", guarded(real_one))
    monkeypatch.setattr(db, "query", guarded(real_query))
    return state


def test_first_raise_returns_the_alert_even_when_the_read_after_commit_fails(
    db, clock, reads_fail_after_commit
):
    book = AlertBook(db, clock)
    when = datetime(2026, 11, 10, tzinfo=UTC)
    reads_fail_after_commit["on"] = True

    alert = book.raise_alert(
        "data_gap",
        "t",
        "warning",
        "no data",
        ("stage", "st1"),
        code="data_gap",
        params={"at": when, "seen": {"x"}},
    )

    reads_fail_after_commit["on"] = False
    assert alert == book.get(alert.event_id)
    assert alert.count == 1
    assert alert.severity == "warning"
    assert alert.scope == ("stage", "st1")
    assert alert.params == {"at": str(when), "seen": "{'x'}"}


def test_merged_raise_returns_the_alert_even_when_the_read_after_commit_fails(
    db, clock, reads_fail_after_commit
):
    book = AlertBook(db, clock)
    first = book.raise_alert("threshold", "too_hot", "critical", "31 C")
    book.mark_read(first.event_id, Actor(kind="operator", id="alice"))
    clock.advance(30)
    reads_fail_after_commit["on"] = True

    merged = book.raise_alert("threshold", "too_hot", "warning", "29 C")

    reads_fail_after_commit["on"] = False
    assert merged == book.get(first.event_id)
    assert merged.event_id == first.event_id
    assert merged.count == 2
    assert merged.message == "29 C"
    assert merged.first_at == first.first_at
    assert merged.last_at == first.last_at + 30
    assert merged.read_severity == "warning"  # re-armed: a later rise waits for a reader again


def test_device_kind_without_scope_returns_the_device_scope(db, clock, reads_fail_after_commit):
    book = AlertBook(db, clock, device_id="ac5")
    reads_fail_after_commit["on"] = True

    alert = book.raise_alert("frozen_reading", "temperature", "warning", "stuck")

    reads_fail_after_commit["on"] = False
    assert alert == book.get(alert.event_id)
    assert alert.scope == ("device", "ac5")
