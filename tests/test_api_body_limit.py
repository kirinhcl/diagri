"""The request body size limit of the HTTP app: an oversized body is refused with 413 before any
route, dependency or JSON parsing runs, whatever the client says its size is."""

import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from growbridge.api import create_app
from growbridge.archive.models import LEVEL_RANGES, Channel
from growbridge.body_limit import BodyLimit
from growbridge.config import Settings
from growbridge.ports import Capabilities

sys.path.insert(0, str(Path(__file__).resolve().parent / "workbench"))
from workbench_support import Bench  # noqa: E402

LOWEST = 65_536
FRAME = len(b'{"data":""}')


def probed_app(settings, limit: int):
    """The root app with ``limit`` and one public route that counts the bodies it parsed."""
    app = create_app(settings.model_copy(update={"max_request_body_bytes": limit}), object())
    app.state.probe_calls = []

    @app.post("/probe")
    async def probe(body: dict):
        app.state.probe_calls.append(len(body["data"]))
        return {"ok": True}

    return app


def client(app, base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


def payload_of(size: int) -> bytes:
    """A JSON object of exactly ``size`` bytes."""
    return b'{"data":"' + b"x" * (size - FRAME) + b'"}'


def pieces(body: bytes, size: int):
    async def chunks():
        for start in range(0, len(body), size):
            yield body[start : start + size]

    return chunks()


JSON = {"Content-Type": "application/json"}


def assert_refused(reply: httpx.Response, limit: int) -> None:
    assert reply.status_code == 413, reply.text
    assert reply.json() == {
        "detail": f"Request body is larger than {limit} bytes",
        "code": "param",
        "reason": "body_too_large",
        "params": {"limit_bytes": limit},
    }
    assert reply.headers["connection"] == "close"
    assert reply.headers["x-content-type-options"] == "nosniff"


def test_the_default_limit_is_one_mebibyte_and_bounded(settings):
    assert settings.max_request_body_bytes == 1_048_576
    base = settings.model_dump()
    for wrong in (LOWEST - 1, 16_777_217):
        with pytest.raises(ValidationError):
            Settings(**{**base, "max_request_body_bytes": wrong})
    for right in (LOWEST, 16_777_216):
        assert Settings(**{**base, "max_request_body_bytes": right}).max_request_body_bytes == right


async def test_a_declared_length_above_the_limit_is_refused_unread(settings):
    app = probed_app(settings, LOWEST)
    async with client(app, settings.url) as http:
        reply = await http.post("/probe", content=payload_of(LOWEST + 1), headers=JSON)

    assert_refused(reply, LOWEST)
    assert app.state.probe_calls == []


async def test_a_body_of_exactly_the_limit_passes_and_one_byte_more_does_not(settings):
    app = probed_app(settings, LOWEST)
    async with client(app, settings.url) as http:
        at_limit = await http.post("/probe", content=payload_of(LOWEST), headers=JSON)
        over = await http.post("/probe", content=payload_of(LOWEST + 1), headers=JSON)

    assert at_limit.status_code == 200, at_limit.text
    assert_refused(over, LOWEST)
    assert app.state.probe_calls == [LOWEST - FRAME]


async def test_a_chunked_body_without_a_length_is_counted_and_refused(settings):
    app = probed_app(settings, LOWEST)
    async with client(app, settings.url) as http:
        reply = await http.post(
            "/probe", content=pieces(payload_of(LOWEST * 2), 4096), headers=JSON
        )

    assert_refused(reply, LOWEST)
    assert app.state.probe_calls == []


async def test_a_chunked_body_within_the_limit_reaches_the_route_whole(settings):
    app = probed_app(settings, LOWEST)
    async with client(app, settings.url) as http:
        reply = await http.post("/probe", content=pieces(payload_of(10_000), 1000), headers=JSON)

    assert reply.status_code == 200, reply.text
    assert app.state.probe_calls == [10_000 - FRAME]


async def call(app, headers: list[tuple[bytes, bytes]], parts: list[bytes]):
    """Run ``app`` on one POST whose body arrives in ``parts``; return the messages it sent and
    how many times it called ``receive``."""
    messages = [
        {"type": "http.request", "body": part, "more_body": n < len(parts) - 1}
        for n, part in enumerate(parts)
    ]
    received = []
    sent = []

    async def receive():
        received.append(1)
        if len(received) <= len(messages):
            return messages[len(received) - 1]
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/probe",
        "raw_path": b"/probe",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"localhost"), *headers],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8766),
    }
    await app(scope, receive, send)
    return sent, len(received)


