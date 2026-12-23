"""``operator_pump_off``: an operator switches the pump off without any write right (design
2026-12-22-operator-pump-off-always). It writes nothing but pump level 0, clears nothing and is
no evidence of a recovery; one that was sent and not confirmed sets the interlock as it ends.

The tests synchronise on events and on the ledger, never on a fixed sleep.
"""

import asyncio

import pytest
import pytest_asyncio
from pydantic import ValidationError
from test_control_edge_guard import build as edge_build  # noqa: F401  # a fixture, renamed
from test_control_interlock import PUMP_SECONDS, interlock
from test_control_persons_pump_off import (
    FAULTS,
    break_device,
    interlock_events,
    interlock_set,
    old_path_unconfirmed,
    pump_is_on,
    stale_readings,
    unknown_result,
)
from test_control_pump_off_voids_waiting import hold_gate, pump_writes, wait_until, waiting_run

from growbridge.archive.models import ActionState, Channel, RightKind
from growbridge.control.device import Outcome
from growbridge.ports import Denied, PumpOffRequest
from growbridge.sim.fixtures import make_safety

LONG = 5.0  # a run that nothing ends would hold the pump this long


@pytest_asyncio.fixture
async def edge(edge_build):  # noqa: F811
    return await edge_build()


@pytest.fixture(autouse=True)
def long_runs_allowed(request):
    if "rig" in request.fixturenames:
        rig = request.getfixturevalue("rig")
        rig.bridge.settings = rig.bridge.settings.model_copy(update={"max_pump_seconds": LONG})


def press(request_id="off", operator="alice", trigger="operator", **extra) -> PumpOffRequest:
    return PumpOffRequest(request_id=request_id, operator=operator, trigger=trigger, **extra)


async def refused(rig, request, service=None) -> Denied:
    """The refusal of ``request``, which wrote nothing and stored nothing."""
    before = len(rig.writes())
    with pytest.raises(Denied) as error:
        await (service or rig.service).operator_pump_off(request)
    assert len(rig.writes()) == before
    assert rig.service.receipt(request.request_id) is None
    return error.value


async def running(rig, number) -> asyncio.Task:
    """An irrigation whose pump is on and which holds the gate no more."""
    request = rig.request(number, Channel.PUMP, 1, "pump")
    run = asyncio.create_task(rig.service.irrigate(request, LONG))
    await wait_until(lambda: rig.sim.on_event.is_set() and not rig.service.gate.locked())
    return run


# --- 1: sent without any write right -------------------------------------------------------------


async def test_it_is_sent_and_confirmed_without_any_write_right(rig):
    rig.sim.external_change("outlet", "O4", mOnOff=1)

    record = await rig.service.operator_pump_off(press(stage_id="s-1", experiment_id="e-1"))

    assert record.state is ActionState.CONFIRMED and record.confirmed_level == 0
    assert not pump_is_on(rig) and pump_writes(rig) == [0]
    assert (record.channel, record.planned_level, record.outlet) == (Channel.PUMP, 0, None)
    assert (record.right_number, record.right_kind) == (0, RightKind.PROTECTION)
    assert (record.operator, record.trigger) == ("alice", "operator")
    assert (record.stage_id, record.experiment_id) == ("s-1", "e-1")
    assert rig.sink.actions[-1] == record


@pytest.mark.parametrize(
    "condition", [interlock_set, old_path_unconfirmed, unknown_result, stale_readings]
)
async def test_no_condition_of_the_device_holds_it_back(rig, condition):
    await condition(rig)
    rig.sim.external_change("outlet", "O4", mOnOff=1)

    record = await rig.service.operator_pump_off(press())

    assert record.state is ActionState.CONFIRMED and not pump_is_on(rig)


async def test_it_leaves_the_rights_as_they_are(rig):
    number = rig.stage_right()

    await rig.service.operator_pump_off(press())

    assert rig.service.right(number).revoked_at is None
    assert [right.number for right in rig.service.ledger.active_rights("SIMULATED", 1)] == [number]


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
def test_a_request_never_carries_the_systems_own_trigger(trigger):
    with pytest.raises(ValidationError):
        press(trigger=trigger)


def test_a_request_has_nothing_to_choose_a_channel_or_a_level_with():
    fields = set(PumpOffRequest.model_fields)

    assert fields == {"request_id", "operator", "trigger", "stage_id", "experiment_id"}


# --- 2: a confirmed one clears nothing and is no evidence ----------------------------------------


