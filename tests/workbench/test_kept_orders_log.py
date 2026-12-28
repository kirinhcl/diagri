"""What the log says of an operator order that goes on after its request was cancelled.

Nobody waits for its answer any more, so a failure (a locked database, say) must leave exactly one
log line, on every Python version: before 3.14 ``asyncio.shield`` drops it, from 3.14 on it logs
by itself. An order that succeeds, or whose request is still open, leaves none.
"""

import asyncio
import gc
import logging
import sqlite3
from typing import Any, NamedTuple

import pytest
from workbench_support import Bench

from growbridge.archive.models import Channel
from growbridge.ports import Denied
from growbridge.workbench.devices import LevelChannel, LevelIn, OutletIn, PumpIn, PumpOffIn
from growbridge.workbench.rounds import ChoiceIn
from growbridge.workflow.operator_pump_off import OperatorPumpOff

LIMIT = 30.0  # real seconds before a test that hangs fails
NOTE = "words-of-the-operator"
REQUEST = "kept-order-001"
HOUSE = "/wb/greenhouses/{greenhouse_id}"
GH = {"greenhouse_id": "gh-01"}


class Route(NamedTuple):
    path: str
    service: str  # what carries the order out: see ``owner``
    method: str
    named: str  # what the log calls the order
    fields: dict[str, Any]


CHOICE = ChoiceIn(choice="abort", stage_id="stage-1")
LEVEL = LevelIn(level=40, request_id=REQUEST, note=NOTE)
OUTLET = OutletIn(on=False, request_id=REQUEST, note=NOTE)
PUMP = PumpIn(seconds=2, request_id=REQUEST, note=NOTE)
PUMP_OFF = PumpOffIn(request_id=REQUEST)
ROUND = {"round_id": "round-1"}
LIGHT = GH | {"channel": LevelChannel.LIGHT, "body": LEVEL}
ROUTES = [
    Route(
        "/wb/rounds/{round_id}/choice",
        "workflow",
        "choose_after_stop",
        "choice after the stop",
        ROUND | {"body": CHOICE},
    ),
    Route("/wb/rounds/{round_id}/abort", "workflow", "abort_round", "round abort", ROUND),
    Route(HOUSE + "/hand", "hand", "take", "take of hand control", GH),
    Route(HOUSE + "/hand/back", "hand", "back", "return of hand control", GH),
    Route(HOUSE + "/devices/level/{channel}", "hand", "set_level", "level write", LIGHT),
    Route(
        HOUSE + "/devices/outlet/{number}",
        "hand",
        "switch_outlet",
        "outlet switch",
        GH | {"number": 2, "body": OUTLET},
    ),
    Route(HOUSE + "/devices/pump", "hand", "run_pump", "pump run", GH | {"body": PUMP}),
    Route(HOUSE + "/devices/pump/off", "pump_off", "press_in", "pump-off", GH | {"body": PUMP_OFF}),
    Route("/wb/pump/off", "pump_off", "press", "device write", {"body": PUMP_OFF}),
    Route(
        HOUSE + "/test/{channel}",
        "device_tests",
        "run",
        "device test",
        GH | {"channel": Channel.LIGHT},
    ),
    Route(
        HOUSE + "/tests/{test_id}/retry",
        "device_tests",
        "retry",
        "device test restore",
        GH | {"test_id": "devtest-1"},
    ),
]
every_route = pytest.mark.parametrize("route", ROUTES, ids=lambda route: route.method)


class Order:
    """Stands in for the service's method: waits for ``go_on``, then ends as told."""

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.begun, self.go_on = asyncio.Event(), asyncio.Event()
        self.task: asyncio.Task | None = None
        self.succeeded = False

    async def __call__(self, *_args, **_kwargs) -> None:
        self.task = asyncio.current_task()
        self.begun.set()
        await self.go_on.wait()
        if self.error is not None:
            raise self.error
        self.succeeded = True


@pytest.fixture
def bench(tmp_path):
    bench = Bench(tmp_path, multi_user=True)
    bench.user("alice")
    return bench


@pytest.fixture
def press(bench, monkeypatch):
    def owner(service: str):
        # the router builds its own pump-off: patched for all of them
        return OperatorPumpOff if service == "pump_off" else getattr(bench, service)

    async def pressed(route: Route, order: Order) -> asyncio.Task:
        """The operator's request, as the route serves it, once the order is under way."""
        monkeypatch.setattr(owner(route.service), route.method, order)
        endpoint = next(r.endpoint for r in bench.router.routes if r.path == route.path)
        request = asyncio.create_task(endpoint(actor=bench.actor("alice"), **route.fields))
        async with asyncio.timeout(LIMIT):
            await order.begun.wait()
        return request

    return pressed


async def cancelled(request: asyncio.Task) -> None:
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request


async def settled() -> None:
    for _ in range(20):
        await asyncio.sleep(0)
    gc.collect()  # a task whose error nobody took is reported when it goes


def warnings(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


@every_route
async def test_an_order_that_fails_after_its_request_is_logged_once(press, caplog, route):
    order = Order(sqlite3.OperationalError("database is locked"))
    await cancelled(await press(route, order))
    assert not order.task.done()  # the order itself goes on
    order.go_on.set()
    await settled()

    (record,) = warnings(caplog)
    assert record.levelno == logging.ERROR
    assert f"the {route.named} whose request was cancelled" in record.getMessage()
    assert record.exc_info[1] is order.error
    assert NOTE not in caplog.text


@every_route
async def test_an_order_cut_off_after_its_request_is_logged_once(press, caplog, route):
    order = Order()
    await cancelled(await press(route, order))
    order.task.cancel()  # as the end of the event loop does
    await settled()

    (record,) = warnings(caplog)
    assert f"the {route.named} whose request was cancelled was cut off" in record.getMessage()


@every_route
async def test_an_order_that_succeeds_after_its_request_is_not_logged(press, caplog, route):
    order = Order()
    await cancelled(await press(route, order))
    order.go_on.set()
    await settled()

    assert order.succeeded and warnings(caplog) == []


@every_route
async def test_a_refusal_of_an_open_request_is_its_answer_and_not_logged(press, caplog, route):
    order = Order(Denied("state", "refused"))
    request = await press(route, order)
    order.go_on.set()

    with pytest.raises(Denied) as refused:
        await request

    await settled()
    assert refused.value is order.error and warnings(caplog) == []


@every_route
async def test_an_order_that_fails_as_its_request_is_cancelled_is_logged_once(press, caplog, route):
    """The cancel comes when the order has failed, but before the request could answer that."""
    order = Order(sqlite3.OperationalError("database is locked"))
    request = await press(route, order)
    order.task.add_done_callback(lambda _: request.cancel())
    order.go_on.set()

    with pytest.raises(asyncio.CancelledError):
        await request

    await settled()
    (record,) = warnings(caplog)
    assert record.exc_info[1] is order.error
