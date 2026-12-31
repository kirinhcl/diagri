"""Measurement, safety-approval, and alert routes under ``/wb``."""

from collections.abc import Awaitable, Callable, Collection
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from growbridge.archive.clock import Clock
from growbridge.archive.ids import new_id
from growbridge.archive.models import ManualMeasurement, SafetyConfig
from growbridge.archive.store import Archive
from growbridge.config import Settings
from growbridge.observer.alerts import AlertBook
from growbridge.observer.device_notes import NOTE_MAX
from growbridge.ports import Actor, Denied
from growbridge.vocab.checks import check_measurement
from growbridge.workbench.common import Body, rejected
from growbridge.workbench.environment import resolve_device_target
from growbridge.workbench.scope import project_write
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]


class MeasurementIn(Body):
    id: str | None = Field(default=None, min_length=1, max_length=100)
    experiment_id: str = Field(min_length=1, max_length=100)
    batch: str = Field(min_length=1, max_length=100)
    plant_id: str = Field(min_length=1, max_length=100)
    layout_version: str = Field(min_length=1, max_length=100)
    measured_at: float
    position: str = Field(max_length=100)
    method: str = Field(min_length=1, max_length=100)
    metric: str = Field(min_length=1, max_length=100)
    value: float
    unit: str = Field(min_length=1, max_length=40)
    corrects: str | None = Field(default=None, max_length=100)


class SafetyApproval(Body):
    config: SafetyConfig
    greenhouse_id: str | None = Field(default=None, min_length=1, max_length=64)
    device_id: str | None = Field(default=None, min_length=1, max_length=100)


class ReadInput(BaseModel):
    """Marking an alert read; the optional note says why it happened or what was done."""

    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=NOTE_MAX)


def measurement_not_accepted(error: ValueError) -> HTTPException:
    """A measurement the record model or the archive refuses; the reason is in ``detail``."""
    return rejected(
        "the measurement was not accepted",
        reason="measurement_rejected",
        params={"detail": str(error)},
    )


def experiment_scope(
    workflow: WorkflowService,
    access: Access | None,
    actor: Actor,
    experiment_id: str,
    check,
) -> None:
    """Refuses an experiment no stage runs (every measurement must trace to a project), and
    one of a project ``check`` (``project_read`` or ``project_write``) keeps from the caller:
    another's experiment answers exactly as one that does not exist."""
    projects = workflow.store.projects_of_experiment(experiment_id)
    unknown = Denied(
        "scope",
        "a measurement belongs to an experiment of an existing stage",
        reason="not_this_stage",
        params={"experiment_id": experiment_id},
    )
    if not projects:
        raise unknown
    for project_id in projects:
        check(access, actor, project_id, lambda: unknown)


def add_record_routes(
    router: APIRouter,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    archive: Archive,
    clock: Clock,
    settings: Settings,
    local_devices: Collection[str],
    *,
    access: Access | None = None,
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806

    @router.post("/measurements")
    async def measurement(body: MeasurementIn, actor: Operator):
        experiment_scope(workflow, access, actor, body.experiment_id, project_write)
        fields = body.model_dump(exclude={"id"})
        try:
            record = ManualMeasurement(
                id=body.id or new_id("measurement"), operator=actor.id, **fields
            )
        except ValueError as error:
            raise measurement_not_accepted(error) from error
        declared = workflow.store.declared_variables(body.experiment_id)
        problems = check_measurement(record, workflow.catalog, declared)
        if problems:
            raise rejected(
                "; ".join(problems),
                reason="measurement_variable_refused",
                params={"experiment_id": body.experiment_id},
            )
        try:
            archive.add_measurement(record)
        except ValueError as error:
            raise measurement_not_accepted(error) from error
        return {"id": record.id}

    @router.post("/safety/approve")
    async def approve_safety(body: SafetyApproval, actor: Fresh):
        target, _ = resolve_device_target(
            actor,
            access,
            str(settings.device),
            local_devices,
            greenhouse_id=body.greenhouse_id,
            device_id=body.device_id,
            settings=settings,
            require_lock=True,
        )
        stamp = {"approved_by": actor.id, "approved_at": clock.now()}
        dev_control = workflow.control_for(target)
        number = dev_control.approve_safety(body.config.model_copy(update=stamp), actor.id)
        return {"protection_right": number}


def add_alert_routes(
    router: APIRouter,
    reader: Dependency,
    operator: Dependency,
    book: AlertBook,
    *,
    access: Access | None = None,
) -> None:
    @router.get("/alerts")
    async def alerts(actor: Annotated[Actor, Depends(reader)]):
        shown = [a for a in book.open() if access is None or access.sees_alert(actor, a)]
        return {"alerts": [item.model_dump(mode="json") for item in shown]}

    @router.post("/alerts/{event_id}/read")
    async def mark_read(
        event_id: str,
        actor: Annotated[Actor, Depends(operator)],
        body: ReadInput | None = None,
    ):
        if access is not None and not access.sees_alert(actor, book.get(event_id)):
            raise denials.unknown("alert", event_id)  # as AlertBook.get answers a missing one
        book.mark_read(event_id, actor, note=None if body is None else body.note)
        return {"event_id": event_id}
