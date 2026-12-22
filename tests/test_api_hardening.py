"""What the HTTP app gives away or trusts at sign-in: a validation error never repeats what the
caller typed, only registered hosts are answered, and any wrong token is a 401."""

import json
import sys
from inspect import signature
from pathlib import Path
from typing import get_args

import httpx
import pytest

from growbridge import api

sys.path.insert(0, str(Path(__file__).resolve().parent / "workbench"))
from workbench_support import Bench  # noqa: E402

# Read while the tests are collected, before the shared fixture adds the test client's host.
PRODUCTION_HOSTS = api.LOCAL_HOSTS

TYPED = "hunter2-typed-secret"
DIGITS = 9071625348
JSON = {"Content-Type": "application/json"}


def client(app, base_url: str) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=base_url)


# --- validation errors -------------------------------------------------------------------------

SECRET_ROUTES = {
    "login": ("/wb/login", "secret", {"name": "alice"}),
    "reauth": ("/wb/reauth", "secret", {}),
    "add": ("/wb/admin/operators", "secret", {"name": "eve"}),
    "reset": ("/wb/admin/operators/secret", "secret", {"name": "root"}),
    "redeem": ("/ui/session/redeem", "code", {}),
}
BAD_BODIES = {
    "too long": lambda field, rest: json.dumps({**rest, field: TYPED * 20}),
    "a number": lambda field, rest: json.dumps({**rest, field: DIGITS}),
    "a list": lambda field, rest: json.dumps({**rest, field: [TYPED]}),
    "misnamed": lambda field, rest: json.dumps({**rest, f"{field}s": TYPED}),
    "only a text": lambda field, rest: json.dumps(TYPED),
    "a list around the body": lambda field, rest: json.dumps([{**rest, field: TYPED}]),
    "cut off": lambda field, rest: json.dumps({**rest, field: TYPED})[:-1],
}


@pytest.fixture
def bench(tmp_path):
    instance = Bench(tmp_path, multi_user=True)
    yield instance
    instance.db.close()


@pytest.fixture
def admin(bench):
    return bench.user("root", "admin")


def refused_without_echo(response):
    assert response.status_code == 422, response.text
    assert TYPED not in response.text and str(DIGITS) not in response.text
    detail = response.json()["detail"]
    assert detail and all({"type", "loc", "msg"} <= set(error) for error in detail)
    assert not any("input" in error for error in detail)


@pytest.mark.parametrize("body", BAD_BODIES)
@pytest.mark.parametrize("route", SECRET_ROUTES)
def test_a_validation_error_never_repeats_a_secret(bench, admin, route, body):
    path, field, rest = SECRET_ROUTES[route]
    content = BAD_BODIES[body](field, rest)

    refused_without_echo(admin.post(path, content=content, headers={**bench.ui(admin), **JSON}))


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/wb/login", {"secret": TYPED}),
        ("/wb/login", {"name": "", "secret": TYPED}),
        ("/wb/admin/operators", {"secret": TYPED}),
        ("/wb/admin/operators", {"name": "eve", "secret": TYPED, "role": "owner"}),
        ("/wb/admin/operators/secret", {"secret": TYPED}),
    ],
)
def test_an_error_in_another_field_does_not_repeat_the_secret(bench, admin, path, body):
    refused_without_echo(bench.post(admin, path, body))


def test_a_body_that_is_not_sent_as_json_is_not_repeated(bench, admin):
    headers = {**bench.ui(admin), "Content-Type": "text/plain"}
    content = json.dumps({"name": "alice", "secret": TYPED})

    refused_without_echo(admin.post("/wb/login", content=content, headers=headers))


SECRET_WORDS = ("secret", "password", "passphrase", "token", "code")


def endpoints(routes) -> dict:
    """Path to endpoint of every POST route in ``routes``, through included routers."""
    found = {}
    for route in routes:
        if (included := getattr(route, "original_router", None)) is not None:
            found |= endpoints(included.routes)
        elif "POST" in (getattr(route, "methods", None) or ()):
            found[route.path] = route.endpoint
    return found


def body_fields(annotation) -> set[str]:
    """The field names of the models in ``annotation``, unions and nested models included."""
    own = getattr(annotation, "model_fields", {})
    nested = [field.annotation for field in own.values()] + list(get_args(annotation))
    return set(own).union(*map(body_fields, nested))


def test_every_route_with_a_secret_in_its_body_is_marked(tmp_path):
    """A new body field named like a secret needs ``SecretBody``, or its 422 would repeat it."""
    bench = Bench.full(tmp_path)
    served = endpoints(bench.app.routes)
    named = {
        path
        for path, endpoint in served.items()
        for parameter in signature(endpoint).parameters.values()
        for name in body_fields(parameter.annotation)
        if any(word in name.lower().split("_") for word in SECRET_WORDS)
    }
    bench.db.close()

    assert named == {path for path, endpoint in served.items() if api.takes_secret(endpoint)}
    assert named == {path for path, _, _ in SECRET_ROUTES.values()}


def test_a_route_without_a_secret_still_shows_what_was_sent(bench, admin):
    response = bench.post(admin, "/wb/projects", {"name": 5})

    assert response.status_code == 422 and response.json()["detail"][0]["input"] == 5


async def test_a_number_that_is_not_finite_is_still_named(bridge, settings):
    app = api.create_app(settings, bridge[0])
    headers = {"Authorization": f"Bearer {settings.token}", **JSON}
    async with client(app, settings.url) as caller:
        response = await caller.post(
            "/pump", content='{"request_id": "nan-00001", "seconds": -Infinity}', headers=headers
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["input"] == "-inf"


# --- trusted hosts -----------------------------------------------------------------------------


async def test_the_test_host_is_trusted_only_in_tests(bridge, settings, monkeypatch):
    async def answer() -> int:
        async with client(api.create_app(settings, bridge[0]), "http://testserver") as caller:
            return (await caller.get("/")).status_code

    assert await answer() == 200  # the shared fixture in tests/conftest.py

    monkeypatch.setattr(api, "LOCAL_HOSTS", PRODUCTION_HOSTS)
    assert PRODUCTION_HOSTS == ("localhost", "127.0.0.1")
    assert await answer() == 400


# --- tokens that are not ASCII -----------------------------------------------------------------


@pytest.mark.parametrize("header", [b"Bearer \xe9\xff", "Bearer 密码".encode(), b"\xa0"])
@pytest.mark.parametrize(("method", "path"), [("GET", "/status"), ("POST", "/ui/session")])
async def test_a_token_that_is_not_ascii_is_not_signed_in(bridge, settings, method, path, header):
    async with client(api.create_app(settings, bridge[0]), settings.url) as caller:
        response = await caller.request(method, path, headers={b"Authorization": header})

    assert response.status_code == 401
    assert response.json()["reason"] == "not_signed_in"


async def test_a_session_cookie_that_is_not_ascii_is_not_signed_in(bridge, settings):
    cookie = f"{api.COOKIE}=".encode() + b"\xe9\xff"
    async with client(api.create_app(settings, bridge[0]), settings.url) as caller:
        response = await caller.get("/status", headers={b"Cookie": cookie})

    assert response.status_code == 401


@pytest.mark.parametrize(
    "headers",
    [{b"Authorization": b"Bearer \xe9\xff"}, {b"Cookie": b"growbridge_operator=\xe9\xff"}],
)
def test_the_workbench_refuses_a_token_that_is_not_ascii(bench, headers):
    response = bench.lan.get("/wb/me", headers=headers)

    assert response.status_code == 401