async def test_a_length_that_understates_the_body_does_not_get_it_through(settings):
    app = probed_app(settings, LOWEST)
    headers = [(b"content-type", b"application/json"), (b"content-length", b"20")]
    parts = [b'{"data":"', *[b"x" * 30_000] * 4, b'"}']

    sent, receives = await call(app, headers, parts)

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    assert (b"connection", b"close") in start["headers"]
    assert app.state.probe_calls == []
    # the fourth part takes the count past the limit; nothing after it is read
    assert receives == 4


async def test_the_middleware_hands_the_app_the_whole_body_then_the_real_receive():
    seen = []

    async def inner(scope, receive, send):
        seen.append(await receive())
        seen.append(await receive())

    sent, receives = await call(BodyLimit(inner, limit=100), [], [b"ab", b"cd", b"ef"])

    assert sent == []
    assert seen == [
        {"type": "http.request", "body": b"abcdef", "more_body": False},
        {"type": "http.disconnect"},
    ]
    assert receives == 4


async def test_non_http_scopes_pass_through_untouched():
    scopes = []

    async def inner(scope, receive, send):
        scopes.append(scope["type"])

    middleware = BodyLimit(inner, limit=1)
    for kind in ("websocket", "lifespan"):
        await middleware({"type": kind}, None, None)

    assert scopes == ["websocket", "lifespan"]


async def test_size_is_checked_before_sign_in(settings):
    app = probed_app(settings, LOWEST)
    async with client(app, settings.url) as http:
        small = await http.post("/pump", json={"seconds": 1, "request_id": "req-small-1"})
        big = await http.post("/pump", content=payload_of(LOWEST + 1), headers=JSON)

    assert small.status_code == 401
    assert_refused(big, LOWEST)


async def test_an_unknown_host_is_refused_by_the_host_check_first(settings):
    app = probed_app(settings, LOWEST)
    async with client(app, "http://elsewhere.example") as http:
        reply = await http.post("/probe", content=payload_of(LOWEST + 1), headers=JSON)

    assert reply.status_code == 400
    assert app.state.probe_calls == []


def test_pump_off_and_hand_back_work_at_the_lowest_limit(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    bench.user("alice")
    bench.lock("alice", "gh-01")
    bench.control.capabilities = lambda: Capabilities(
        version="v",
        sensors={},
        level_ranges=dict(LEVEL_RANGES),
        outlets={Channel.LIGHT: 1, Channel.EXHAUST: 2, Channel.FAN: 3, Channel.PUMP: 4},
        light_power_outlet=1,
    )
    bench.settings = bench.settings.model_copy(update={"max_request_body_bytes": LOWEST})
    bench.app = create_app(bench.settings, bridge=object(), workbench=bench.router)
    alice = bench.user("alice")
    base = "/wb/greenhouses/gh-01"

    taken = bench.post(alice, f"{base}/hand")
    off = bench.post(alice, f"{base}/devices/pump/off", {"request_id": "hand-off-0001"})
    back = bench.post(alice, f"{base}/hand/back")

    assert [r.status_code for r in (taken, off, back)] == [200, 200, 200], off.text
    assert bench.control.receipt("hand-off-0001") is not None


def test_stage_hand_back_works_at_the_lowest_limit(tmp_path):
    bench = Bench(tmp_path)
    bench.settings = bench.settings.model_copy(update={"max_request_body_bytes": LOWEST})
    bench.app = create_app(bench.settings, bridge=object(), workbench=bench.router)
    alice = bench.user("alice")
    bench.pending()
    digest = alice.get("/wb/stages/stage-1/run-sheet").json()["run_sheet_digest"]

    steps = [
        bench.post(alice, "/wb/stages/stage-1/approve", {"expected_digest": digest}),
        bench.post(alice, "/wb/stages/stage-1/start"),
        bench.post(alice, "/wb/stages/stage-1/takeover"),
    ]
    back = bench.post(alice, "/wb/stages/stage-1/handback", {"accept_as_intervention": False})

    assert [r.status_code for r in steps] == [200, 200, 200], [r.text for r in steps]
    assert back.status_code == 200, back.text
    assert back.json()["stage"]["state"] == "running"
