"""The note of an operator's order to take writing away, kept until the stage runs again.

The process may be killed while such an order waits for the device. Its note then keeps the stage
from resuming by itself; it never refuses, delays or changes the order. The kills themselves are in
``tests/e2e/test_e2e_orders_survive_a_kill.py``.
"""

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import get_args

import pytest

from growbridge.archive.db import is_busy
from growbridge.archive.models import RightKind
from growbridge.ports import Denied
from growbridge.ports import StageEventKind as Kind
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.stage_orders import OrderName

LIMIT = 30  # seconds before a test that hangs fails
STAGE = "stage-1"
ORDERS = {
    "pause": lambda w: w.svc.pause_stage(STAGE, w.op, "look"),
    "stop": lambda w: w.svc.stop_stage(STAGE, w.op),
    "takeover": lambda w: w.svc.takeover(STAGE, w.op),
    "abort": lambda w: w.svc.abort_round(w.round_id, w.op),
}
ENDS_IN = {"pause": "paused", "stop": "stopped", "takeover": "manual", "abort": "stopped"}
WAITS = ("handover", "reconcile_unsettled", "differences")
every_order = pytest.mark.parametrize("order", ORDERS)


class Held:
    """One call of the control port waits here; the calls after it go through."""

    def __init__(self, world, name: str = "handover"):
        self.control, self.name, self.work = world.control, name, getattr(world.control, name)
        self.reached, self.go = asyncio.Event(), asyncio.Event()
        setattr(self.control, name, self)

    async def __call__(self, *args):
        setattr(self.control, self.name, self.work)
        self.reached.set()
        await self.go.wait()
        return await self.work(*args)


async def held(world, call, name: str = "handover"):
    """Start the request and return once it waits for the device."""
    gate = Held(world, name)
    task = asyncio.ensure_future(call(world))
    async with asyncio.timeout(LIMIT):
        await gate.reached.wait()
    return gate, task


async def cut_off(world, order: str) -> None:
    """The event loop ends while the order waits, as at the end of the process."""
    _, task = await held(world, ORDERS[order])
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def noted(world) -> list[tuple]:
    rows = world.db.query("SELECT stage_id, order_name, operator FROM so_orders ORDER BY id")
    return [tuple(row) for row in rows]


async def outage(world) -> None:
    await world.running()
    await world.report(Kind.DISCONNECT_AFFECTS)
    assert world.svc.auto_resume_reason_for(STAGE) == "disconnect_affects"


async def restarted(world) -> None:
    """The next process on the same database: nothing it holds in memory is left."""
    world.control.revoked.update(world.control.rights)
    world.svc = WorkflowService(world.db, world.clock, world.control, check_treatments=False)
    await world.svc.on_restart()
    await world.svc.try_exit_recovery(STAGE)


def exits(world) -> list[dict]:
    return [r["detail"] for r in world.svc.history(STAGE) if r["event"] == "recovery_exit"]


# --- when it is noted ---------------------------------------------------------------------------


@every_order
async def test_an_order_is_noted_before_its_first_wait(world, order):
    await world.running()
    waits = []

    def watched(call):
        async def step(*args):
            other = sqlite3.connect(world.db.path)  # committed: another connection sees it
            waits.append(other.execute("SELECT order_name FROM so_orders").fetchall())
            other.close()
            return await call(*args)

        return step

    for name in WAITS:
        setattr(world.control, name, watched(getattr(world.control, name)))

    await ORDERS[order](world)

    assert waits and all(found == [(order,)] for found in waits)
    assert noted(world) == [(STAGE, order, "op-1")]


async def test_an_abort_is_noted_for_each_stage_that_is_not_over(world):
    await world.design(stages=("one", "two"))
    await world.running()
    await world.svc.stop_stage(STAGE, world.op)
    await world.svc.choose_after_stop(world.round_id, "redo", world.op)
    await world.running("stage-2")
    world.db.execute("DELETE FROM so_orders")

    await cut_off(world, "abort")

    assert noted(world) == [("stage-2", "abort", "op-1")]


