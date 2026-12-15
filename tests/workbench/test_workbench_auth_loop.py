"""The password hash of a login, a re-authentication or an admin secret change runs off the event
loop that times the executor and the pump hold, at most two at once, and running it off the loop
does not let concurrent attempts slip past the lockout."""

import asyncio
import threading
import time

import pytest
from workbench_support import FAST_SCRYPT, SECRET, Bench

from growbridge.archive.db import Database
from growbridge.archive.models import Entry
from growbridge.ports import Denied
from growbridge.sim.clock import FakeClock
from growbridge.workbench.auth import MAX_DERIVATIONS, MAX_FAILURES, Operators

WRONG = "wrong secret xx"
SOURCE = "192.0.2.9"  # a documentation address


@pytest.fixture
def operators(tmp_path):
    db = Database(tmp_path / "operators.db")
    book = Operators(db, FakeClock(), scrypt_n=FAST_SCRYPT)
    book.add("alice", SECRET)
    yield book
    db.close()


def wrap_derive(monkeypatch, delay: float = 0.0):
    """Replace the key derivation with one that records where it ran and how many ran at once."""
    original = Operators._derive
    lock = threading.Lock()
    seen = {"on_loop": [], "running": 0, "peak": 0}

    def derive(secret, salt, n):
        try:
            asyncio.get_running_loop()
            seen["on_loop"].append(True)
        except RuntimeError:
            seen["on_loop"].append(False)
        with lock:
            seen["running"] += 1
            seen["peak"] = max(seen["peak"], seen["running"])
        time.sleep(delay)
        with lock:
            seen["running"] -= 1
        return original(secret, salt, n)

    monkeypatch.setattr(Operators, "_derive", staticmethod(derive))
    return seen


def test_the_web_routes_derive_keys_off_the_event_loop(tmp_path, monkeypatch):
    bench = Bench(tmp_path, multi_user=True)
    bench.operators.add("root", SECRET, "admin")
    bench.operators.add("bob", SECRET, "user")
    seen = wrap_derive(monkeypatch)

    root = bench.user("root")  # login
    assert bench.post(root, "/wb/reauth", {"secret": SECRET}).status_code == 200
    added = bench.post(root, "/wb/admin/operators", {"name": "eve", "secret": SECRET})
    assert added.status_code == 200
    reset = bench.post(root, "/wb/admin/operators/secret", {"name": "bob", "secret": SECRET})
    assert reset.status_code == 200

    assert len(seen["on_loop"]) == 4
    assert not any(seen["on_loop"])


async def test_at_most_two_keys_are_derived_at_once(operators, monkeypatch):
    seen = wrap_derive(monkeypatch, delay=0.05)

    attempts = [
        operators.login_async(f"user{i}", WRONG, Entry.LAN, source=f"192.0.2.{i}") for i in range(6)
    ]
    results = await asyncio.gather(*attempts, return_exceptions=True)

    assert all(isinstance(result, Denied) for result in results)
    assert seen["peak"] == MAX_DERIVATIONS == 2


async def test_concurrent_wrong_attempts_never_exceed_the_lockout_count(operators, monkeypatch):
    wrap_derive(monkeypatch, delay=0.02)

    attempts = [operators.login_async("alice", WRONG, Entry.LAN, source=SOURCE) for _ in range(10)]
    results = await asyncio.gather(*attempts, return_exceptions=True)

    reasons = [result.reason for result in results]
    assert reasons.count("bad_credentials") == MAX_FAILURES
    assert reasons.count("login_locked") == 10 - MAX_FAILURES


async def test_a_correct_login_racing_wrong_ones_still_succeeds(operators, monkeypatch):
    wrap_derive(monkeypatch, delay=0.02)

    wrong = [
        operators.login_async("alice", WRONG, Entry.LAN, source=SOURCE)
        for _ in range(MAX_FAILURES - 1)
    ]
    right = operators.login_async("alice", SECRET, Entry.LAN, source=SOURCE)
    *refused, token = await asyncio.gather(*wrong, right, return_exceptions=True)

    assert all(isinstance(result, Denied) for result in refused)
    assert isinstance(token, str)


async def login_while(operators, monkeypatch, change) -> asyncio.Task:
    """Start a correct login, then ``change`` the account while its key is being derived."""
    wrap_derive(monkeypatch, delay=0.1)
    login = asyncio.create_task(operators.login_async("alice", SECRET, Entry.LAN, source=SOURCE))
    await asyncio.sleep(0.02)  # the login has read the account and waits for its key
    change()
    return login


async def test_a_login_whose_secret_is_reset_while_its_key_is_derived_is_refused(
    operators, monkeypatch
):
    login = await login_while(
        operators, monkeypatch, lambda: operators.reset_secret("alice", "another long secret")
    )

    with pytest.raises(Denied) as refused:
        await login
    assert refused.value.reason == "bad_credentials"


async def test_a_login_whose_account_is_disabled_while_its_key_is_derived_is_refused(
    operators, monkeypatch
):
    login = await login_while(operators, monkeypatch, lambda: operators.disable("alice"))

    with pytest.raises(Denied):
        await login
