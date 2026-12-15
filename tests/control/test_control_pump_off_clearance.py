"""Whether a pump-off-unconfirmed interlock has cleared with evidence (``pump_off_clearance``).

Two facts from the control ledger count: the interlock path read the pump back as off after the
stage entered recovery and the interlock is off now, and the edge reported that it sent the
pump-off of the run that set this interlock, received by the server after that interlock. The
read-back alone is returned as evidence without the edge part; anything missing, unreadable,
false or from another run leaves the edge part out. The edge double is the one of the edge guard
tests, over the simulated AC5.
"""

import pytest
from test_control_edge_guard import EdgeSession, build, edge  # noqa: F401
from test_control_interlock import PUMP_SECONDS

from growbridge.control.ledger import FLAG_INTERLOCK

RUN = "run-1"


def report(edge, **changes) -> dict:  # noqa: F811
    """Record an edge report for ``RUN`` as ``take_edge_events`` does, received now."""
    now = edge.clock.now()
    detail = {
        "request_id": RUN,
        "at": now - 30,
        "sent": True,
        "error": None,
        "received_at": now,
        "after_confirmed_off": False,
        **changes,
    }
    edge.service.ledger.event("edge_pump_off", detail, now)
    return detail


async def interlocked_run(edge, pump_off_fails: bool = False) -> float:  # noqa: F811
    """A run whose off is not confirmed sets the interlock; the stage enters recovery after it.
    Returns that entry time. With ``pump_off_fails`` the interlock path also failed once more
    before the entry, so the interlock now points at its pump-off record."""
    edge.session.fail_off = True
    right = edge.manual_right()
    await edge.service.irrigate(edge.pump(right, RUN), PUMP_SECONDS)
    if pump_off_fails:
        edge.clock.advance(1)
        assert await edge.service.pump_off() is False
    assert edge.service.interlocked() is True
    edge.clock.advance(1)
    return edge.clock.now()


async def cleared(edge, fired=()) -> None:  # noqa: F811
    """The link comes back: the interlock path reads the pump back off, then the edge's reports
    are taken."""
    edge.clock.advance(5)
    await edge.reconnect(fired=fired)
    assert await edge.service.pump_off() is True
    edge.clock.advance(1)
    await edge.service.take_edge_events()


async def test_readback_and_the_edge_report_of_the_run_clear_it(edge):  # noqa: F811
    since = await interlocked_run(edge)
    fired = {"at": edge.clock.now() + 3, "request_id": RUN, "sent": True, "error": None}

    await cleared(edge, fired=[fired])
    clearance = edge.service.pump_off_clearance(since)

    (pump_off,) = edge.control_events("pump_off")
    assert pump_off["confirmed"] is True and pump_off["request_id"].startswith("pumpoff_")
    assert clearance is not None and clearance.edge_confirmed is True
    assert clearance.pump_off_request_id == pump_off["request_id"]
    assert clearance.run_request_id == RUN
    assert clearance.edge_received_at == edge.clock.now()
    assert clearance.edge_off_at == fired["at"]  # recorded, never judged
    assert clearance.pump_off_at == edge.clock.now() - 1


async def test_an_interlock_set_by_a_pump_off_leads_back_to_its_run(edge):  # noqa: F811
    since = await interlocked_run(edge, pump_off_fails=True)
    interlocks = edge.control_events("interlock")
    assert interlocks[-1]["request_id"].startswith("pumpoff_")

    await cleared(edge)
    report(edge)
    clearance = edge.service.pump_off_clearance(since)

    assert clearance is not None and clearance.edge_confirmed is True
    assert clearance.run_request_id == RUN


async def test_readback_without_a_report_is_readback_only(edge):  # noqa: F811
    since = await interlocked_run(edge)

    await cleared(edge)
    clearance = edge.service.pump_off_clearance(since)

    assert clearance is not None and clearance.edge_confirmed is False
    assert clearance.run_request_id == RUN
    assert (clearance.edge_received_at, clearance.edge_off_at) == (None, None)