async def test_a_confirmed_one_settles_nothing_and_is_no_evidence(edge):
    edge.session.fail_off = True
    await edge.service.irrigate(edge.pump(edge.manual_right()), PUMP_SECONDS)
    since = edge.clock.now()
    edge.session.fail_off = False
    held = edge.session.armed
    last = edge.service.last_pump_off_id()
    assert edge.service.interlocked() and held is not None

    record = await edge.service.operator_pump_off(press())

    assert record.state is ActionState.CONFIRMED
    assert edge.service.interlocked() is True
    assert [item.request_id for item in edge.service.unsettled_actions()] == ["run-1"]
    assert edge.control_events("pump_off") == []
    assert edge.session.armed == held and ("disarm",) not in edge.calls
    assert edge.service.pump_off_clearance(since) is None
    assert edge.service.last_pump_off_id() == last


# --- 3: what refuses it --------------------------------------------------------------------------


@pytest.mark.parametrize("operator", ["", "  "])
async def test_it_is_refused_without_an_operator(rig, operator):
    assert (await refused(rig, press(operator=operator))).reason == "not_operator"


async def test_it_is_refused_while_the_service_starts(rig, restart):
    fresh = restart()  # its startup has not run

    assert (await refused(rig, press(), fresh)).reason == "still_starting"


async def test_it_is_refused_while_controls_are_disabled(rig):
    rig.bridge.settings = rig.bridge.settings.model_copy(update={"controls_enabled": False})

    assert (await refused(rig, press())).reason == "controls_disabled"


async def test_it_is_refused_on_a_host_that_is_not_registered(rig, restart):
    other = restart(host_id="host-b")
    other.ready = True

    assert (await refused(rig, press(), other)).reason == "not_write_host"


async def test_without_a_link_it_is_refused_and_a_waiting_run_never_starts(rig):
    number = rig.manual_right()
    free, holder = await hold_gate(rig)
    run = await waiting_run(rig, number)
    rig.sim.drop(refuse_connect=True)

    error = await refused(rig, press())
    rig.sim.restore()
    async with asyncio.timeout(10):
        while not rig.bridge.connected:
            await asyncio.sleep(0.01)
    free.set()
    await holder

    assert error.reason == "no_live_link"
    assert (await run).state is ActionState.VOID
    assert pump_writes(rig) == []
    assert rig.service.interlocked() is False


# --- 4: the gate ---------------------------------------------------------------------------------


async def test_it_goes_before_queued_writes_and_after_the_one_on_its_way(rig):
    number = rig.stage_right()
    free, holder = await hold_gate(rig)
    light = asyncio.create_task(rig.service.submit(rig.request(number, Channel.LIGHT, 40, "light")))
    await wait_until(lambda: rig.service.receipt("light") is not None)
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    assert rig.writes() == []
    free.set()
    await holder

    assert (await off).state is ActionState.CONFIRMED
    assert (await light).state is ActionState.CONFIRMED
    keys = [command["params"]["keyPath"][1] for command in rig.writes()]
    assert keys[0] == "O4" and "light" in keys[1:]


async def link_lost(rig) -> None:
    rig.sim.drop(refuse_connect=True)


async def controls_off(rig) -> None:
    rig.bridge.settings = rig.bridge.settings.model_copy(update={"controls_enabled": False})


async def host_moved(rig) -> None:
    rig.db.execute("UPDATE control_host SET host_id = 'host-b'")


async def starting_again(rig) -> None:
    rig.service.ready = False


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (link_lost, "no_live_link"),
        (controls_off, "controls_disabled"),
        (host_moved, "not_write_host"),
        (starting_again, "still_starting"),
    ],
)
async def test_what_changes_while_it_waits_voids_it(rig, change, reason):
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    await change(rig)
    free.set()
    await holder

    with pytest.raises(Denied) as error:
        await off

    assert error.value.reason == reason
    record = rig.service.receipt("off")
    assert record.state is ActionState.VOID and record.error_code == "void_denied"
    assert record.error_params == {"denied_code": error.value.code}
    assert rig.writes() == [] and rig.service.interlocked() is False


async def test_one_voided_while_it_waits_keeps_that_void(rig):
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    rig.service.bump_recovery("restored")
    free.set()
    await holder

    with pytest.raises(Denied) as error:
        await off

    assert error.value.reason == "right_voided"
    assert rig.service.receipt("off").error_code == "void_recovery_changed"
    assert rig.writes() == []


