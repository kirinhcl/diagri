"""A person's pump-off (a manual or hand right, the pump channel, level 0, no outlet number) is sent
while the interlock is set, the old write path is unconfirmed, a result is unknown or the readings
are stale. It never clears the interlock and settles nothing, also when it is confirmed. Who may
write is unchanged, and so is every other write.

The tests synchronise on events and on the ledger, never on a fixed sleep.
"""

import asyncio

import pytest
import pytest_asyncio
from test_control_edge_guard import build as edge_build  # noqa: F401  # a fixture, renamed
from test_control_interlock import PUMP_SECONDS, interlock, irrigate
from test_control_pump_off_voids_waiting import hold_gate, pump_writes, wait_until

from growbridge.archive.models import ActionState, Channel, RightKind, RuleAction
from growbridge.control.device import Outcome
from growbridge.control.service import PUMP_OFF_TRIES
from growbridge.ports import ActionRequest, Denied, RightScope
from growbridge.sim.fixtures import make_safety

DEVICE = "SIMULATED"
PERSONS = [RightKind.MANUAL, RightKind.HAND]
PUMP_OFF = RuleAction(channel=Channel.PUMP, level=0)


@pytest_asyncio.fixture
async def edge(edge_build):  # noqa: F811
    return await edge_build()


@pytest.fixture
def grant(rig):
    """A right of any kind that covers the pump (and the light, unless it lists its levels)."""

    def make(kind):
        listed = kind is RightKind.CARE
        scope = RightScope(
            device_id=DEVICE,
            channels=(Channel.PUMP,) if listed else (Channel.LIGHT, Channel.PUMP),
            levels=(PUMP_OFF,) if listed else (),
            stage_id="stage-1" if kind is RightKind.STAGE else None,
        )
        operator = "alice" if kind in (*PERSONS, RightKind.TEST) else None
        return rig.service.grant(kind, scope, operator=operator)

    return make


def pump_is_on(rig) -> bool:
    return rig.sim.config["outlet"]["O4"]["mOnOff"] == 1


async def refused(rig, request) -> Denied:
    """The refusal of ``request``, which wrote nothing and stored no intent."""
    before = len(rig.writes())
    with pytest.raises(Denied) as error:
        await rig.service.submit(request)
    assert len(rig.writes()) == before
    assert rig.service.receipt(request.request_id) is None
    return error.value


async def interlock_set(rig) -> None:
    rig.service._set_interlock("irrigation-0")


async def old_path_unconfirmed(rig) -> None:
    rig.sim.halt_confirmed = False
    assert await rig.service.confirm_transport_stopped() is False


async def unknown_result(rig) -> None:
    number = rig.manual_right(channels=(Channel.LIGHT,))
    rig.sim.lose_replies = True
    lost = await rig.service.submit(rig.request(number, Channel.LIGHT, 40, "lost"))
    rig.sim.lose_replies = False
    assert lost.state is ActionState.UNKNOWN


async def stale_readings(rig) -> None:
    rig.clock.advance(rig.bridge.settings.stale_seconds + 1)
    assert rig.bridge.health()["stale"]


CONDITIONS = [
    pytest.param(interlock_set, "pump_unconfirmed", id="interlock"),
    pytest.param(old_path_unconfirmed, "old_path_running", id="old-path"),
    pytest.param(unknown_result, "unknown_result", id="unknown-result"),
    pytest.param(stale_readings, "stale", id="stale"),
]


# --- 1 and 2: sent in the interlock, which stays -------------------------------------------------


@pytest.mark.parametrize("old_path_stopped", [True, False])
@pytest.mark.parametrize("kind", PERSONS)
async def test_it_is_sent_in_the_interlock_and_the_interlock_stays(
    rig, grant, kind, old_path_stopped
):
    await interlock(rig)
    rig.sim.fail_off = False
    if not old_path_stopped:
        await old_path_unconfirmed(rig)
    assert pump_is_on(rig)

    record = await rig.service.submit(rig.request(grant(kind), Channel.PUMP, 0, "off"))

    assert record.state is ActionState.CONFIRMED
    assert (record.right_kind, record.operator, record.trigger) == (kind, "alice", "test")
    assert not pump_is_on(rig)
    assert rig.service.interlocked() is True


