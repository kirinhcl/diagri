"""The once-a-second tick never waits on a notification channel or the external heartbeat:
those run as background jobs with a time limit, at most one of each at a time."""

import asyncio

import httpx

from growbridge.runtime_background import JOB_LIMITS
from growbridge.runtime_heartbeat import HOST_ENV, RUN_ENV, heartbeats_from_env

TICK_LIMIT = 2.0  # far longer than a tick that waits on nothing


class HangingChannel:
    """A channel whose sends do not answer until ``release`` is called."""

    def __init__(self):
        self.calls = 0
        self.answer = asyncio.Event()

    async def send(self, text: str) -> str:
        self.calls += 1
        await self.answer.wait()
        return "accepted"

    def release(self) -> None:
        self.answer.set()


def count_executor_ticks(runtime) -> list[int]:
    ticks = [0]
    original = runtime.executor.tick

    async def counted() -> None:
        ticks[0] += 1
        await original()

    runtime.executor.tick = counted
    return ticks


def open_tick_alerts(runtime) -> list[str]:
    return [alert.key for alert in runtime.book.open() if alert.kind == "tick_step"]


async def test_a_channel_that_never_answers_does_not_hold_up_the_tick(world):
    channel = HangingChannel()
    runtime = await world.boot(channels={"telegram": channel})
    runtime.outbox.queue_notification("e1", "telegram", "hello")
    ticks = count_executor_ticks(runtime)

    for _ in range(3):
        await asyncio.wait_for(runtime.tick(), TICK_LIMIT)
        await asyncio.sleep(0.01)  # the started job gets its turn on the loop

    assert ticks[0] == 3
    assert channel.calls == 1  # the next tick does not start a second delivery while one runs


async def test_a_heartbeat_that_never_answers_does_not_hold_up_the_tick(world, monkeypatch):
    async def never(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        return httpx.Response(200)

    monkeypatch.setenv(HOST_ENV, "https://hc.example/host")
    monkeypatch.setenv(RUN_ENV, "https://hc.example/run")
    client = httpx.AsyncClient(transport=httpx.MockTransport(never))
    runtime = await world.boot(heartbeats=heartbeats_from_env(client=client), channels={})
    ticks = count_executor_ticks(runtime)

    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)
    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)

    assert ticks[0] == 2


async def test_a_job_past_its_limit_raises_the_tick_step_alert_and_a_later_success_clears_it(
    world, monkeypatch
):
    monkeypatch.setitem(JOB_LIMITS, "outbox", 0.05)
    channel = HangingChannel()
    runtime = await world.boot(channels={"telegram": channel})
    runtime.outbox.queue_notification("e1", "telegram", "hello")

    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)
    await asyncio.wait_for(runtime.settle(), TICK_LIMIT)
    assert "outbox" in open_tick_alerts(runtime)

    channel.release()
    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)
    await asyncio.wait_for(runtime.settle(), TICK_LIMIT)
    assert "outbox" not in open_tick_alerts(runtime)
    assert runtime.outbox.status("e1", "telegram") == "accepted"


async def test_stop_cancels_a_stuck_job_and_the_notification_stays_queued(world):
    runtime = await world.boot(channels={"telegram": HangingChannel()})
    runtime.outbox.queue_notification("e1", "telegram", "hello")
    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)

    await asyncio.wait_for(runtime.stop(), TICK_LIMIT)

    restarted = await world.boot(channels={})
    assert restarted.outbox.status("e1", "telegram") == "pending"


async def test_no_heartbeat_goes_out_while_the_health_check_itself_fails(world, monkeypatch):
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200)

    monkeypatch.setenv(HOST_ENV, "https://hc.example/host")
    monkeypatch.setenv(RUN_ENV, "https://hc.example/run")
    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    runtime = await world.boot(heartbeats=heartbeats_from_env(client=client), channels={})
    await world.beat(runtime, 1)
    assert sent  # the first beat went out

    def broken():
        raise RuntimeError("the health check itself fails")

    monkeypatch.setattr(runtime.health, "check", broken)
    before = len(sent)
    await world.beat(runtime, 61)  # a beat would be due again

    assert len(sent) == before  # silence lets the external monitor notice
