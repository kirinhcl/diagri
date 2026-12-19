"""An administrator's account change derives the new key off the event loop, which takes a
moment. The acting administrator is checked again after the derivation, in the same transaction
as the write: one demoted, disabled or signed out meanwhile has the change refused. Given the
session the request came in on, that very session must survive: signing out of it, or a recovery
that outdates it, refuses the change even while another session of the same admin stays valid."""

import asyncio
import threading

import pytest
from workbench_support import FAST_SCRYPT, SECRET

from growbridge.archive.db import Database
from growbridge.archive.models import Entry
from growbridge.ports import Denied
from growbridge.sim.clock import FakeClock
from growbridge.workbench.auth import SESSION_SECONDS, Operators

NEW_SECRET = SECRET + "-new"


@pytest.fixture
def book(tmp_path):
    db = Database(tmp_path / "operators.db")
    clock = FakeClock()
    operators = Operators(db, clock, scrypt_n=FAST_SCRYPT)
    operators.add("root", SECRET, "admin")
    operators.add("chief", SECRET, "admin")  # so root is never the last administrator
    operators.add("alice", SECRET, "user")
    operators.token = operators.login("root", SECRET, Entry.LAN)
    yield operators
    db.close()


def hold_derivation(monkeypatch):
    """Make the key derivation wait until released; returns (started, release) events."""
    original = Operators._derive
    started, release = threading.Event(), threading.Event()

    def derive(secret, salt, n):
        started.set()
        release.wait(5)
        return original(secret, salt, n)

    monkeypatch.setattr(Operators, "_derive", staticmethod(derive))
    return started, release


async def during_derivation(monkeypatch, change, meanwhile):
    """Start ``change``, run ``meanwhile`` on the loop while its key is derived, then finish."""
    started, release = hold_derivation(monkeypatch)
    task = asyncio.create_task(change())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        meanwhile()
    finally:
        release.set()
    return await task


def demote(book):
    book.db.execute("UPDATE operators SET role = 'user' WHERE name = 'root'")


def disable(book):
    book.disable("root", by="chief")


def sign_out(book):
    book.logout(book.token)


def expire(book):
    book.clock.advance(SESSION_SECONDS + 1)


@pytest.mark.parametrize(
    ("meanwhile", "reason"),
    [
        (demote, "admin_only"),
        (disable, "session_expired"),
        (sign_out, "session_expired"),
        (expire, "session_expired"),
    ],
)
async def test_an_add_is_refused_when_the_admin_lost_their_standing(
    book, monkeypatch, meanwhile, reason
):
    with pytest.raises(Denied) as denied:
        await during_derivation(
            monkeypatch,
            lambda: book.add_async("carol", SECRET, "admin", by="root"),
            lambda: meanwhile(book),
        )

    assert denied.value.reason == reason
    assert book.role("carol") is None
    assert all(event["name"] != "carol" for event in book.events())


@pytest.mark.parametrize(
    ("meanwhile", "reason"),
    [
        (demote, "admin_only"),
        (disable, "session_expired"),
        (sign_out, "session_expired"),
        (expire, "session_expired"),
    ],
)
async def test_a_secret_reset_is_refused_when_the_admin_lost_their_standing(
    book, monkeypatch, meanwhile, reason
):
    alice = book.login("alice", SECRET, Entry.LAN)

    with pytest.raises(Denied) as denied:
        await during_derivation(
            monkeypatch,
            lambda: book.reset_secret_async("alice", NEW_SECRET, by="root"),
            lambda: meanwhile(book),
        )

    assert denied.value.reason == reason
    if meanwhile is not expire:
        assert book._session(alice)["name"] == "alice"  # her session was not ended
    book.login("alice", SECRET, Entry.LAN)  # the old secret still works
    assert all(event["action"] != "reset_secret" for event in book.events())


async def test_an_admin_in_good_standing_still_adds_and_resets(book, monkeypatch):
    await during_derivation(
        monkeypatch, lambda: book.add_async("carol", SECRET, "user", by="root"), lambda: None
    )
    await book.reset_secret_async("alice", NEW_SECRET, by="root")

    assert book.role("carol") == "user"
    book.login("alice", NEW_SECRET, Entry.LAN)


class Recovery:
    """The control service's recovery number, changeable while a key is derived."""

    def __init__(self, number: int = 1):
        self.number = number

    def __call__(self) -> int:
        return self.number


def add_carol(book, token, recovery):
    return lambda: book.add_async(
        "carol", SECRET, "admin", by="root", session=token, recovery=recovery
    )


def reset_alice(book, token, recovery):
    return lambda: book.reset_secret_async(
        "alice", NEW_SECRET, by="root", session=token, recovery=recovery
    )


@pytest.mark.parametrize("change", [add_carol, reset_alice])
async def test_a_change_is_refused_when_its_own_session_signed_out(book, monkeypatch, change):
    recovery = Recovery()
    acting = book.login("root", SECRET, Entry.LAN, recovery_number=1)
    other = book.login("root", SECRET, Entry.LAN, recovery_number=1)  # a second browser

    with pytest.raises(Denied) as denied:
        await during_derivation(
            monkeypatch, change(book, acting, recovery), lambda: book.logout(acting)
        )

    assert denied.value.reason == "session_expired"
    assert book._session(other)["name"] == "root"  # the other session stays valid
    assert book.role("carol") is None
    book.login("alice", SECRET, Entry.LAN)  # her old secret still works
    assert all(event["actor"] is None for event in book.events())


@pytest.mark.parametrize("change", [add_carol, reset_alice])
async def test_a_change_is_refused_when_its_own_session_was_outdated_by_a_recovery(
    book, monkeypatch, change
):
    recovery = Recovery(1)
    acting = book.login("root", SECRET, Entry.LAN, recovery_number=1)

    def recover():
        recovery.number = 2

    with pytest.raises(Denied) as denied:
        await during_derivation(monkeypatch, change(book, acting, recovery), recover)

    assert denied.value.reason == "session_expired"
    assert book.role("carol") is None
    book.login("alice", SECRET, Entry.LAN)
    assert all(event["actor"] is None for event in book.events())


@pytest.mark.parametrize("change", [add_carol, reset_alice])
async def test_a_change_is_refused_when_the_session_is_another_operators(book, change):
    alice = book.login("alice", SECRET, Entry.LAN, recovery_number=1)

    with pytest.raises(Denied) as denied:
        await change(book, alice, Recovery())()

    assert denied.value.reason == "session_expired"
    assert book.role("carol") is None
    book.login("alice", SECRET, Entry.LAN)  # her old secret still works
    assert all(event["actor"] is None for event in book.events())


@pytest.mark.parametrize("change", [add_carol, reset_alice])
async def test_a_change_on_a_session_not_yet_bound_to_a_recovery_goes_through(book, change):
    acting = book.login("root", SECRET, Entry.LAN)  # no recovery number bound yet

    await change(book, acting, Recovery(2))()

    assert any(event["actor"] == "root" for event in book.events())


@pytest.mark.parametrize("change", [add_carol, reset_alice])
async def test_a_change_on_an_untouched_session_goes_through(book, monkeypatch, change):
    recovery = Recovery()
    acting = book.login("root", SECRET, Entry.LAN, recovery_number=1)

    await during_derivation(monkeypatch, change(book, acting, recovery), lambda: None)

    assert any(event["actor"] == "root" for event in book.events())


async def test_the_command_line_has_no_acting_admin_to_check(book):
    await book.add_async("carol", SECRET)
    await book.reset_secret_async("carol", NEW_SECRET)

    book.login("carol", NEW_SECRET, Entry.LAN)