async def test_a_confirmed_one_settles_nothing_and_is_no_evidence(edge):
    edge.session.fail_off = True
    right = edge.manual_right()
    await edge.service.irrigate(edge.pump(right), PUMP_SECONDS)
    since = edge.clock.now()
    edge.session.fail_off = False
    held = edge.session.armed
    assert edge.service.interlocked() and held is not None
    request = ActionRequest(
        request_id="off", right_number=right, channel=Channel.PUMP, level=0, trigger="test"
    )

    record = await edge.service.submit(request)

    assert record.state is ActionState.CONFIRMED
    assert [item.request_id for item in edge.service.unsettled_actions()] == ["run-1"]
    assert edge.control_events("pump_off") == []
    assert edge.session.armed == held and ("disarm",) not in edge.calls
    assert edge.service.pump_off_clearance(since) is None
    assert edge.service.interlocked() is True


# --- 3: each condition alone ---------------------------------------------------------------------


@pytest.mark.parametrize(("condition", "reason"), CONDITIONS)
@pytest.mark.parametrize("kind", PERSONS)
async def test_each_condition_lets_it_through_and_still_refuses_dimming(
    rig, grant, kind, condition, reason
):
    number = grant(kind)
    rig.sim.external_change("outlet", "O4", mOnOff=1)
    await condition(rig)

    dimming = await refused(rig, rig.request(number, Channel.LIGHT, 10))
    record = await rig.service.submit(rig.request(number, Channel.PUMP, 0))

    assert dimming.reason == reason
    assert record.state is ActionState.CONFIRMED and not pump_is_on(rig)


# --- 4: who may write is unchanged ---------------------------------------------------------------


async def test_it_is_refused_while_the_service_starts(rig, restart):
    await interlock(rig)
    rig.sim.fail_off = False
    fresh = restart()  # its startup has not run
    scope = RightScope(device_id=DEVICE, channels=(Channel.PUMP,))
    number = fresh.grant(RightKind.MANUAL, scope, operator="alice")
    before = len(rig.writes())

    with pytest.raises(Denied) as error:
        await fresh.submit(rig.request(number, Channel.PUMP, 0))

    assert error.value.reason == "still_starting"
    assert len(rig.writes()) == before


@pytest.mark.parametrize("interlocked", [True, False])
async def test_it_is_refused_without_a_link(rig, interlocked):
    if interlocked:
        await interlock(rig)
        rig.sim.fail_off = False
    number = rig.manual_right()
    rig.sim.drop(refuse_connect=True)

    error = await refused(rig, rig.request(number, Channel.PUMP, 0))

    assert error.reason == "no_live_link"


