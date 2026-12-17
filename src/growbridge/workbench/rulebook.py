"""The design rulebook, read-only, for the console's rule explanations.

The rulebook is a fixed published text, so every signed-in operator reads the same one; model
role tokens are refused (``model_role``) like on every operator route.
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from growbridge.planning.rule_links import rulebook_json
from growbridge.ports import Actor
from growbridge.workbench.evidence import Dependency
from growbridge.workflow.design_checks import DesignCheckRecorder


def add_rulebook_routes(
    router: APIRouter, operator: Dependency, workflow: DesignCheckRecorder
) -> None:
    """Mount ``GET /rulebook`` on ``router`` for signed-in operators."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/rulebook")
    async def read_rulebook(actor: Operator):
        return rulebook_json(workflow.rulebook)
