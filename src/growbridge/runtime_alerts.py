"""Alerts the runtime raises about stages and research tasks, each with the scope it belongs to.

Moved out of ``runtime.py`` (which stays within 800 lines). A stage that stopped by itself has one
open ``stage_waiting`` alert for as long as it waits for a person (a pause the system may still end
by itself has ``auto_resume_pending`` instead); a research task past its deadline raises
``task_deadline``, open for as long as the task waits for a person. Both carry their owner (the
stage, the task's project) so the workbench shows them only to whoever may see that stage or
project, and a message code with its params so the console can word them.
"""

import logging
from collections.abc import Callable
from typing import Any

from growbridge.agents.dispatch import trigger_claimed
from growbridge.archive.models import ResearchTask
from growbridge.observer.alerts import Alert
from growbridge.runtime_waiting import awaiting_pump_off_report, waiting_message, waiting_params
from growbridge.workflow.auto_resume import OPERATOR_PAUSE
from growbridge.workflow.states import StageState, TaskState

log = logging.getLogger(__name__)

STAGE_ALERT = "stage_waiting"
TASK_DEADLINE = "task_deadline"


def stage_alerts(runtime: Any) -> None:
    """One open alert per stage that stopped by itself, for as long as it waits for a person.

    The key names the history entry, so a new cause is a new alert and a new notification.
    A pause that an operator asked for raises none, nor does one an operator has since asked to
    keep (``held``: until a restart, and only while nothing else blocks its end), and neither
    does a pause the system may still end by itself: ``auto_resume_pending`` says that one
    resumes on its own. Once that pause reached its longest wait it waits for a person, and
    this alert comes back. A pause
    left on the pump-off read-back alone alerts one automatic check after it began, not at
    once: the edge's report taken later in the same tick may still let it resume.
    """
    workflow, now = runtime.workflow, runtime.clock.now()
    waiting = {
        f"{item['stage_id']}:{item['entry']}": item
        for item in workflow.waiting_stages()
        if item["event"] != OPERATOR_PAUSE
        and not item.get("held", False)
        and not _resumes_by_itself(workflow, item)
        and not awaiting_pump_off_report(workflow, item, now)
    }
    known = {alert.key: alert for alert in runtime.book.open() if alert.kind == STAGE_ALERT}
    for key in set(known) - set(waiting):
        runtime.book.resolve(STAGE_ALERT, key, known[key].scope)
    for key, item in waiting.items():
        if key not in known:
            checking = item["state"] == StageState.RECOVERY_CHECK.value
            severity = "critical" if checking else "warning"
            scope = ("stage", item["stage_id"])
            message, params = waiting_message(item), waiting_params(item)
            runtime.alert(
                STAGE_ALERT, key, message, severity, scope, code="stage_waiting", params=params
            )


def _resumes_by_itself(workflow: Any, item: dict[str, Any]) -> bool:
    paused = item["state"] == StageState.PAUSED.value
    return paused and workflow.auto_resume_reason_for(item["stage_id"]) is not None


def expire_tasks(runtime: Any) -> None:
    """Close the deadline alert of each task that no longer waits on a person, then hand each
    task past its deadline to a person (needs attention) with a warning.

    In the tick, not in the model loop: that loop runs only while model roles are on, and a task
    mostly reaches its deadline because no run of it finished (model roles off, the process
    stopped during the run). Every task belongs to a model role, so its claim tells whether the
    dispatcher would still run it."""

    def claimed(task: ResearchTask) -> bool:  # asked only of a task moved back to in progress
        return trigger_claimed(runtime.agents_db, task.trigger_event_id)

    close_answered_task_alerts(runtime, TASK_DEADLINE, claimed)
    for task in runtime.tasks.expire(runtime.clock.now()):
        message = f"Research task {task.id} is past its deadline and needs attention"
        params = {"task_id": task.id, "project_id": task.project_id, "role": task.owner_role}
        scope = ("project", task.project_id)
        runtime.alert(
            TASK_DEADLINE, task.id, message, "warning", scope, code="task_deadline", params=params
        )


def close_answered_task_alerts(
    runtime: Any, kind: str, claimed: Callable[[ResearchTask], bool]
) -> None:
    """Close each open ``kind`` alert, keyed by its task, whose task no longer waits on a person.

    It reads the alerts that are open, so one left open across a restart closes at the first
    check. ``claimed`` tells whether the dispatcher claimed a task's trigger. A task that cannot
    be checked keeps its alert (the error is logged)."""
    try:
        alerts = [alert for alert in runtime.book.open() if alert.kind == kind]
    except Exception:
        log.exception("the open alerts could not be read; no %s alert closes this time", kind)
        return
    for alert in alerts:
        try:
            task = runtime.tasks.get(alert.key)
            since = runtime.tasks.state_since([task.id]).get(task.id)
            if not _waits_on_person(task, alert, since, claimed):
                runtime.resolve_alert(kind, task.id, ("project", task.project_id))
        except Exception:
            log.exception("task %s could not be checked; its %s alert stays open", alert.key, kind)


def _waits_on_person(
    task: ResearchTask,
    alert: Alert,
    since: float | None,
    claimed: Callable[[ResearchTask], bool],
) -> bool:
    """Whether the task still waits on a person for what its alert reported.

    Only a person moves a task out of needs-attention (back to in progress, or ended). In
    progress, it still waits while it has not moved since the alert (``since``: its last change
    of state), as after a run that raised, and while the dispatcher will not run it: a claimed
    trigger is never run again, so a task moved back with it would sit there silently."""
    if task.state is TaskState.NEEDS_ATTENTION:
        return True
    if task.state is not TaskState.IN_PROGRESS:
        return False
    if since is None or since <= alert.last_at:
        return True
    return claimed(task)