@every_order
async def test_an_order_refused_by_its_checks_is_not_noted(world, order):
    await world.running()
    await world.svc.abort_round(world.round_id, world.op)
    before = noted(world)

    with pytest.raises(Denied):
        await ORDERS[order](world)

    assert noted(world) == before


@every_order
async def test_a_model_role_can_note_nothing(world, order):
    await world.running()
    model = world.actor("model")
    calls = {
        "pause": lambda: world.svc.pause_stage(STAGE, model, "x"),
        "stop": lambda: world.svc.stop_stage(STAGE, model),
        "takeover": lambda: world.svc.takeover(STAGE, model),
        "abort": lambda: world.svc.abort_round(world.round_id, model),
    }

    with pytest.raises(Denied):
        await calls[order]()

    assert noted(world) == []


# --- it never stands in the way of the order ----------------------------------------------------


def failing(code: int, text: str):
    def fail(*_args) -> None:
        error = sqlite3.OperationalError(text)
        error.sqlite_errorcode = code
        raise error

    return fail


FAILURES = {
    "locked": failing(sqlite3.SQLITE_BUSY, "database is locked"),
    "full": failing(sqlite3.SQLITE_FULL, "database or disk is full"),
    "mistake": failing(sqlite3.SQLITE_ERROR, "no such table: so_orders"),
}


@every_order
@pytest.mark.parametrize("failure", FAILURES)
async def test_an_order_that_cannot_be_noted_goes_on(world, monkeypatch, caplog, order, failure):
    await world.running()
    monkeypatch.setattr(world.svc.orders, "_add", FAILURES[failure])

    with caplog.at_level(logging.ERROR):
        await ORDERS[order](world)

    assert world.state() == ENDS_IN[order]
    assert world.svc.history(STAGE)[-1]["event"] in (order, "round_aborted")
    assert noted(world) == []
    assert [r for r in caplog.records if order in r.getMessage()]


async def test_an_order_that_could_not_be_noted_still_keeps_an_automatic_resume_out(
    world, monkeypatch
):
    await outage(world)
    monkeypatch.setattr(world.svc.orders, "_add", FAILURES["full"])
    gate, task = await held(world, ORDERS["takeover"])

    with pytest.raises(Denied):
        await world.svc.auto_resume_stage(STAGE, 300.0)

    gate.go.set()
    await task
    assert world.state() == "manual"


# --- a refused order takes its note back --------------------------------------------------------


@pytest.mark.parametrize("order", ["pause", "stop", "takeover"])
async def test_an_order_refused_while_it_waited_leaves_no_note(world, order):
    await world.running()
    gate, task = await held(world, ORDERS[order])
    world.svc.store.update_stage(world.svc.store.stage(STAGE), end_pending=True)
    gate.go.set()

    with pytest.raises(Denied):
        await task

    assert noted(world) == []


async def test_a_refused_take_over_leaves_an_outage_pause_to_the_system(world):
    await outage(world)
    gate, task = await held(world, ORDERS["takeover"])
    world.svc.store.update_stage(world.svc.store.stage(STAGE), end_pending=False)
    gate.go.set()
    with pytest.raises(Denied):
        await task

    await world.svc.auto_resume_stage(STAGE, 300.0)

    assert world.state() == "running"


