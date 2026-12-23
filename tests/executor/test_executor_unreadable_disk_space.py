"""The free disk space cannot be read: protection, care and idle writes and every pump-off still go
out. Only the stage's own write needs the answer; without it the tick fails, after protection."""

import pytest
import pytest_asyncio
from executor_helpers import STAGE

from growbridge.archive.models import Channel, Condition, ProtectionRule, RuleAction
from growbridge.archive.storage import StorageGuard
from growbridge.sim.fixtures import make_safety

ERROR = "disk space not readable"


def unreadable(_path):
    raise OSError(ERROR)


@pytest_asyncio.fixture
async def rig(make_rig, tmp_path):
    guard = StorageGuard(tmp_path, 1000, 100, usage=unreadable)
    idle = (RuleAction(channel=Channel.LIGHT, level=20),)
    return await make_rig(allow=guard.allows, idle_levels=idle)


async def light(rig) -> int:
    return (await rig.levels())[Channel.LIGHT]


def light_on(rig) -> None:
    rig.sim.external_change("device", "light", mOnOff=1, mLevel=60)


async def failed_tick(rig) -> None:
    """The stage's own write could not be decided: visible, and no completed evaluation."""
    beat = rig.engine.heartbeat()
    with pytest.raises(OSError, match=ERROR):
        await rig.tick()
    assert rig.engine.heartbeat() == beat


async def test_protection_holds_its_level_on_every_tick_while_the_stage_write_fails(rig):
    await rig.start()
    light_on(rig)
    rig.sim.set_sensor("temp", 40)
    await rig.pass_time(1)
    await failed_tick(rig)  # the overheat rule starts to count
    assert await light(rig) == 60
    await rig.pass_time(31)

    for _ in range(4):
        await failed_tick(rig)
        assert await light(rig) == 0
        light_on(rig)  # someone switches it on again: corrected at the next tick
        await rig.pass_time(1)

    triggers = [record.trigger for record in rig.sink.actions]
    assert set(triggers) == {"protect:overheat-light-off"}  # no stage write got through


async def test_a_protection_pump_off_goes_out(rig):
    rule = ProtectionRule(
        id="wet-pump-off",
        sensor="humi",
        unit="%",
        validity_seconds=20,
        trigger=Condition(op=">", value=90),
        duration_seconds=0,
        action=RuleAction(channel=Channel.PUMP, level=0),
    )
    await rig.start(safety=make_safety(rules=(rule,)))
    rig.sim.set_sensor("humi", 95)
    await rig.pass_time(1)
    sent = len(rig.written())

    await failed_tick(rig)

    assert rig.written()[sent:] == [("O4", 0)]  # what the device received
    assert "protect:wet-pump-off" in [record.trigger for record in rig.sink.actions]


async def test_the_interlock_pump_off_goes_out(rig):
    await rig.start()
    rig.control._set_interlock("irrigation-1")
    sent = len(rig.written())

    await failed_tick(rig)

    assert rig.written()[sent:] == [("O4", 0)]
    assert rig.control.receipt(rig.control.last_pump_off_id()).trigger == "interlock"
    assert not rig.control.interlocked()  # sent and confirmed


async def test_a_care_write_goes_out_and_the_tick_completes(rig):
    await rig.start()
    await rig.svc.pause_stage(STAGE, rig.op, "test")
    sent = len(rig.written())

    await rig.tick()

    assert rig.written()[sent:] == [("light", 60)]


async def test_an_idle_level_goes_out_without_a_stage(rig):
    await rig.svc.restore_care()
    sent = len(rig.written())

    await rig.tick()

    assert rig.written()[sent:] == [("light", 20)]
