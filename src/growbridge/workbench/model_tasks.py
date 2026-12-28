"""The workbench routes that settle a model task that needs attention.

``POST /wb/tasks/{task_id}/end`` ends it with a reason. ``POST /wb/tasks/{task_id}/retry`` ends it
and opens a new task with its question (``TaskBoard.retry``): the dispatcher runs each trigger
once, so the old task itself could never run again. Both end a task for good, so both ask for a
recent re-authentication; the event that ends it names the operator. A task the caller may not
see is answered as an unknown task. Operators only: a model role is refused.

Only ``needs_attention`` is settled here. A task in ``needs_review`` waits on a review of its
report's confirmatory claims; one in ``reconcile`` waits on its compute attempt, which
``/wb/compute/attempts/{attempt_id}/settle`` settles.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import StringConstraints

from growbridge.archive.models import ResearchTask
from growbridge.ports import Actor, Denied
from growbridge.workbench.common import Body
from growbridge.workbench.rounds import PathId, ProjectBudget, require_budget_left
from growbridge.workbench.scope import project_write
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.states import TaskState
from growbridge.workflow.tasks import TaskBoard

Dependency = Callable[..., Awaitable[Actor]]
MAX_REASON_CHARS = 500


class EndIn(Body):
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_REASON_CHARS)
    ]


def add_model_task_routes(
    router: APIRouter,
    fresh: Dependency,
    tasks: TaskBoard,
    budget: ProjectBudget,
    access: Access | None = None,
    events: Any = None,
) -> None:
    """Mount the routes on ``router``; ``fresh`` is the workbench's operator dependency that also
    asks for a recent re-authentication."""
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806

    def owned(task_id: str, actor: Actor) -> ResearchTask:
        """The task, refused as an unknown one when it does not exist or is another's."""
        unknown = denials.unknown("task", task_id)
        try:
            task = tasks.get(task_id)
        except Denied:
            raise unknown from None
        project_write(access, actor, task.project_id, lambda: unknown)
        return task

    @router.post("/tasks/{task_id}/end")
    async def end_task(task_id: PathId, body: EndIn, actor: Fresh):
        owned(task_id, actor)
        task = tasks.end(task_id, f"operator:{actor.id}:end:{task_id}", body.reason)
        if events is not None:
            events.publish_best_effort(
                "bot.state",
                {"role": task.owner_role, "task_id": task.id, "state": task.state.value},
                project_id=task.project_id,
            )
        return {"task_id": task.id, "state": task.state.value}

    @router.post("/tasks/{task_id}/retry")
    async def retry_task(task_id: PathId, actor: Fresh):
        task = owned(task_id, actor)
        if task.state is TaskState.NEEDS_ATTENTION:  # a repeat is answered as the retry was
            require_budget_left(budget, task.project_id)
        old, new = tasks.retry(task_id, f"operator:{actor.id}:retry:{task_id}")
        if events is not None:
            events.publish_best_effort(
                "bot.state",
                {"role": new.owner_role, "task_id": new.id, "state": new.state.value},
                project_id=new.project_id,
            )
        return {
            "task_id": old.id,
            "state": old.state.value,
            "retry_task_id": new.id,
            "retry_state": new.state.value,
        }
