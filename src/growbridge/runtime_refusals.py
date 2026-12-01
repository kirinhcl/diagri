"""A write the executor keeps being refused is one alert, not seven silent hours.

``ExecutorEngine.tick`` reports each refused write in ``TickReport.refusals``. The runtime ticks
every second, so a refusal repeats every second; ``AlertBook`` merges those into one open row per
stage, channel and reason (its count grows). Only a lasting reason raises an alert: a link that is
down or an interlock passes by itself. The alert closes when that channel is written again, or when
the stage is no longer running; one quiet tick does not close it, because during an outage nothing
is attempted at all.
"""

import logging
from typing import Any

from growbridge.executor.engine import TickReport, WriteRefusal
from growbridge.workflow.states import StageState

log = logging.getLogger(__name__)

PERSISTENT_CODES = frozenset(
    {
        "controls_disabled",
        "storage_guard",
        "readback_failing",
        "right_invalid",
        "scope",
        "host_unregistered",
    }
)
ALERT_KIND = "write_refused"


async def execute_step(runtime: Any) -> TickReport:
    """The runtime's executor step: tick, then turn lasting refusals into alerts."""
    report = await runtime.executor.tick()
    refusal_alerts(runtime, report)
    return report


def refusal_alerts(runtime: Any, report: TickReport) -> None:
    raised = set()
    for refusal in report.refusals:
        if refusal.code in PERSISTENT_CODES and refusal.stage_id is not None:
            _raise(runtime, refusal)
            raised.add(_key(refusal))
    _close(runtime, report, raised)


def _key(refusal: WriteRefusal) -> str:
    return f"{refusal.stage_id}:{refusal.channel.value}:{refusal.code}"


def _raise(runtime: Any, refusal: WriteRefusal) -> None:
    key, scope = _key(refusal), ("stage", refusal.stage_id)
    channel = refusal.channel.value
    first = not any(
        alert.kind == ALERT_KIND and alert.key == key and alert.scope == scope
        for alert in runtime.book.open()
    )
    message = (
        f"Stage {refusal.stage_id}: writes to {channel} are refused ({refusal.code}); "
        f"cause {refusal.cause}"
    )
    params = {
        "stage_id": refusal.stage_id,
        "channel": channel,
        "code": refusal.code,
        "cause": refusal.cause,
    }
    if first:
        log.warning("%s", message)
    runtime.alert(ALERT_KIND, key, message, "critical", scope, code="write_refused", params=params)


def _running(runtime: Any, stage_id: str) -> bool:
    try:
        return runtime.workflow.stage(stage_id).state is StageState.RUNNING
    except Exception:  # a stage that cannot be read is not running for this purpose
        return False


def _close(runtime: Any, report: TickReport, raised: set[str]) -> None:
    """Close what was not refused again in this tick and was written to or whose stage stopped."""
    written = {(stage, channel.value) for stage, channel in report.written}
    for alert in runtime.book.open():
        if alert.kind != ALERT_KIND or alert.scope is None or alert.key in raised:
            continue
        stage_id, channel, _code = alert.key.rsplit(":", 2)
        if (stage_id, channel) in written or not _running(runtime, stage_id):
            runtime.resolve_alert(ALERT_KIND, alert.key, alert.scope)
