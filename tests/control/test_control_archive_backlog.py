"""A freeze catches up a big backlog of action records while the device is being written to: every
turn of the event loop that a command needs may have to wait for a step of the catch-up, so all
the steps it meets together must stay short."""

import asyncio
import time

import pytest

from growbridge.archive.db import Database
from growbridge.archive.models import ActionRecord, ActionState, Channel, RightKind
from growbridge.archive.store import Archive
from growbridge.control.action_archive import ActionArchive
from growbridge.control.service import ControlService
from growbridge.ports import PumpOffRequest
from growbridge.protocol import encode
from growbridge.sim.fixtures import make_safety

MOST_DELAY = 0.5  # seconds a command may lose to the catch-up in all
BACKLOG = 1500  # with SLOW_WRITE more than any command here can sit out
SLOW_WRITE = 0.005  # what storing one record takes on a slow disk
SHORT_STEP = 0.05  # one step of a catch-up, with room for a slow machine
SEVERAL = 8  # steps to judge that by
FEW = 60
WATERING_SECONDS = 4.0  # ended early, long before that


@pytest.fixture
def archive(rig, tmp_path):
    """The rig's service with a real archive."""
    db = Database(tmp_path / "archive.sqlite3")
    made = Archive(db, tmp_path / "archive", rig.clock)
    rig.service = ControlService(rig.bridge, rig.db, rig.clock, "host-a", made)
    rig.service.ready = True
    yield made
    db.close()


@pytest.fixture
def radio(rig, monkeypatch):
    """Each packet of a command takes turns of the event loop, as over Bluetooth."""
    send = rig.sim.send

    async def in_packets(command):
        for _ in encode(command, chunk_size=80):
            await asyncio.sleep(0)  # its acknowledgement
            await asyncio.sleep(0)  # the pause before the next one
        await send(command)

    monkeypatch.setattr(rig.sim, "send", in_packets)


def _fill(rig, count) -> list[str]:
    """Actions that the ledger has and the archive lacks."""
    names = [f"old-{index:05}" for index in range(count)]
    with rig.db.transaction():
        for name in names:
            old = ActionRecord(
                request_id=name,
                state=ActionState.CONFIRMED,
                channel=Channel.LIGHT,
                planned_level=40,
                right_number=1,
                right_kind=RightKind.STAGE,
                trigger="test",
                created_at=1000.0,
                experiment_id="experiment-1",
            )
            rig.service.ledger.insert_action(old, "print")
    return names


def _note_steps(monkeypatch) -> list[float]:
    """How long each step of a catch-up kept the event loop."""
    took, real = [], ActionArchive.step

    def step(self, *args):
        began = time.monotonic()
        try:
            return real(self, *args)
        finally:
            took.append(time.monotonic() - began)

    monkeypatch.setattr(ActionArchive, "step", step)
    return took


async def _interlock_off(rig) -> None:
    assert await rig.service.pump_off()


async def _operators_off(rig) -> None:
    request = PumpOffRequest(request_id="off", operator="alice", trigger="operator")
    assert (await rig.service.operator_pump_off(request)).state is ActionState.CONFIRMED


async def _protect(rig) -> None:
    request = rig.request(rig.service.protection_right(), Channel.LIGHT, 0, "protect")
    assert (await rig.service.submit(request)).state is ActionState.CONFIRMED


async def _watering_off(rig) -> None:
    """From the end of a running watering until its pump is confirmed off."""
    rig.service.close_for_stop()
    await rig.service.irrigation_ended()


@pytest.mark.parametrize("command", [_interlock_off, _operators_off, _protect, _watering_off])
async def test_a_command_loses_little_to_a_catch_up(rig, archive, radio, monkeypatch, command):
    rig.service.approve_safety(make_safety(), "alice")
    _fill(rig, BACKLOG)
    watering = None
    if command is _watering_off:
        pump = rig.request(rig.manual_right(), Channel.PUMP, 1, "water")
        watering = asyncio.create_task(rig.service.irrigate(pump, WATERING_SECONDS))
        while not rig.sim.status()["outlet"]["O4"]["on"]:
            assert not watering.done()
            await asyncio.sleep(0)
    else:
        rig.sim.external_change("outlet", "O4", mOnOff=1)
    append = archive.append_action

    def slowly(record):
        if record.request_id.startswith("old-"):  # only the catch-up is slow
            time.sleep(SLOW_WRITE)
        append(record)

    monkeypatch.setattr(archive, "append_action", slowly)
    steps = _note_steps(monkeypatch)
    freeze = asyncio.create_task(rig.service.catch_up_archive())
    while not steps:
        await asyncio.sleep(0)
    before = len(steps)

    await command(rig)

    lost, still_running = steps[before:], not freeze.done()
    async with asyncio.timeout(10):
        while len(steps) < SEVERAL and not freeze.done():
            await asyncio.sleep(0.001)
    freeze.cancel()
    await asyncio.gather(freeze, return_exceptions=True)
    assert still_running, "the backlog was too small to show anything"
    assert sum(lost) <= MOST_DELAY, f"{len(lost)} steps"
    # The command often ends within the first rest, but one that waits for the device meets more
    # steps, so each must be short. The least of several: a stall of the machine in one is no fault.
    assert len(steps) >= SEVERAL and min(steps) < SHORT_STEP
    if command is not _protect:
        assert rig.sim.config["outlet"]["O4"]["mOnOff"] == 0
    if watering is not None:
        assert (await watering).state is ActionState.CONFIRMED


async def test_after_each_step_the_loop_is_free_as_long_as_the_step_took(rig, archive, monkeypatch):
    _fill(rig, 5)
    now, began, rests = [0.0], [], []

    def timer():
        now[0] += 1.0  # every look at the clock uses a step's time up
        return now[0]

    copy = ActionArchive(rig.service.ledger, archive, rig.clock, timer=timer)
    step = copy.step

    def noted(*args):
        began.append(now[0])
        return step(*args)

    async def sleep(seconds):
        rests.append((now[0] - began[-1], seconds))

    with monkeypatch.context() as patch:
        patch.setattr(copy, "step", noted)
        patch.setattr(asyncio, "sleep", sleep)
        await copy.catch_up()

    assert copy.checked and not copy.waiting and len(rests) >= 5
    assert all(seconds >= took > 0 for took, seconds in rests)


async def test_a_catch_up_ends_under_steady_load_and_misses_no_action(rig, archive, radio):
    names = _fill(rig, FEW)
    stage = rig.stage_right()
    sent, done = [], asyncio.Event()

    async def load():
        while not done.is_set():
            request = rig.request(stage, Channel.LIGHT, 40 + len(sent) % 2)
            sent.append((await rig.service.submit(request)).request_id)

    writing = asyncio.create_task(load())
    while not sent:
        await asyncio.sleep(0)
    async with asyncio.timeout(60):
        await rig.service.catch_up_archive()
    lacking = rig.service.unarchived_actions("experiment-1")
    done.set()
    await writing

    assert lacking == () and rig.service.actions_compared()
    for name in (*names, *sent):
        record = rig.service.receipt(name)
        assert archive.last_action(name, record.created_at) == record