async def test_a_hand_over_or_a_protection_write_does_not_void_it(rig):
    number = rig.manual_right()
    protection = rig.service.approve_safety(make_safety(), "alice")
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    others = [
        asyncio.create_task(rig.service.handover(number, "handed back")),
        asyncio.create_task(rig.service.submit(rig.request(protection, Channel.LIGHT, 0, "rule"))),
    ]
    await wait_until(lambda: rig.service.receipt("rule") is not None)
    free.set()
    await holder
    await asyncio.gather(*others)

    assert (await off).state is ActionState.CONFIRMED


async def test_it_ends_a_running_irrigation_early(rig):
    run = await running(rig, rig.manual_right())

    record = await rig.service.operator_pump_off(press())
    ended = await run

    assert record.state is ActionState.CONFIRMED and record.supersedes == "pump"
    assert ended.state is ActionState.CONFIRMED
    assert ended.ended_early_code == "pump_off_command" and ended.ran_seconds < LONG
    assert not pump_is_on(rig)


# --- the runs it ended stay known ----------------------------------------------------------------


async def test_the_ledger_says_which_waiting_run_it_ended_also_after_a_restart(rig, restart):
    free, holder = await hold_gate(rig)
    run = await waiting_run(rig, rig.manual_right())
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    free.set()
    await holder
    await off

    assert (await run).state is ActionState.VOID
    for service in (rig.service, restart()):
        assert service.ended_by_pump_off("pump") is True
        assert service.ended_by_pump_off("another") is False


@pytest.mark.parametrize("trigger", ["interlock", "watchdog"])
async def test_a_run_the_systems_own_pump_off_ended_is_not_named(rig, trigger):
    free, holder = await hold_gate(rig)
    run = await waiting_run(rig, rig.manual_right())
    assert await rig.service.pump_off(trigger) is True
    free.set()
    await holder

    assert (await run).state is ActionState.VOID
    assert rig.service.ended_by_pump_off("pump") is False


async def test_failing_to_note_the_runs_does_not_hold_it_back(rig, monkeypatch, caplog):
    free, holder = await hold_gate(rig)
    run = await waiting_run(rig, rig.manual_right())
    event = rig.service.ledger.event

    def broken(kind, detail, at):
        if kind == "pump_off_command":
            raise RuntimeError("disk full")
        event(kind, detail, at)

    monkeypatch.setattr(rig.service.ledger, "event", broken)
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    free.set()
    await holder

    assert (await off).state is ActionState.CONFIRMED and "disk full" in caplog.text
    assert (await run).state is ActionState.VOID
    assert rig.service.ended_by_pump_off("pump") is True  # by the run's own record


# --- every press stays known, also one that ended no run -----------------------------------------


async def test_the_ledger_says_when_it_was_pressed_also_after_a_restart(rig, restart):
    now = rig.service.clock.now()

    await rig.service.operator_pump_off(press())

    for service in (rig.service, restart()):
        assert service.operator_pressed_pump_off(now, now) is True
        assert service.operator_pressed_pump_off(now + 1, now + 9) is False
        assert service.operator_pressed_pump_off(now - 9, now - 1) is False


async def test_one_pressed_without_a_link_and_a_run_stays_known(rig):
    now = rig.service.clock.now()
    rig.sim.drop(refuse_connect=True)
    await wait_until(lambda: not rig.bridge.connected)

    assert (await refused(rig, press())).reason == "no_live_link"

    assert rig.service.operator_pressed_pump_off(now, rig.service.clock.now()) is True


async def test_one_refused_before_it_counts_and_the_systems_own_are_not_presses(rig):
    now = rig.service.clock.now()
    settings = rig.bridge.settings
    rig.bridge.settings = settings.model_copy(update={"controls_enabled": False})
    assert (await refused(rig, press())).reason == "controls_disabled"
    rig.bridge.settings = settings
    assert await rig.service.pump_off("interlock") is True

    assert rig.service.operator_pressed_pump_off(now, rig.service.clock.now()) is False


# --- 5: request ids ------------------------------------------------------------------------------


async def test_one_request_id_is_written_once(rig):
    first = await rig.service.operator_pump_off(press())

    again = await rig.service.operator_pump_off(press(trigger="manual", stage_id="s-1"))

    assert again == first and pump_writes(rig) == [0]


async def test_two_request_ids_are_written_twice(rig):
    for name in ("off-1", "off-2"):
        assert (await rig.service.operator_pump_off(press(name))).state is ActionState.CONFIRMED

    assert pump_writes(rig) == [0, 0]


async def test_another_operator_cannot_reuse_a_request_id(rig):
    await rig.service.operator_pump_off(press())

    with pytest.raises(Denied) as error:
        await rig.service.operator_pump_off(press(operator="bob"))

    assert error.value.reason == "request_id_reused" and pump_writes(rig) == [0]


