"""FakeControl keeps up with the methods ControlPort gained for the pump watchdog."""

from growbridge.sim.control import FakeControl


async def test_fake_control_answers_the_pump_watchdog_methods():
    control = FakeControl()
    assert control.irrigating() is False
    assert control.pump_reading().mono == 0.0
    assert control.last_cycle_end() is None
    assert control.last_pump_off_id() is None

    assert await control.pump_off(trigger="watchdog") is True

    assert control.last_pump_off_id() == "pumpoff-watchdog"
    assert await control.pump_off() is True


def test_fake_control_says_whether_the_control_ledger_is_locked():
    control = FakeControl()
    assert control.ledger_locked() is False

    control.locked = True

    assert control.ledger_locked() is True


async def test_fake_control_has_no_action_records_to_archive():
    control = FakeControl()

    await control.catch_up_archive()

    assert control.unarchived_actions("experiment-1") == ()
    assert control.actions_compared() is True


async def test_fake_controls_record_the_stop_and_refuse_a_run_after_it():
    import pytest

    from growbridge.archive.models import Channel, RightKind
    from growbridge.ports import ActionRequest, Denied, RightScope
    from growbridge.sim.control import WritingFakeControl

    control = WritingFakeControl()
    number = control.grant(RightKind.MANUAL, RightScope(device_id="SIMULATED"), operator="a")
    control.close_for_stop()
    await control.irrigation_ended()
    await control.writes_ended()

    assert control.log[-3:] == [("close_for_stop",), ("irrigation_ended",), ("writes_ended",)]
    request = ActionRequest(
        request_id="p", right_number=number, channel=Channel.PUMP, level=1, trigger="t"
    )
    with pytest.raises(Denied) as refused:
        await control.irrigate(request, 1.0)
    assert refused.value.reason == "serve_stopping"


async def test_writing_fake_control_switches_the_pump_off_without_a_right():
    from growbridge.archive.models import ActionState, Channel
    from growbridge.ports import PumpOffRequest
    from growbridge.sim.control import WritingFakeControl

    control = WritingFakeControl()
    control.levels[Channel.PUMP] = 1

    off = PumpOffRequest(request_id="off-1", operator="alice", trigger="operator")
    record = await control.operator_pump_off(off)

    assert record.state is ActionState.CONFIRMED and control.levels[Channel.PUMP] == 0
    assert (record.right_number, record.operator) == (0, "alice")
    assert control.receipt("off-1") == record and not control.interlocked()
    assert control.operator_pressed_pump_off(record.created_at, record.created_at)
    assert not control.operator_pressed_pump_off(record.created_at - 9, record.created_at - 1)
    control.not_taken = True

    failed = await control.operator_pump_off(off.model_copy(update={"request_id": "off-2"}))

    assert failed.state is ActionState.FAILED
    assert control.interlocked() and control.last_pump_off_id() == "off-2"


async def test_writing_fake_control_writes_snapshots_and_restores():
    from growbridge.archive.models import ActionState, Channel, RightKind
    from growbridge.ports import ActionRequest, RightScope
    from growbridge.sim.control import WritingFakeControl

    control = WritingFakeControl()
    control.levels[Channel.LIGHT] = 20
    scope = RightScope(device_id="SIMULATED", channels=(Channel.LIGHT,))
    number = control.grant(RightKind.TEST, scope, operator="alice")
    snapshot = await control.snapshot(Channel.LIGHT)

    def request(level, rid):
        return ActionRequest(
            request_id=rid, right_number=number, channel=Channel.LIGHT, level=level, trigger="t"
        )

    on = await control.submit(request(100, "on"))
    assert on.state is ActionState.CONFIRMED and control.levels[Channel.LIGHT] == 100
    back = await control.restore(request(20, "back"), snapshot)
    assert back.state is ActionState.CONFIRMED and control.levels[Channel.LIGHT] == 20
    control.fail_restore = True
    assert (await control.restore(request(20, "again"), snapshot)).state is ActionState.FAILED


async def test_writing_fake_control_switches_outlets_and_keeps_the_stage():
    from growbridge.archive.models import ActionState, Channel, RightKind
    from growbridge.ports import ActionRequest, RightScope
    from growbridge.sim.control import WritingFakeControl

    control = WritingFakeControl()
    control.levels[Channel.EXHAUST] = 40
    scope = RightScope(device_id="SIMULATED", channels=(Channel.EXHAUST,))
    number = control.grant(RightKind.HAND, scope, operator="alice")
    request = ActionRequest(
        request_id="o1",
        right_number=number,
        channel=Channel.EXHAUST,
        level=0,
        trigger="hand:s1",
        outlet=2,
        stage_id="stage-1",
        experiment_id="exp-1",
    )

    record = await control.submit(request)
    state = await control.read_state()

    assert record.state is ActionState.CONFIRMED
    assert (record.outlet, record.stage_id, record.experiment_id) == (2, "stage-1", "exp-1")
    assert state.outlets[2] is False
    assert state.levels[Channel.EXHAUST] == 40  # an outlet switch leaves the level alone
    assert ("submit", Channel.EXHAUST, 0, "o1") in control.log
