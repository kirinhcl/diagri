"""The daily report lists each protection write once, and never an unproven one as if it had set
the level. Every write here is a real one: the overheat rule trips on the simulated device."""

import asyncio
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e"))

from e2e_support import OPERATOR, STAGE, World, local

from growbridge import runtime_report
from growbridge.archive.models import ActionState
from growbridge.config import Settings
from growbridge.control.priority_gate import NORMAL
from growbridge.sim.clock import FakeClock
from growbridge.sim.fixtures import make_safety

ZONE = "Etc/GMT+8"  # the report's day begins at 10:00 in the tent, while its light is on
FIRST = date(2027, 1, 14)
SECOND = FIRST + timedelta(days=1)
MIDNIGHT = local("10:00")
LINE = "protect:overheat-light-off: light -> 0"


@pytest_asyncio.fixture
async def world(tmp_path):
    settings = Settings(
        device="SIMULATED",
        token="x" * 32,
        data_dir=tmp_path / "data",
        controls_enabled=True,
        pump_cooldown_seconds=0,
        report_timezone=ZONE,
    )
    instance = World(settings, FakeClock(now=local("09:59")))
    yield instance
    await instance.shutdown()


@pytest_asyncio.fixture
async def running(world):
    world.clock.advance(3600)
    return await start(world)


async def start(world):
    runtime = await world.boot(channels={})
    await world.approved_stage(runtime, duration_seconds=36000)
    await world.beat(runtime)
    assert world.sim.status()["light"]["level"] == 70
    return runtime


async def overheat(world, runtime) -> None:
    """Above 35 C for more than the rule's 30 s: the rule writes the light off."""
    world.sim.set_sensor("temp", 40)
    await world.beat(runtime, 1)
    await world.beat(runtime, 31)


def protection(runtime) -> list:
    """Every archived state of the protection writes, in archive order."""
    return [a for a in runtime.archive.actions() if a.trigger.startswith("protect:")]


async def listed(runtime, day: date = SECOND) -> list[str]:
    """The items of the report's protective actions section."""
    text = await runtime_report.report_text(runtime, runtime.workflow.stage(STAGE), day)
    lines = text.splitlines()
    if "Protective actions: none" in lines:
        return []
    begin = lines.index("Protective actions:") + 1
    return [line.removeprefix("- ") for line in lines[begin : lines.index("", begin)]]


async def test_one_confirmed_write_gives_one_line(world, running):
    await overheat(world, running)

    assert [a.state for a in protection(running)] == [
        ActionState.PENDING,
        ActionState.MAYBE_SENT,
        ActionState.CONFIRMED,
    ]
    assert await listed(running) == [LINE]


async def test_a_confirmed_level_corrected_after_a_change_is_counted_on_one_line(world, running):
    await overheat(world, running)
    world.sim.external_change("device", "light", mOnOff=1, mLevel=60)  # corrected at once
    await world.beat(running, 1)

    assert len({a.request_id for a in protection(running)}) == 2
    assert await listed(running) == [f"{LINE}, 2 writes, first at 00:59, last at 00:59"]


async def test_a_write_repeated_without_success_gives_one_line_with_count_and_times(world, running):
    world.sim.ignore_keys = {"light"}  # answered, but never applied
    await overheat(world, running)
    for _ in range(4):
        await world.beat(running, 31)

    assert len({a.request_id for a in protection(running)}) == 5
    assert await listed(running) == [
        f"{LINE} (not confirmed), 5 writes, first at 00:59, last at 01:01"
    ]


@pytest.mark.parametrize("fault", ["rejected", "not_sent"])
async def test_a_write_that_changed_nothing_is_not_listed_as_set(
    world, running, monkeypatch, fault
):
    if fault == "rejected":
        world.sim.reject_keys = {"light"}
    else:

        async def offline():
            raise ConnectionError("configuration read failed")

        monkeypatch.setattr(running.bridge, "configuration", offline)
    await overheat(world, running)

    assert protection(running)[-1].state is ActionState.FAILED
    assert world.sim.status()["light"]["level"] == 70
    assert await listed(running) == [f"{LINE} (not set)"]


async def test_a_voided_write_is_not_listed_as_set(world, running):
    control = running.control
    async with control.gate.acquire(NORMAL):  # another write is on its way
        waiting = asyncio.create_task(overheat(world, running))
        async with asyncio.timeout(5):
            while not protection(running):
                await asyncio.sleep(0.01)
        control.approve_safety(make_safety(version=2), OPERATOR)  # revokes the right it has
    await waiting

    first = protection(running)[0].request_id
    states = [a.state for a in protection(running) if a.request_id == first]
    assert states == [ActionState.PENDING, ActionState.VOID]
    assert (await listed(running))[0] == f"{LINE} (not set)"


async def test_a_write_the_read_back_does_not_show_is_not_confirmed(world, running):
    world.sim.ignore_keys = {"light"}  # answered, but not applied
    await overheat(world, running)

    assert protection(running)[-1].error_code == "readback_level"
    assert await listed(running) == [f"{LINE} (not confirmed)"]


@pytest.mark.parametrize("last", [ActionState.PENDING, ActionState.MAYBE_SENT])
async def test_a_write_whose_result_was_never_archived_is_not_confirmed(
    world, running, monkeypatch, last
):
    append = running.archive.append_action
    kept = {ActionState.PENDING, last}

    def full(record):
        if record.state not in kept:
            raise OSError("disk full")
        append(record)

    monkeypatch.setattr(running.archive, "append_action", full)
    await overheat(world, running)

    assert world.sim.status()["light"]["level"] == 0  # it was set, but the archive cannot tell
    assert protection(running)[-1].state is last
    assert await listed(running) == [f"{LINE} (not confirmed)"]


@pytest.mark.parametrize(
    ("applied", "code", "ending"),
    [
        (True, "settled_applied", " (confirmed later)"),
        (False, "settled_not_applied", " (not confirmed)"),
    ],
)
async def test_an_unknown_write_is_listed_as_a_later_read_back_settled_it(
    world, running, applied, code, ending
):
    world.sim.lose_replies = True
    world.sim.ignore_keys = set() if applied else {"light"}
    await overheat(world, running)
    first = protection(running)[0].request_id
    assert protection(running)[-1].state is ActionState.UNKNOWN
    assert await listed(running) == [f"{LINE} (not confirmed)"]

    await running.control.reconcile_unsettled()

    last = [a for a in protection(running) if a.request_id == first][-1]
    assert (last.state, last.error_code) == (ActionState.UNKNOWN, code)
    assert (await listed(running))[0] == LINE + ending


async def test_a_write_across_midnight_is_on_the_day_it_was_requested(world, monkeypatch):
    runtime = await start(world)
    send = world.sim.send

    async def slow(command):  # the light's answer comes after midnight
        if command["method"] == "setConfigField" and "light" in command["params"]:
            world.clock.advance(60)
        await send(command)

    monkeypatch.setattr(world.sim, "send", slow)
    await overheat(world, runtime)

    last = protection(runtime)[-1]
    assert last.created_at < MIDNIGHT < last.confirmed_at
    assert await listed(runtime, FIRST) == [LINE]
    assert await listed(runtime, SECOND) == []
