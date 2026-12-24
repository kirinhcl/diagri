"""The pump cooldown lasts its real length also when the wall clock is stepped (NTP, by hand)."""

import pytest

from growbridge.archive.models import ActionState, Channel
from growbridge.ports import Denied

PUMP_SECONDS = 0.02
COOLDOWN = 60
STEPS = [
    pytest.param(3 * 3600, id="forward"),
    pytest.param(-3 * 3600, id="back"),
    pytest.param(30, id="a little forward"),
    pytest.param(-30, id="a little back"),
]


@pytest.fixture(autouse=True)
def cooldown(rig, settings):
    rig.bridge.settings = settings.model_copy(update={"pump_cooldown_seconds": COOLDOWN})


def pump_ons(rig) -> int:
    return sum(command["params"]["O4"]["mOnOff"] == 1 for command in rig.writes())


async def water(rig):
    await rig.refresh()
    number = rig.manual_right()
    return await rig.service.irrigate(rig.request(number, Channel.PUMP, 1), PUMP_SECONDS)


async def runs(rig) -> None:
    before = pump_ons(rig)
    assert (await water(rig)).state is ActionState.CONFIRMED
    assert pump_ons(rig) == before + 1


async def refused(rig, wait: float) -> None:
    """Too soon: no write, ``wait`` seconds left, and a ready time that far from the clock now."""
    before = pump_ons(rig)
    with pytest.raises(Denied) as error:
        await water(rig)
    assert (error.value.code, error.value.reason) == ("cooldown", "irrigation_too_soon")
    assert error.value.params["wait_seconds"] == pytest.approx(wait, abs=1e-3)
    assert error.value.params["ready_at"] == pytest.approx(rig.clock.now() + wait, abs=1e-3, rel=0)
    assert pump_ons(rig) == before


async def start_again(rig, restart) -> None:
    rig.service = restart(clean=True)
    await rig.service.startup()


# --- within one process -----------------------------------------------------------------------


@pytest.mark.parametrize("step", STEPS)
async def test_a_clock_step_neither_shortens_nor_lengthens_the_cooldown(rig, step):
    await runs(rig)
    rig.clock.advance(10)
    rig.clock.jump(step)

    await refused(rig, 50)
    rig.clock.advance(49)
    await refused(rig, 1)
    rig.clock.advance(1)
    await runs(rig)


async def test_a_step_back_does_not_bring_back_a_cooldown_that_is_over(rig):
    await runs(rig)
    rig.clock.advance(COOLDOWN)
    rig.clock.jump(-3600)

    await runs(rig)


async def test_the_next_run_after_a_step_starts_its_own_full_cooldown(rig):
    await runs(rig)
    rig.clock.advance(COOLDOWN)
    rig.clock.jump(-3600)
    await runs(rig)
    rig.clock.jump(3600)

    await refused(rig, COOLDOWN)
    rig.clock.advance(COOLDOWN)
    await runs(rig)


# --- after a restart: only the stored wall time is left ---------------------------------------


async def test_after_a_restart_the_time_since_the_stored_start_counts(rig, restart):
    await runs(rig)
    rig.clock.advance(20)
    await start_again(rig, restart)

    await refused(rig, 40)
    rig.clock.advance(40)
    await runs(rig)


async def test_a_stored_start_in_the_future_waits_one_full_cooldown_from_the_restart(rig, restart):
    await runs(rig)
    rig.clock.advance(20)
    rig.clock.jump(-3 * 3600)  # set back while the program was down
    await start_again(rig, restart)

    await refused(rig, COOLDOWN)
    rig.clock.advance(59)
    await refused(rig, 1)
    rig.clock.advance(1)
    await runs(rig)


@pytest.mark.parametrize("step", STEPS)
async def test_a_step_after_the_restart_changes_nothing_either(rig, restart, step):
    await runs(rig)
    rig.clock.advance(20)
    await start_again(rig, restart)
    rig.clock.advance(10)
    rig.clock.jump(step)  # before anyone asked for water

    await refused(rig, 30)
    rig.clock.advance(30)
    await runs(rig)
