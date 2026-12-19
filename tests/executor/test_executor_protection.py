"""Protection rules act in every stage state while the link is up (spec 7.5, 7.8)."""

import pytest

from growbridge.archive.models import Channel, Condition, RuleAction
from growbridge.ports import StageEventKind
from growbridge.sim.fixtures import humidity_rule, make_safety


def humid_light(**overrides):
    """A feedback rule on humidity that drives the light, the channel the overheat
    protection holds. It is on another sensor, so planning does not block it (spec non-goal)."""
    fields = {
        "id": "humid-light",
        "trigger": Condition(op=">", value=70),
        "recover": Condition(op="<", value=60),
        "duration_seconds": 10,
        "action": RuleAction(channel=Channel.LIGHT, level=80),
        "release": RuleAction(channel=Channel.LIGHT, level=50),
        "min_switch_seconds": 0,
    }
    return humidity_rule(**{**fields, **overrides})


async def light(rig) -> int:
    return (await rig.levels())[Channel.LIGHT]


def ended_detail(rig) -> dict:
    """What the stage history kept of the end event (confirmed, held)."""
    row = [row for row in rig.svc.history("stage-1") if row["event"] == "end_actions"][-1]
    return {key: row["detail"].get(key) for key in ("confirmed", "held")}


async def overheat(rig):
    """Above 35 C for more than the rule's 30 s."""
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    await rig.pass_time(31)
    await rig.tick()


async def put_stage_in(rig, situation):
    if situation == "paused":
        await rig.svc.pause_stage("stage-1", rig.op, "test")
    elif situation == "takeover":
        await rig.svc.takeover("stage-1", rig.op)
    else:
        await rig.interlock()


@pytest.mark.parametrize("situation", ["running", "paused", "takeover", "interlock"])
async def test_executor_protection_switches_the_light_off(rig, situation):
    await rig.start()
    await rig.tick()
    assert (await rig.levels())[Channel.LIGHT] == 60
    if situation != "running":
        await put_stage_in(rig, situation)

    await overheat(rig)

    assert (await rig.levels())[Channel.LIGHT] == 0


async def test_executor_protection_beats_the_timed_schedule_while_it_holds(rig):
    await rig.start()
    await rig.tick()
    await overheat(rig)

    for _ in range(3):
        await rig.pass_time(31)
        await rig.tick()

    assert (await rig.levels())[Channel.LIGHT] == 0


async def test_executor_returns_to_the_schedule_once_protection_clears(rig):
    await rig.start()
    await rig.tick()
    await overheat(rig)

    rig.sim.set_sensor("temp", 25)
    await rig.pass_time(31)
    await rig.tick()  # the trigger no longer holds
    await rig.pass_time(1)
    await rig.tick()

    assert (await rig.levels())[Channel.LIGHT] == 60


async def test_executor_protection_reasserts_when_the_light_is_switched_back_on(rig):
    await rig.start()
    await rig.tick()
    await overheat(rig)
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)

    await rig.pass_time(1)
    await rig.tick()

    assert (await rig.levels())[Channel.LIGHT] == 0


async def test_executor_protection_ignores_a_reading_that_is_too_old(rig):
    await rig.start()
    await rig.tick()
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    rig.clock.advance(31)  # no new telemetry: the reading is older than its validity

    await rig.tick()

    assert (await rig.levels())[Channel.LIGHT] == 60


async def test_executor_protection_still_dims_the_light_with_an_unconfirmed_transport(rig):
    await rig.start()
    await rig.tick()
    rig.sim.halt_confirmed = False
    await rig.control.confirm_transport_stopped()
    await rig.tick()
    assert rig.state() == "recovery_check"

    await overheat(rig)

    assert (await rig.levels())[Channel.LIGHT] == 0


# --- protection beats feedback rules and end actions (spec 7.4) ---------------------------------


async def test_executor_protection_holds_the_light_against_a_feedback_rule(rig):
    await rig.start(feedback_rules=(humid_light(),))
    await rig.tick()
    rig.sim.set_sensor("humi", 80)
    await overheat(rig)  # the rule's 10 s have passed when protection trips
    levels = [await light(rig)]

    for _ in range(6):
        await rig.pass_time(10)
        report = await rig.tick()
        levels.append(await light(rig))

    assert levels == [0] * 7
    assert all(level != 80 for _, level in rig.written())
    assert any("held by protection overheat-light-off" in reason for reason in report.denied)


async def test_executor_feedback_rule_acts_once_protection_releases(rig):
    await rig.start(feedback_rules=(humid_light(),))
    await rig.tick()
    rig.sim.set_sensor("humi", 80)
    await overheat(rig)
    # Held for 90 s more. The rule last saw its reading move it 121 s before the third
    # tick: if holding froze its state, that tick would read as a gap over the sheet's 120 s,
    # restart the timer, and the rule would wait another 10 s after protection releases.
    for _ in range(3):
        await rig.pass_time(30)
        await rig.tick()

    rig.sim.set_sensor("temp", 25)
    await rig.pass_time(1)
    await rig.tick()

    assert await light(rig) == 80