async def test_the_request_id_of_another_write_is_refused(rig):
    number = rig.manual_right()
    await rig.service.submit(rig.request(number, Channel.PUMP, 0, "off"))

    with pytest.raises(Denied) as error:
        await rig.service.operator_pump_off(press())

    assert error.value.reason == "request_id_reused"


# --- 6 and 7: one that is not confirmed sets the interlock as it ends ----------------------------


@FAULTS
async def test_an_unconfirmed_one_sets_the_interlock(rig, fault):
    break_device(rig, fault)

    record = await rig.service.operator_pump_off(press())

    assert record.state in (ActionState.UNKNOWN, ActionState.FAILED)
    assert rig.service.interlocked() is True and interlock_events(rig) == ["off"]
    assert rig.service.last_pump_off_id() == "off"


async def test_a_confirmed_one_sets_no_interlock(rig):
    await rig.service.operator_pump_off(press())

    assert rig.service.interlocked() is False and interlock_events(rig) == []
    assert rig.service.last_pump_off_id() is None


async def test_one_cancelled_while_it_is_sent_sets_the_interlock(rig):
    begun = asyncio.Event()

    async def hangs(command):
        begun.set()
        await asyncio.Event().wait()

    rig.bridge.request_timeout = 30  # only the cancel ends the write
    rig.sim.send = hangs
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(begun.is_set)
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off

    assert rig.service.receipt("off").state is ActionState.MAYBE_SENT
    assert rig.service.interlocked() is True and interlock_events(rig) == ["off"]
    assert rig.service.last_pump_off_id() == "off"


async def test_one_cancelled_before_it_is_sent_sets_no_interlock(rig):
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off
    free.set()
    await holder

    assert rig.service.interlocked() is False and rig.writes() == []


async def test_one_that_ends_unknown_after_the_executors_cleared_the_interlock_sets_it_again(rig):
    await interlock(rig)
    begun, release = asyncio.Event(), asyncio.Event()

    async def first_is_lost(channel, level):
        if begun.is_set():
            return Outcome(ActionState.CONFIRMED)
        begun.set()
        await release.wait()
        return Outcome(ActionState.UNKNOWN, "no reply", error_code="pump_off_unconfirmed")

    rig.service.device.write = first_is_lost
    off = asyncio.create_task(rig.service.operator_pump_off(press()))
    await wait_until(begun.is_set)
    assert await rig.service.pump_off() is True
    assert rig.service.interlocked() is False
    release.set()

    assert (await off).state is ActionState.UNKNOWN
    assert rig.service.interlocked() is True and interlock_events(rig)[-1] == "off"


# --- 8: the interlock still leads back to the irrigation -----------------------------------------


async def test_an_interlock_set_by_a_press_leads_back_to_the_run_it_ended(edge):
    settings = edge.bridge.settings.model_copy(update={"max_pump_seconds": LONG})
    edge.bridge.settings = settings
    run = asyncio.create_task(edge.service.irrigate(edge.pump(edge.manual_right()), LONG))
    await wait_until(lambda: edge.session.on_event.is_set() and not edge.service.gate.locked())
    edge.session.fail_off = True

    record = await edge.service.operator_pump_off(press())
    assert (await run).state is ActionState.UNKNOWN
    assert record.state is ActionState.UNKNOWN and record.supersedes == "run-1"
    edge.service.ledger.event("interlock", {"request_id": "off"}, edge.clock.now())  # the latest
    edge.clock.advance(1)
    since = edge.clock.now()
    fired = {"at": since + 1, "request_id": "run-1", "sent": True, "error": None}
    edge.clock.advance(5)
    await edge.reconnect(fired=[fired])
    assert await edge.service.pump_off() is True
    await edge.service.take_edge_events()

    clearance = edge.service.pump_off_clearance(since)
    assert clearance is not None and clearance.edge_confirmed is True
    assert clearance.run_request_id == "run-1"


async def test_it_follows_the_latest_unsettled_pump_action_when_no_run_is_under_way(rig):
    await interlock(rig)

    failed = await rig.service.operator_pump_off(press("off-1"))
    again = await rig.service.operator_pump_off(press("off-2"))

    assert failed.supersedes == "irrigation-1" and again.supersedes == "off-1"


async def test_it_follows_nothing_when_nothing_is_unsettled(rig):
    await unknown_result(rig)  # a light write: no pump action

    assert (await rig.service.operator_pump_off(press())).supersedes is None