async def test_a_note_that_cannot_be_taken_back_leaves_the_stage_to_a_person(world, monkeypatch):
    await outage(world)
    monkeypatch.setattr(world.svc.orders, "_remove", FAILURES["locked"])
    gate, task = await held(world, ORDERS["takeover"])
    world.svc.store.update_stage(world.svc.store.stage(STAGE), end_pending=False)
    gate.go.set()

    with pytest.raises(Denied) as refused:  # the order's own refusal, not the lock
        await task

    assert refused.value.reason == "stage_changed_concurrently"
    assert noted(world) == [(STAGE, "takeover", "op-1")]
    assert world.svc.auto_resume_reason_for(STAGE) is None
    with pytest.raises(Denied):
        await world.svc.auto_resume_stage(STAGE, 300.0)
    monkeypatch.undo()  # the lock is over
    await world.svc.resume_stage(STAGE, world.op)
    assert world.state() == "running" and noted(world) == []


# --- an order that was cut off ------------------------------------------------------------------


@every_order
async def test_a_stage_whose_order_was_cut_off_waits_for_a_person(world, order):
    await world.running()
    await cut_off(world, order)
    assert noted(world) == [(STAGE, order, "op-1")]

    for _ in range(2):  # a second restart changes nothing
        await restarted(world)
        assert world.state() == "paused"
        assert exits(world)[-1]["unfinished_order"] == order
        assert world.svc.auto_resume_reason_for(STAGE) is None
        with pytest.raises(Denied):
            await world.svc.auto_resume_stage(STAGE, 300.0)

    await world.svc.resume_stage(STAGE, world.op)
    assert world.state() == "running" and noted(world) == []
    await world.report(Kind.DISCONNECT_AFFECTS)  # the next outage is the system's again
    await world.svc.auto_resume_stage(STAGE, 300.0)
    assert world.state() == "running"


@every_order
@pytest.mark.parametrize("again", ["takeover", "stop", "abort"])
async def test_the_order_can_be_given_again_after_the_restart(world, order, again):
    await world.running()
    await cut_off(world, order)
    await restarted(world)

    await ORDERS[again](world)

    assert world.state() == ENDS_IN[again]


async def test_a_hand_back_clears_the_note_too(world):
    await world.running()
    await cut_off(world, "takeover")
    await restarted(world)
    await world.svc.takeover(STAGE, world.op)

    await world.svc.handback(STAGE, world.op, False)

    assert world.state() == "running" and noted(world) == []


@pytest.mark.parametrize("order", ["stop", "abort"])
async def test_a_manual_stage_stays_manual_and_names_the_order(world, order):
    await world.running()
    await world.svc.takeover(STAGE, world.op)
    await cut_off(world, order)

    await restarted(world)

    assert world.state() == "manual"
    assert exits(world)[-1]["unfinished_order"] == order


async def test_a_changed_recovery_number_names_the_order_and_a_start_clears_it(world):
    await world.running()
    await cut_off(world, "abort")
    world.control.bump_recovery("restored")
    await world.svc.on_recovery_bump()
    await world.svc.try_exit_recovery(STAGE)
    assert world.state() == "pending_review"
    assert exits(world)[-1]["unfinished_order"] == "abort"

    world.svc.approve(STAGE, world.op)
    await world.svc.start_stage(STAGE, world.op)

    assert world.state() == "running" and noted(world) == []


@pytest.mark.parametrize("order", ["pause", "takeover"])
async def test_an_order_that_was_carried_out_is_not_called_unfinished(world, order):
    await world.running()
    await ORDERS[order](world)

    await restarted(world)

    assert world.state() == ENDS_IN[order]
    assert "unfinished_order" not in exits(world)[-1]


async def test_a_later_order_that_was_carried_out_settles_the_one_before(world):
    await world.running()
    await cut_off(world, "stop")
    await restarted(world)
    await world.svc.takeover(STAGE, world.op)

    await restarted(world)

    assert world.state() == "manual"
    assert "unfinished_order" not in exits(world)[-1]


async def test_a_restart_without_an_order_resumes_by_itself_as_before(world):
    await world.running()
    await restarted(world)

    assert "unfinished_order" not in exits(world)[-1]
    await world.svc.auto_resume_stage(STAGE, 300.0)
    assert world.state() == "running"


