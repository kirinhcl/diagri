"""Assembly helper mounting L2 AI setpoint governance and Harness/TeamSpec routes under ``/wb``."""

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass

from fastapi import APIRouter

from growbridge.agents.harness import HarnessRegistry
from growbridge.archive.clock import Clock
from growbridge.config import Settings
from growbridge.control.agent_authority import AgentAuthorityService
from growbridge.control.driver import ChamberDriver
from growbridge.ports import Actor
from growbridge.workbench.events import WorkbenchEventStore
from growbridge.workbench.harness import ProjectHarnessStore, add_harness_routes
from growbridge.workbench.model_actions import (
    ChamberGovernance,
    LazyModelActions,
    add_model_action_routes,
)
from growbridge.workflow.access import Access
from growbridge.workflow.model_actions import ModelActionLedger
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]


@dataclass(frozen=True)
class GovernanceParts:
    model_actions: LazyModelActions
    governance: ChamberGovernance
    harness_store: ProjectHarnessStore


def build_governance_parts(
    workflow: WorkflowService,
    clock: Clock,
    local_devices: Collection[str],
    *,
    access: Access | None = None,
    model_actions: ModelActionLedger | None = None,
    authorities: Mapping[str, AgentAuthorityService] | None = None,
    drivers: Mapping[str, ChamberDriver] | None = None,
    harness_registry: HarnessRegistry | None = None,
) -> GovernanceParts:
    """Create the lazy L2 model-action store, chamber governance resolver, and harness store."""
    lazy_actions = LazyModelActions(
        workflow,
        clock,
        access=access,
        existing=model_actions,
    )
    governance = ChamberGovernance(
        workflow,
        clock,
        access=access,
        authorities=authorities,
        drivers=drivers,
        local_devices=local_devices,
    )
    harness_store = ProjectHarnessStore(workflow.store.db, clock, registry=harness_registry)
    return GovernanceParts(
        model_actions=lazy_actions,
        governance=governance,
        harness_store=harness_store,
    )


def mount_governance_routes(
    router: APIRouter,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    parts: GovernanceParts,
    clock: Clock,
    settings: Settings,
    *,
    access: Access | None = None,
    events: WorkbenchEventStore | None = None,
) -> None:
    """Attach governance services to ``router`` and mount L2 audit and harness endpoints."""
    router.model_actions = parts.model_actions  # type: ignore[attr-defined]
    router.governance = parts.governance  # type: ignore[attr-defined]
    router.harness_store = parts.harness_store  # type: ignore[attr-defined]
    add_model_action_routes(
        router,
        operator,
        fresh,
        workflow,
        parts.model_actions,
        parts.governance,
        clock,
        access=access,
        events=events,
    )
    add_harness_routes(
        router,
        operator,
        workflow,
        parts.harness_store,
        settings=settings,
        governance=parts.governance,
        access=access,
        events=events,
    )
