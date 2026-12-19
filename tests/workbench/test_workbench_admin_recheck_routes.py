"""The administrator's add-operator and reset-secret routes hand the session the request came in
on, and the control service's recovery number, to the check that runs after the key derivation.
Signing out of that very session, or a recovery that outdates it, while the key is derived refuses
the change over HTTP, even while another session of the same administrator stays valid (which the
weaker "any session of the admin" rule would accept)."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from test_workbench_auth_recheck import NEW_SECRET, hold_derivation
from workbench_support import SECRET, Bench

from growbridge.archive.models import Entry

COOKIE = "growbridge_operator"
ADD = ("/wb/admin/operators", {"name": "eve", "secret": SECRET, "role": "admin"})
RESET = ("/wb/admin/operators/secret", {"name": "bob", "secret": NEW_SECRET})


@pytest.fixture
def bench(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    bench.operators.add("root", SECRET, "admin")
    bench.operators.add("chief", SECRET, "admin")  # so root is never the last administrator
    bench.operators.add("bob", SECRET, "user")
    return bench


def post_during_derivation(bench, monkeypatch, client, route, meanwhile):
    """Send ``route`` from ``client``, run ``meanwhile`` while its key is derived, then finish."""
    path, body = route
    started, release = hold_derivation(monkeypatch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        response = pool.submit(bench.post, client, path, body)
        try:
            assert started.wait(5)
            meanwhile()
        finally:
            release.set()
        return response.result(timeout=5)


def assert_unchanged(bench) -> None:
    assert bench.operators.role("eve") is None
    bench.operators.login("bob", SECRET, Entry.LAN)  # bob's old secret still works
    assert all(event["actor"] is None for event in bench.operators.events())


def assert_session_expired(response) -> None:
    assert response.status_code == 401
    detail = response.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("session", "session_expired")


@pytest.mark.parametrize("route", [ADD, RESET], ids=["add", "reset"])
def test_signing_out_of_the_requests_own_session_refuses_the_change(bench, monkeypatch, route):
    root = bench.user("root")
    other = bench.user("root")  # a second browser of the same administrator stays signed in
    acting = root.cookies.get(COOKIE)

    response = post_during_derivation(
        bench, monkeypatch, root, route, lambda: bench.operators.logout(acting)
    )

    assert_session_expired(response)
    assert other.get("/wb/me").status_code == 200
    assert_unchanged(bench)


@pytest.mark.parametrize("route", [ADD, RESET], ids=["add", "reset"])
def test_a_recovery_that_outdates_the_session_refuses_the_change(bench, monkeypatch, route):
    root = bench.user("root")

    response = post_during_derivation(
        bench, monkeypatch, root, route, lambda: bench.control.bump_recovery("restore")
    )

    assert_session_expired(response)
    assert_unchanged(bench)


@pytest.mark.parametrize("route", [ADD, RESET], ids=["add", "reset"])
def test_an_untouched_session_still_makes_the_change(bench, monkeypatch, route):
    root = bench.user("root")

    response = post_during_derivation(bench, monkeypatch, root, route, lambda: None)

    assert response.status_code == 200
    assert any(event["actor"] == "root" for event in bench.operators.events())