async def test_executor_feedback_release_is_held_while_protection_holds(rig):
    await rig.start(feedback_rules=(humid_light(),))
    await rig.tick()
    rig.sim.set_sensor("humi", 80)
    for seconds in (1, 11):
        await rig.pass_time(seconds)
        await rig.tick()
    assert await light(rig) == 80
    await overheat(rig)

    rig.sim.set_sensor("humi", 50)  # below the rule's recovery: it wants to release to 50
    for _ in range(4):
        await rig.pass_time(10)
        await rig.tick()
        assert await light(rig) == 0
    assert all(level != 50 for _, level in rig.written())

    rig.sim.set_sensor("temp", 25)
    await rig.pass_time(1)
    await rig.tick()
    assert await light(rig) == 50


async def test_executor_end_action_on_a_protected_channel_is_skipped(rig):
    end = (
        RuleAction(channel=Channel.LIGHT, level=100),
        RuleAction(channel=Channel.EXHAUST, level=10),
    )
    await rig.start(end_actions=end, duration_seconds=60)
    await rig.tick()
    await overheat(rig)

    await rig.pass_time(30)  # past the 60 s duration while protection holds the light
    await rig.tick()

    assert rig.state() == "ended"
    assert await light(rig) == 0
    assert (await rig.levels())[Channel.EXHAUST] == 10
    assert ended_detail(rig) == {"confirmed": True, "held": ["light"]}


async def test_executor_stage_ends_on_time_when_every_end_action_is_held(rig):
    end = (RuleAction(channel=Channel.LIGHT, level=100),)
    await rig.start(end_actions=end, duration_seconds=60)
    await rig.tick()
    await overheat(rig)

    await rig.pass_time(30)
    await rig.tick()

    assert rig.state() == "ended"
    assert await light(rig) == 0
    assert ended_detail(rig) == {"confirmed": True, "held": ["light"]}


async def test_protected_channels_lists_active_protection(rig):
    await rig.start()
    await rig.tick()
    assert rig.engine.protected_channels() == frozenset()

    await overheat(rig)

    assert rig.engine.protected_channels() == frozenset({Channel.LIGHT})


# --- re-sending a level the device does not confirm ---------------------------------------------


def offs(rig, since: int = 0) -> int:
    """How many light-off writes went out after the first ``since`` writes."""
    return rig.written()[since:].count(("light", 0))


async def each_second(rig, seconds: int) -> list[int]:
    """Tick once a second; the seconds, counted from now, in which the light was written off."""
    sent = []
    for second in range(1, seconds + 1):
        before = len(rig.written())
        await rig.pass_time(1)
        await rig.tick()
        if offs(rig, before):
            sent.append(second)
    return sent


def quick_overheat():
    """The overheat protection, acting on the first reading above 35 C."""
    rule = make_safety().rules[0].model_copy(update={"duration_seconds": 0})
    return make_safety(rules=(rule,))


async def test_executor_protection_whose_readback_keeps_failing_is_resent_every_30_seconds(rig):
    await rig.start()
    await rig.tick()
    rig.sim.ignore_keys = {"light"}  # answered, never applied: every read-back shows 60
    before = len(rig.written())
    await overheat(rig)
    assert offs(rig, before) == 1  # the first protection write is not held back

    assert await each_second(rig, 95) == [30, 60, 90]


async def test_executor_protection_with_an_unknown_result_is_resent_every_30_seconds(rig):
    await rig.start()
    await rig.tick()
    rig.sim.lose_replies = True  # applied, never answered: every result is unknown
    before = len(rig.written())
    await overheat(rig)
    assert offs(rig, before) == 1

    assert await each_second(rig, 65) == [30, 60]


@pytest.mark.parametrize("paused", [False, True])  # paused: no stage change cuts it short
async def test_executor_protection_correction_that_does_not_take_is_resent_every_30_seconds(
    rig, paused
):
    await rig.start()
    await rig.tick()
    if paused:
        await rig.svc.pause_stage("stage-1", rig.op, "test")
    await overheat(rig)  # confirmed off
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
    rig.sim.ignore_keys = {"light"}  # and held there: the correction never takes

    # the change is corrected in the next tick; the unconfirmed correction is then re-sent
    assert await each_second(rig, 65) == [1, 31, 61]


async def test_executor_protection_corrects_a_changed_level_at_once_after_a_confirmed_resend(rig):
    await rig.start()
    await rig.tick()
    rig.sim.ignore_keys = {"light"}
    await overheat(rig)
    rig.sim.ignore_keys = set()  # the device takes writes again
    assert await each_second(rig, 30) == [30]  # this re-send is confirmed
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)

    assert await each_second(rig, 1) == [1]
    assert await light(rig) == 0


