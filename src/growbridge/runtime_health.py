"""What the run health watches: the limit and the age of each thing (``observer/health.py`` checks
them at every tick). Moved out of ``runtime.py``, which stays within 800 lines."""

from collections.abc import Callable, Collection

from growbridge.archive.clock import Clock
from growbridge.archive.store import Archive
from growbridge.executor.engine import ExecutorEngine
from growbridge.observer.outbox import Outbox
from growbridge.runtime_backup import Backups
from growbridge.runtime_locks import LockedAlerts, LockedLedger
from growbridge.service import Bridge

# Run-health limits: age in seconds of the thing each probe watches.
HEALTH_LIMITS = {
    "growbridge_response": 60.0,
    "executor_evaluation": 30.0,
    "archive_write": 600.0,
    "control_write": 60.0,
    "alert_write": 600.0,
    "oldest_undelivered_alert": 900.0,
}


def _probes(
    clock: Clock,
    bridge: Bridge,
    executor: ExecutorEngine,
    archive: Archive,
    outbox: Outbox,
    backups: Backups,
    channels: Collection[str],
    locked_alerts: LockedAlerts,
    locked_ledger: LockedLedger,
) -> dict[str, Callable[[], float | None]]:
    def response() -> float | None:
        seen = bridge.received_monotonic
        return clock.monotonic() - seen if seen else None

    def evaluation() -> float | None:
        beat = executor.heartbeat()
        return None if beat is None else clock.monotonic() - beat

    def archived() -> float | None:
        written = archive.last_write_at()
        return None if written is None else clock.now() - written

    def undelivered() -> float | None:
        # a notification left on a channel that has no sender cannot be delivered by anything
        oldest = outbox.oldest_undelivered(channels)
        return 0.0 if oldest is None else clock.now() - oldest

    def capture() -> float | None:
        received = bridge.received_at
        return clock.now() - received if received else None

    return {
        "growbridge_response": response,
        "executor_evaluation": evaluation,
        "capture": capture,
        "archive_write": archived,
        "control_write": lambda: locked_ledger.age(clock.monotonic()),
        "alert_write": locked_alerts.age,
        "oldest_undelivered_alert": undelivered,
        "offsite_backup": backups.age,
    }