async def test_it_is_refused_under_a_revoked_right(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right()
    await rig.service.handover(number, "handed back")

    error = await refused(rig, rig.request(number, Channel.PUMP, 0))

    assert error.reason == "right_revoked"


async def test_it_is_refused_when_the_right_does_not_cover_the_pump(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right(channels=(Channel.LIGHT,))

    error = await refused(rig, rig.request(number, Channel.PUMP, 0))

    assert error.reason == "right_channel"


async def test_it_is_refused_while_controls_are_disabled(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right()
    rig.bridge.settings = rig.bridge.settings.model_copy(update={"controls_enabled": False})

    error = await refused(rig, rig.request(number, Channel.PUMP, 0))

    assert error.code == "controls_disabled"


# --- 5: no other write gets wider ----------------------------------------------------------------


@pytest.mark.parametrize("kind", [RightKind.STAGE, RightKind.CARE, RightKind.TEST])
async def test_the_pump_off_of_another_right_is_still_refused(rig, grant, kind):
    await interlock(rig)
    rig.sim.fail_off = False

    error = await refused(rig, rig.request(grant(kind), Channel.PUMP, 0))

    assert error.reason == "pump_unconfirmed"


@pytest.mark.parametrize("kind", [RightKind.STAGE, RightKind.TEST])
@pytest.mark.parametrize(("condition", "reason"), CONDITIONS)
async def test_each_condition_still_holds_the_pump_off_of_another_right(
    rig, grant, kind, condition, reason
):
    await condition(rig)

    error = await refused(rig, rig.request(grant(kind), Channel.PUMP, 0))

    assert error.reason == reason


@pytest.mark.parametrize("kind", PERSONS)
async def test_a_person_still_cannot_start_the_pump_in_the_interlock(rig, grant, kind):
    await interlock(rig)
    rig.sim.fail_off = False
    number = grant(kind)

    switched = await refused(rig, rig.request(number, Channel.PUMP, 1))
    writes = len(rig.writes())
    with pytest.raises(Denied) as run:
        await rig.service.irrigate(rig.request(number, Channel.PUMP, 1), PUMP_SECONDS)

    assert switched.reason == "pump_on_forbidden"
    assert run.value.reason == "pump_unconfirmed"
    assert len(rig.writes()) == writes


@pytest.mark.parametrize("kind", PERSONS)
async def test_the_pump_outlet_by_its_number_is_still_refused(rig, grant, kind):
    await interlock(rig)
    rig.sim.fail_off = False
    outlet = rig.bridge.settings.pump_outlet

    error = await refused(rig, rig.request(grant(kind), Channel.PUMP, 0, outlet=outlet))

    assert error.reason == "outlet_not_switchable"


async def test_restoring_the_pump_block_is_no_pump_off(rig, grant):
    number = grant(RightKind.MANUAL)
    snapshot = await rig.service.snapshot(Channel.PUMP)
    await interlock(rig)
    rig.sim.fail_off = False
    writes = len(rig.writes())
    request = rig.request(number, Channel.PUMP, snapshot.level)

    with pytest.raises(Denied) as error:
        await rig.service.restore(request, snapshot)

    assert snapshot.level == 0 and error.value.reason == "pump_unconfirmed"
    assert len(rig.writes()) == writes


# --- 6 and 7: the check at the gate is the one it was queued under -------------------------------


async def test_it_is_sent_after_the_run_it_ended_set_the_interlock(rig):
    """The run's own pump-off goes first and fails; the person's waits behind it."""
    number = rig.manual_right()
    failing = PUMP_OFF_TRIES
    send = rig.sim.send

    async def first_offs_fail(command):
        nonlocal failing
        block = command["params"].get("O4")
        if block is not None and block["mOnOff"] == 0 and failing:
            failing -= 1
            raise ConnectionError("simulated: this pump-off is lost")
        await send(command)

    rig.sim.send = first_offs_fail
    run = asyncio.create_task(irrigate(rig, seconds=rig.bridge.settings.max_pump_seconds))
    await wait_until(lambda: rig.sim.on_event.is_set() and not rig.service.gate.locked())
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: len(rig.service.gate._waiters) == 2)  # both pump-offs wait
    free.set()
    await holder

    ended, record = await run, await off

    assert ended.state is ActionState.UNKNOWN and failing == 0
    assert record.state is ActionState.CONFIRMED and not pump_is_on(rig)
    assert rig.service.interlocked() is True


@pytest.mark.parametrize("condition", [interlock_set, old_path_unconfirmed, stale_readings])
async def test_a_condition_that_begins_while_it_waits_does_not_hold_it(rig, condition):
    number = rig.manual_right()
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    await condition(rig)
    free.set()
    await holder

    assert (await off).state is ActionState.CONFIRMED


async def test_a_result_that_becomes_unknown_while_it_waits_does_not_hold_it(rig):
    number = rig.manual_right(channels=(Channel.LIGHT, Channel.PUMP))
    begun, release = asyncio.Event(), asyncio.Event()
    send = rig.sim.send

    async def light_is_lost(command):
        if "light" in command["params"]:
            begun.set()
            await release.wait()
            raise ConnectionError("simulated: no receipt")
        await send(command)

    rig.sim.send = light_is_lost
    light = asyncio.create_task(rig.service.submit(rig.request(number, Channel.LIGHT, 40)))
    await begun.wait()
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    release.set()

    assert (await light).state is ActionState.UNKNOWN
    assert (await off).state is ActionState.CONFIRMED


async def test_it_is_voided_when_its_right_is_handed_back_while_it_waits(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right()
    writes = len(rig.writes())
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    handover = asyncio.create_task(rig.service.handover(number, "handed back"))
    await wait_until(lambda: rig.service.receipt("off").state is ActionState.VOID)
    free.set()
    await holder
    await handover

    with pytest.raises(Denied) as error:
        await off

    assert error.value.reason == "right_voided"
    assert len(rig.writes()) == writes


async def test_it_is_voided_when_the_link_is_lost_while_it_waits(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right()
    writes = len(rig.writes())
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    rig.sim.drop(refuse_connect=True)
    free.set()
    await holder

    with pytest.raises(Denied) as error:
        await off

    assert error.value.reason == "no_live_link"
    assert rig.service.receipt("off").state is ActionState.VOID
    assert len(rig.writes()) == writes


# --- 8: one that is not confirmed is the pump-off the executor looks at --------------------------


@pytest.mark.parametrize(
    ("fault", "state"),
    [
        ({"fail_off": True}, ActionState.UNKNOWN),
        ({"reject_keys": {"O4"}}, ActionState.FAILED),
        ({"lose_replies": True}, ActionState.UNKNOWN),
    ],
    ids=["fail-off", "reject", "lose-replies"],
)
async def test_an_unconfirmed_one_becomes_the_last_pump_off(rig, fault, state):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right()
    for name, value in fault.items():
        setattr(rig.sim, name, value)

    record = await rig.service.submit(rig.request(number, Channel.PUMP, 0, "off"))

    assert record.state is state
    assert rig.service.last_pump_off_id() == "off"
    assert rig.service.interlocked() is True


async def test_a_confirmed_one_is_not_the_last_pump_off(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    await old_path_unconfirmed(rig)
    assert await rig.service.pump_off() is True and rig.service.interlocked()
    executors = rig.service.last_pump_off_id()

    record = await rig.service.submit(rig.request(rig.manual_right(), Channel.PUMP, 0, "off"))

    assert record.state is ActionState.CONFIRMED
    assert executors is not None and rig.service.last_pump_off_id() == executors


async def test_one_cancelled_while_it_is_sent_becomes_the_last_pump_off(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    number = rig.manual_right()
    begun = asyncio.Event()
    send = rig.sim.send

    async def hangs(command):
        if command["method"] == "setConfigField":
            begun.set()
            await asyncio.Event().wait()
        await send(command)

    rig.bridge.request_timeout = 30  # only the cancel ends the write
    rig.sim.send = hangs
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(begun.is_set)
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off

    assert rig.service.receipt("off").state is ActionState.MAYBE_SENT
    assert rig.service.last_pump_off_id() == "off"
    assert rig.service.interlocked() is True


async def test_one_cancelled_before_it_is_sent_is_not_the_last_pump_off(rig):
    number = rig.manual_right()
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off
    free.set()
    await holder

    assert rig.service.last_pump_off_id() is None
    assert pump_writes(rig) == []


# --- 9: one that is not confirmed sets the interlock, so the executor repeats the pump-off -------

FAULTS = pytest.mark.parametrize(
    "fault",
    [{"fail_off": True}, {"reject_keys": {"O4"}}, {"lose_replies": True}],
    ids=["fail-off", "reject", "lose-replies"],
)


def break_device(rig, fault) -> None:
    for name, value in fault.items():
        setattr(rig.sim, name, value)


def interlock_events(rig) -> list[str]:
    return [event["request_id"] for event in rig.service.ledger.events("interlock")]


@FAULTS
@pytest.mark.parametrize("kind", PERSONS)
async def test_an_unconfirmed_one_sets_the_interlock(rig, grant, kind, fault):
    break_device(rig, fault)

    record = await rig.service.submit(rig.request(grant(kind), Channel.PUMP, 0, "off"))

    assert record.state is not ActionState.CONFIRMED
    assert rig.service.interlocked() is True
    assert interlock_events(rig) == ["off"]


@pytest.mark.parametrize("kind", PERSONS)
async def test_a_confirmed_one_sets_no_interlock(rig, grant, kind):
    record = await rig.service.submit(rig.request(grant(kind), Channel.PUMP, 0, "off"))

    assert record.state is ActionState.CONFIRMED
    assert rig.service.interlocked() is False and interlock_events(rig) == []


@pytest.mark.parametrize("kind", PERSONS)
async def test_one_cancelled_while_it_is_sent_sets_the_interlock(rig, grant, kind):
    begun = asyncio.Event()

    async def hangs(command):
        begun.set()
        await asyncio.Event().wait()

    number = grant(kind)
    rig.bridge.request_timeout = 30  # only the cancel ends the write
    rig.sim.send = hangs
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(begun.is_set)
    assert rig.service.interlocked() is False
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off

    assert rig.service.interlocked() is True and interlock_events(rig) == ["off"]


async def test_one_that_was_never_sent_sets_no_interlock(rig):
    number = rig.manual_right()
    free, holder = await hold_gate(rig)
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(lambda: rig.service.receipt("off") is not None)
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off
    free.set()
    await holder

    assert rig.service.interlocked() is False


async def test_one_that_ends_unknown_after_the_interlock_was_cleared_sets_it_again(rig):
    """The executor's pump-off is confirmed and clears the interlock while a person's is sent."""
    await interlock(rig)
    number = rig.manual_right()
    begun, release = asyncio.Event(), asyncio.Event()

    async def first_is_lost(channel, level):
        if begun.is_set():
            return Outcome(ActionState.CONFIRMED)
        begun.set()
        await release.wait()
        return Outcome(ActionState.UNKNOWN, "no reply", error_code="pump_off_unconfirmed")

    rig.service.device.write = first_is_lost
    off = asyncio.create_task(rig.service.submit(rig.request(number, Channel.PUMP, 0, "off")))
    await wait_until(begun.is_set)
    assert await rig.service.pump_off() is True
    assert rig.service.interlocked() is False
    release.set()

    assert (await off).state is ActionState.UNKNOWN
    assert rig.service.interlocked() is True
    assert interlock_events(rig)[-1] == "off"


@FAULTS
@pytest.mark.parametrize("kind", [RightKind.STAGE, RightKind.CARE, RightKind.TEST])
async def test_an_unconfirmed_pump_off_of_another_right_sets_no_interlock(rig, grant, kind, fault):
    number = grant(kind)
    break_device(rig, fault)

    record = await rig.service.submit(rig.request(number, Channel.PUMP, 0, "off"))

    assert record.state is not ActionState.CONFIRMED
    assert rig.service.last_pump_off_id() == "off"
    assert rig.service.interlocked() is False


async def test_a_persons_unconfirmed_light_write_sets_no_interlock(rig):
    await unknown_result(rig)

    assert rig.service.interlocked() is False


async def test_an_unconfirmed_write_on_another_channel_is_no_pump_off(rig):
    await unknown_result(rig)

    assert rig.service.last_pump_off_id() is None


async def test_the_same_holds_for_a_protection_rules_pump_off(rig):
    rule = make_safety().rules[0].model_copy(update={"action": PUMP_OFF})
    protection = rig.service.approve_safety(make_safety(rules=(rule,)), "alice")
    confirmed = await rig.service.submit(rig.request(protection, Channel.PUMP, 0, "first"))
    assert confirmed.state is ActionState.CONFIRMED
    assert rig.service.last_pump_off_id() is None
    rig.sim.fail_off = True

    await rig.service.submit(rig.request(protection, Channel.PUMP, 0, "second"))

    assert rig.service.last_pump_off_id() == "second"