@pytest.mark.parametrize(
    "changes",
    [
        {"sent": False, "error": "Timeout"},
        {"sent": None},
        {"after_confirmed_off": True},
        {"after_confirmed_off": None},
        {"request_id": "run-0"},
        {"received_at": "soon"},
        {"received_at": True},
    ],
    ids=["sent-false", "sent-none", "after-off", "after-off-missing", "other-run", "text", "bool"],
)
async def test_a_report_that_is_not_a_sent_pump_off_of_the_run_does_not_count(
    edge,  # noqa: F811
    changes,
):
    since = await interlocked_run(edge)
    await cleared(edge)

    report(edge, **changes)

    clearance = edge.service.pump_off_clearance(since)
    assert clearance is not None and clearance.edge_confirmed is False


async def test_the_last_report_received_for_the_run_decides(edge):  # noqa: F811
    since = await interlocked_run(edge)
    await cleared(edge)

    report(edge)
    report(edge, sent=False, error="Timeout")

    assert edge.service.pump_off_clearance(since).edge_confirmed is False


async def test_a_report_received_before_this_interlock_is_stale(edge):  # noqa: F811
    stale = edge.clock.now() - 10  # an earlier round of the same run id
    since = await interlocked_run(edge)
    await cleared(edge)

    report(edge, received_at=stale)

    assert edge.service.pump_off_clearance(since).edge_confirmed is False


async def test_a_report_received_after_now_does_not_count(edge):  # noqa: F811
    since = await interlocked_run(edge)
    await cleared(edge)

    report(edge, received_at=edge.clock.now() + 60)

    assert edge.service.pump_off_clearance(since).edge_confirmed is False


async def test_an_interlock_that_leads_to_no_run_has_no_edge_evidence(edge):  # noqa: F811
    since = await interlocked_run(edge)
    edge.service.ledger.event("interlock", {"request_id": "pumpoff_unknown"}, since)
    await cleared(edge)

    report(edge)

    clearance = edge.service.pump_off_clearance(since)
    assert clearance is not None and clearance.edge_confirmed is False
    assert clearance.run_request_id is None


async def test_no_evidence_while_the_interlock_is_set(edge):  # noqa: F811
    since = await interlocked_run(edge)
    report(edge)

    assert edge.service.pump_off_clearance(since) is None


async def test_a_readback_before_the_recovery_began_does_not_count(edge):  # noqa: F811
    await interlocked_run(edge)
    await cleared(edge)
    report(edge)

    assert edge.service.pump_off_clearance(edge.clock.now() + 1) is None


@pytest.mark.parametrize("clearing", ["pump_off", "onsite_check"])
async def test_an_interlock_cleared_before_the_recovery_began_is_another_episode(
    edge,  # noqa: F811
    clearing,
):
    """The last interlock event before the stage entered recovery was cleared before it did:
    the interlock came back with no event of its own (as a startup sets it), so the edge's
    report of that earlier run says nothing about this recovery."""
    await interlocked_run(edge)
    if clearing == "pump_off":
        await cleared(edge)
    else:
        await edge.service.onsite_check("alice", "checked the tent")
    edge.service.ledger.set_flag(FLAG_INTERLOCK, True)
    edge.clock.advance(1)
    since = edge.clock.now()

    await cleared(edge)
    report(edge)

    assert edge.service.pump_off_clearance(since) is None


async def test_the_readback_is_the_one_that_cleared_this_interlock(edge):  # noqa: F811
    since = await interlocked_run(edge)
    await cleared(edge)
    first_off = edge.control_events("pump_off")[-1]["request_id"]
    first_at = edge.clock.now() - 1
    edge.clock.advance(60)  # a later run is cut off and cleared again while the stage waits
    await edge.bridge.request("getDevSta")  # fresh telemetry for the write
    edge.session.fail_off = True
    await edge.service.irrigate(edge.pump(edge.manual_right(), "run-2"), PUMP_SECONDS)
    assert edge.service.interlocked() is True
    await cleared(edge)
    report(edge)

    clearance = edge.service.pump_off_clearance(since)

    assert clearance is not None and clearance.edge_confirmed is True
    assert (clearance.pump_off_request_id, clearance.pump_off_at) == (first_off, first_at)
    assert clearance.run_request_id == RUN


async def test_an_unreadable_ledger_gives_no_evidence(edge, monkeypatch):  # noqa: F811
    since = await interlocked_run(edge)
    await cleared(edge)
    report(edge)

    def broken(*args, **kwargs):
        raise RuntimeError("simulated: the ledger cannot be read")

    monkeypatch.setattr(edge.service.ledger, "timed_events", broken)

    assert edge.service.pump_off_clearance(since) is None