async def test_executor_protection_first_write_of_a_new_trip_is_not_held_back(rig):
    await rig.start(safety=quick_overheat())
    await rig.tick()
    rig.sim.ignore_keys = {"light"}
    trips = []
    for temp in (40, 25, 40):  # trips, releases, trips again within two seconds
        rig.sim.set_sensor("temp", temp)
        trips.append(await each_second(rig, 1))

    assert trips == [[1], [], [1]]


async def test_executor_protection_two_levels_on_one_channel_are_each_sent_every_30_seconds(rig):
    off = quick_overheat().rules[0]
    dimmed = RuleAction(channel=Channel.LIGHT, level=20)
    dim = off.model_copy(update={"id": "dim", "action": dimmed})
    # approval now refuses such a set; one stored before that check still loads and acts
    await rig.start(safety=make_safety(rules=(off, dim)), stored=True)
    await rig.tick()
    rig.sim.set_sensor("temp", 40)  # both trip; each write is confirmed, then undone by the other
    sent = {0: [], 20: []}
    for second in range(1, 66):
        before = len(rig.written())
        await rig.pass_time(1)
        await rig.tick()
        for _, level in rig.written()[before:]:
            sent[level].append(second)

    assert sent == {0: [1, 31, 61], 20: [1, 31, 61]}


async def test_executor_protection_write_that_never_left_the_host_is_retried_at_once(rig):
    await rig.start()
    await rig.tick()
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await rig.tick()
    original, failed = rig.bridge.configuration, []

    async def fails_once():
        if not failed:
            failed.append(True)
            raise ConnectionError("configuration read failed")
        return await original()

    rig.bridge.configuration = fails_once
    await rig.pass_time(31)
    await rig.tick()  # the trip: the write is built from the configuration, so it is not sent
    assert failed and await light(rig) == 60

    assert await each_second(rig, 1) == [1]
    assert await light(rig) == 0


async def test_executor_protection_write_that_never_leaves_the_host_is_bounded_too(rig):
    await rig.start()
    await rig.tick()

    async def offline():
        raise ConnectionError("configuration read failed")

    rig.bridge.configuration = offline  # no write can be built, so none is ever sent
    rig.sim.set_sensor("temp", 40)
    attempts = []
    for second in range(70):
        await rig.pass_time(1)
        report = await rig.tick()
        if any(":protect:" in request for request in report.writes):  # one ledger record each
            attempts.append(second)

    # the trip at 30 s, two immediate retries, then once per 30 s
    assert attempts == [30, 31, 32, 62]


@pytest.mark.parametrize("change", ["pause", "takeover"])
async def test_executor_protection_corrects_a_change_at_once_after_a_stage_change(rig, change):
    await rig.start()
    await rig.tick()
    await overheat(rig)  # confirmed off; the stage change below comes within 30 s of it
    if change == "pause":
        await rig.svc.pause_stage("stage-1", rig.op, "test")
        rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)  # on the panel
    else:
        await rig.svc.takeover("stage-1", rig.op)
        await rig.manual_write(Channel.LIGHT, 60)
    assert await light(rig) == 60

    assert await each_second(rig, 1) == [1]
    assert await light(rig) == 0


async def test_executor_protection_corrects_at_once_once_a_later_read_shows_the_level(rig):
    await rig.start()
    await rig.tick()
    await rig.svc.pause_stage("stage-1", rig.op, "test")  # no stage events while it plays out
    await overheat(rig)  # confirmed off
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
    rig.sim.ignore_keys = {"light"}
    assert await each_second(rig, 1) == [1]  # corrected at once; the correction does not take
    rig.sim.external_change("device", "light", mOnOff=0, mLevel=0)  # back off by itself
    assert await each_second(rig, 2) == []  # a read shows the level again
    rig.sim.ignore_keys = set()
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)

    assert await each_second(rig, 1) == [1]
    assert await light(rig) == 0


async def test_executor_protection_level_read_after_a_stage_change_is_watched_for_changes(rig):
    await rig.start(stages=("vegetative", "flowering"))
    await rig.tick()
    await overheat(rig)  # confirmed off
    await rig.start_next_stage("stage-2", experiment_id="experiment-stage-1")
    assert await each_second(rig, 1) == []  # a read shows the level: nothing to write
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)
    rig.sim.ignore_keys = {"light"}  # the correction does not take

    await rig.pass_time(1)
    report = await rig.tick()

    # reported at once, as when the level had been written in this stage
    assert StageEventKind.EXTERNAL_CHANGE in report.reported
    assert rig.state("stage-2") == "paused"
