"""The workbench side of a project's autonomy switch (``workflow/autonomy.py``), under ``/wb``.

The route exists only where the deployment has ``autonomy_enabled`` (and so ``multi_user``). It
needs a recent re-authentication, and only the project's owner may use it. The project read
carries the same view, so the console shows the switch only where the route exists.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import StrictBool, StrictInt

from growbridge.ports import Actor
from growbridge.workbench.common import Body, rejected
from growbridge.workbench.rounds import PathId
from growbridge.workflow.autonomy import DEFAULT_DAYS, MAX_DAYS, ProjectAutonomy

Dependency = Callable[..., Awaitable[Actor]]


class AutonomyIn(Body):
    on: StrictBool
    days: StrictInt | None = None  # how long, from the server's now; needed to switch on


def autonomy_view(autonomy: ProjectAutonomy, project_id: str, actor: Actor) -> dict[str, Any]:
    """What the project page shows. ``now`` is the server's clock, which the end is counted on."""
    return {
        **autonomy.status(project_id).model_dump(mode="json"),
        "can_switch": autonomy.access.store.project_owner(project_id) == actor.id,
        "notifies": autonomy.notifies,
        "now": autonomy.clock.now(),
        "default_days": DEFAULT_DAYS,
        "max_days": MAX_DAYS,
    }


def add_autonomy_routes(router: APIRouter, fresh: Dependency, autonomy: ProjectAutonomy) -> None:
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806

    @router.post("/projects/{project_id}/autonomy")
    async def switch_autonomy(project_id: PathId, body: AutonomyIn, actor: Fresh):
        if body.on and (body.days is None or not 1 <= body.days <= MAX_DAYS):
            raise rejected(
                f"say for how many days, 1 to {MAX_DAYS}",
                reason="autonomy_days",
                params={"min_days": 1, "max_days": MAX_DAYS},
            )
        autonomy.switch(project_id, actor, body.days if body.on else None)
        return autonomy_view(autonomy, project_id, actor)
