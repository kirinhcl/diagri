"""``writes_ended``: the service stop waits for the writes under way, each with its read-back, and
never disturbs one."""

import asyncio

from growbridge.archive.models import ActionState, Channel

LIMIT = 10.0  # real seconds before a test that hangs fails


def held_writes(rig):
    """The device takes no write until the returned event is set; ``held`` is set once one waits."""
    release, held = asyncio.Event(), asyncio.Event()
    original = rig.sim.send

    async def send(command):
        if command["method"] == "setConfigField":
            held.set()
            await release.wait()
        await original(command)

    rig.sim.send = send
    rig.bridge.request_timeout = LIMIT
    return release, held


def submitted(rig, *levels):
    number = rig.stage_right()
    requests = [rig.request(number, Channel.LIGHT, level) for level in levels]
    return [asyncio.create_task(rig.service.submit(request)) for request in requests]


async def test_it_returns_at_once_when_no_write_is_under_way(rig):
    waiting = rig.service.writes_ended()

    try:
        waiting.send(None)
    except StopIteration:
        return
    raise AssertionError("it waited although the gate is free")


async def test_it_waits_for_every_write_and_its_read_back(rig):
    release, held = held_writes(rig)
    writes = submitted(rig, 30, 40, 50)
    async with asyncio.timeout(LIMIT):
        await held.wait()
        waiter = asyncio.create_task(rig.service.writes_ended())
        for _ in range(20):
            await asyncio.sleep(0)
        assert not waiter.done()

        release.set()
        await waiter

    assert not rig.service.gate.locked()
    async with asyncio.timeout(LIMIT):
        records = await asyncio.gather(*writes)
    assert [record.state for record in records] == [ActionState.CONFIRMED] * 3


async def test_a_cancelled_waiter_leaves_the_writes_alone(rig):
    release, held = held_writes(rig)
    writes = submitted(rig, 30, 40)
    async with asyncio.timeout(LIMIT):
        await held.wait()
        waiter = asyncio.create_task(rig.service.writes_ended())
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.wait({waiter})
        assert waiter.cancelled()

        release.set()
        records = await asyncio.gather(*writes)

    assert [record.state for record in records] == [ActionState.CONFIRMED] * 2
    assert not rig.service.gate.locked()
