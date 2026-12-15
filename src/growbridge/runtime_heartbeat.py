"""External heartbeat wiring for ``growbridge serve`` (architecture doc section 8.2).

Both endpoints or none. Watching only the host, or only the run, would look like monitoring while
half of the failures go unseen, so a single URL refuses to start. The URLs are secrets: they are
read from the environment when a signal is sent and appear in no log, alert, error or ``repr``.
"""

import os
from typing import Any

import httpx

from growbridge.observer.channels import HeartbeatChannel
from growbridge.observer.health import BeatStatus

HEARTBEAT_SECONDS = 60.0  # external heartbeats go out this often, not on every 1 Hz tick
HOST_ENV = "GROWBRIDGE_HEARTBEAT_HOST_URL"
RUN_ENV = "GROWBRIDGE_HEARTBEAT_RUN_URL"
UNCONFIGURED_MESSAGE = (
    f"No external heartbeat is configured ({HOST_ENV} and {RUN_ENV}): "
    "nobody is told if this host or the run stops"
)


def _configured(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def heartbeats_from_env(
    client: httpx.AsyncClient | None = None,
) -> tuple[HeartbeatChannel, HeartbeatChannel] | None:
    """The (host, run) heartbeat pair, or ``None`` when neither URL is set.

    Raises ``ValueError`` when only one of them is set; the message names variables, not values.
    """
    host, run = _configured(HOST_ENV), _configured(RUN_ENV)
    if host != run:
        missing = RUN_ENV if host else HOST_ENV
        present = HOST_ENV if host else RUN_ENV
        raise ValueError(
            f"{present} is set but {missing} is not: configure both external heartbeats or neither"
        )
    if not host:
        return None
    return HeartbeatChannel(HOST_ENV, client), HeartbeatChannel(RUN_ENV, client)


def beat_due(runtime: Any, ok: bool) -> bool:
    """External signals go out once per interval, and at once when the run health turns."""
    mono = runtime.clock.monotonic()
    last = runtime.last_beat
    if last is not None and last[1] == ok and mono - last[0] < HEARTBEAT_SECONDS:
        return False
    runtime.last_beat = (mono, ok)
    return True


async def send_beat(runtime: Any) -> None:
    """The heartbeat job of the tick: the signals for the latest run health, when they are due.

    It runs in the background (``runtime_background``), so a heartbeat endpoint that is slow or
    unreachable never holds up the executor. While one is still running no other starts, and a
    change of run health goes out as soon as it has ended.
    """
    health = runtime.last_health
    if runtime.monitor is None or health is None or not beat_due(runtime, health.ok):
        return
    monitor_alerts(runtime, await runtime.monitor.beat(health))


def monitor_alerts(runtime: Any, status: BeatStatus) -> None:
    signals = {"host": status.host_ok, "run": status.run_ok}
    for name, delivered in signals.items():
        if delivered is False:
            message = f"The external {name} heartbeat could not be delivered"
            runtime.alert(
                "external_monitor",
                name,
                message,
                "warning",
                code="external_monitor",
                params={"signal": name},
            )
        elif delivered:
            runtime.resolve_alert("external_monitor", name)