# --- at the same time ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", ["takeover", "abort"])
async def test_no_automatic_resume_is_saved_while_an_order_waits(world, order):
    await outage(world)
    grants = len(world.control.grants)
    gate, task = await held(world, ORDERS[order])

    # not "never again": the pause may still end by itself if the order is refused
    assert world.svc.auto_resume_reason_for(STAGE) == "disconnect_affects"
    with pytest.raises(Denied) as refused:
        await world.svc.auto_resume_stage(STAGE, 300.0)

    assert refused.value.reason == "not_auto_resumable"
    assert world.state() == "paused" and len(world.control.grants) == grants
    gate.go.set()
    await task
    assert world.state() == ENDS_IN[order]


async def test_an_order_given_while_an_automatic_resume_reads_the_device_wins(world):
    await outage(world)
    reading, resume = await held(
        world, lambda w: w.svc.auto_resume_stage(STAGE, 300.0), "differences"
    )
    gate, task = await held(world, ORDERS["takeover"])
    reading.go.set()
    with pytest.raises(Denied):
        await resume

    gate.go.set()
    await task

    assert world.state() == "manual"


async def test_a_persons_resume_keeps_the_note_of_an_abort_under_way(world):
    await outage(world)
    _, abort = await held(world, ORDERS["abort"])

    await world.svc.resume_stage(STAGE, world.op)

    assert world.state() == "running"
    assert noted(world) == [(STAGE, "abort", "op-1")]
    abort.cancel()  # and the process ends here
    with pytest.raises(asyncio.CancelledError):
        await abort
    await restarted(world)
    assert world.state() == "paused"
    assert world.svc.auto_resume_reason_for(STAGE) is None


async def test_a_take_over_cancelled_in_its_hand_over_grants_nothing(world):
    await world.running()
    gate, task = await held(world, ORDERS["takeover"])
    grants = len(world.control.grants)
    task.cancel()
    gate.go.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(world.control.grants) == grants
    assert world.control.live(RightKind.MANUAL) == []


# --- the table ----------------------------------------------------------------------------------


async def test_an_older_database_gets_the_table_and_keeps_its_stages(world):
    await outage(world)
    world.db.execute("DROP TABLE so_orders")
    world.db.execute("DELETE FROM schema_steps WHERE namespace = 'stage_orders'")

    world.svc = WorkflowService(world.db, world.clock, world.control, check_treatments=False)

    assert noted(world) == []
    await world.svc.auto_resume_stage(STAGE, 300.0)
    assert world.state() == "running"


async def test_a_note_of_an_older_backup_only_waits_for_a_person(world):
    await outage(world)
    world.db.execute(
        "INSERT INTO so_orders(stage_id, order_name, operator, at) VALUES (?, 'stop', 'op-1', 1)",
        (STAGE,),
    )

    assert world.svc.auto_resume_reason_for(STAGE) is None
    await world.svc.resume_stage(STAGE, world.op)

    assert world.state() == "running" and noted(world) == []


async def test_the_note_is_not_a_row_of_the_history(world):
    await world.running()
    before = json.dumps(world.svc.history(STAGE))

    await cut_off(world, "pause")

    assert json.dumps(world.svc.history(STAGE)) == before


def test_the_console_has_a_text_for_every_order():
    codes = json.loads((Path(__file__).parents[1] / "web/fixtures/known-codes.json").read_text())
    assert set(get_args(OrderName)) == set(codes["history.order"]) == set(ORDERS)


async def test_a_real_lock_is_met_as_before(world):
    """Not noted, not handed over, and the order fails with the lock's own error."""
    await world.running()
    world.db.never_wait()
    other = sqlite3.connect(world.db.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        for order in ORDERS:
            with pytest.raises(sqlite3.OperationalError) as caught:
                await ORDERS[order](world)
            assert is_busy(caught.value)
    finally:
        other.close()

    assert world.control.handovers == [] and noted(world) == []
