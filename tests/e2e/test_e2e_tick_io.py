"""The once-a-second tick never waits on a notification channel or the external heartbeat:
those run as background jobs with a time limit, at most one of each at a time."""

import asyncio

import httpx

from growbridge import runtime_background
from growbridge.runtime_background import JOB_LIMITS, Background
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


class HangingHeartbeat:
    """An httpx transport whose answers wait until ``release``; it counts the requests."""

    def __init__(self):
        self.urls: list[str] = []
        self.answer = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        await self.answer.wait()
        return httpx.Response(200)

    def release(self) -> None:
        self.answer.set()


async def booted_with(world, monkeypatch, transport):
    monkeypatch.setenv(HOST_ENV, "https://hc.example/host")
    monkeypatch.setenv(RUN_ENV, "https://hc.example/run")
    client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    return await world.boot(heartbeats=heartbeats_from_env(client=client), channels={})


async def test_the_heartbeat_job_sends_the_signals_of_the_latest_health_check(world, monkeypatch):
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200)

    runtime = await booted_with(world, monkeypatch, answer)

    await asyncio.wait_for(world.beat(runtime, 1), TICK_LIMIT)

    assert runtime.last_health is not None and runtime.last_health.ok
    assert sent == ["https://hc.example/host", "https://hc.example/run"]
    assert not [a for a in runtime.book.open() if a.kind == "external_monitor"]


async def test_a_heartbeat_still_running_is_not_started_again(world, monkeypatch):
    heartbeat = HangingHeartbeat()
    runtime = await booted_with(world, monkeypatch, heartbeat)

    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)
    await asyncio.sleep(0.01)  # the job sends the host signal and waits for its answer
    world.clock.advance(61.0)  # a beat would be due again
    await asyncio.wait_for(runtime.tick(), TICK_LIMIT)
    await asyncio.sleep(0.01)

    assert heartbeat.urls == ["https://hc.example/host"]  # one job, still waiting
    heartbeat.release()
    await asyncio.wait_for(runtime.settle(), TICK_LIMIT)
    assert heartbeat.urls == ["https://hc.example/host", "https://hc.example/run"]


async def test_no_job_starts_once_the_background_is_closed():
    background = Background()
    started: list[str] = []

    async def job() -> None:
        started.append("job")

    await background.close()

    assert background.start("outbox", job) is False
    await asyncio.sleep(0)
    assert started == [] and not background.running("outbox")


async def test_a_held_job_does_not_start_until_its_wait_is_over(monkeypatch):
    background = Background()
    started: list[str] = []

    def job(name: str):
        async def run() -> None:
            started.append(name)

        return run

    loop = asyncio.get_running_loop()
    began = now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    background.hold("report", 300.0)
    assert background.start("report", job("report")) is False
    assert background.start("outbox", job("outbox")) is True  # the others go on

    now = began + 299.0
    assert background.start("report", job("report")) is False
    now = began + 300.0
    assert background.start("report", job("report")) is True
    monkeypatch.undo()
    await background.settle()
    assert started == ["outbox", "report"]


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


async def test_a_job_that_ignores_cancellation_does_not_hold_up_the_bridge_stop(world, monkeypatch):
    monkeypatch.setattr(runtime_background, "CLOSE_SECONDS", 0.05)
    runtime = await world.boot(channels={})
    released = asyncio.Event()

    async def stuck() -> None:
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                pass  # a job that ignores cancellation

    stops: list[str] = []
    original = runtime.bridge.stop

    async def counted_stop() -> None:
        stops.append("bridge")
        await original()

    runtime.bridge.stop = counted_stop
    runtime.background.start("compute", stuck)
    await asyncio.sleep(0)

    await asyncio.wait_for(runtime.stop(), TICK_LIMIT)

    assert stops == ["bridge"]
    assert runtime.background.running("compute")  # left behind, not waited for
    released.set()
    await asyncio.wait_for(runtime.settle(), TICK_LIMIT)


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
