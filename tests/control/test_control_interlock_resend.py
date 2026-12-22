"""What the executor relies on when it leaves out a repeat of the interlock's pump-off: the pump
reading names the link it came over, and no pump run is accepted while the interlock is set."""

import asyncio

import pytest
from test_control_interlock import interlock

from growbridge.archive.models import Channel
from growbridge.ports import Denied


async def test_the_pump_reading_names_the_same_link_until_the_link_is_made_again(rig):
    await rig.refresh()
    first = rig.service.pump_reading()
    await rig.refresh()
    assert first.link is not None
    assert rig.service.pump_reading().link is first.link

    rig.sim.drop()
    async with asyncio.timeout(10):
        while not (rig.service.connected() and rig.service.pump_reading().mono):
            await asyncio.sleep(0.01)

    assert rig.service.pump_reading().link is not None
    assert rig.service.pump_reading().link is not first.link


async def test_the_link_stays_out_of_a_dumped_pump_reading(rig):
    await rig.refresh()
    assert rig.service.pump_reading().link is not None
    assert "link" not in rig.service.pump_reading().model_dump()


async def test_no_run_is_accepted_after_a_confirmed_pump_off_that_leaves_the_interlock_set(rig):
    await interlock(rig)
    rig.sim.fail_off = False
    rig.sim.halt_confirmed = False
    await rig.service.confirm_transport_stopped()
    assert await rig.service.pump_off() is True and rig.service.interlocked()
    writes = len(rig.writes())

    number = rig.manual_right()
    with pytest.raises(Denied) as refused:
        await rig.service.irrigate(rig.request(number, Channel.PUMP, 1, "again"), 0.02)

    assert refused.value.code == "interlock"
    async with asyncio.timeout(5):
        await rig.service.irrigation_ended()  # nothing accepted is left waiting
    assert len(rig.writes()) == writes
