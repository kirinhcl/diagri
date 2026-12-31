"""Stage lifecycle, intervention, and run-sheet draft routes under ``/wb``."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import ConfigDict, Field

from growbridge.archive.models import RunSheet
from growbridge.planning.rule_links import tagged_json
from growbridge.ports import Actor, Denied, StageRuntime
from growbridge.workbench.common import Body
from growbridge.workbench.events import WorkbenchEventStore
from growbridge.workbench.kept import kept
from growbridge.workbench.model_actions import ChamberGovernance
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]


class Approve(Body):
    """The digest of the run sheet that was reviewed. Required, and no other field is accepted: a
    misnamed field must not silently approve whatever sheet is current."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    expected_digest: str = Field(min_length=1, max_length=128)


class Pause(Body):
    reason: str = Field(default="operator request", max_length=200)


class Handback(Body):
    accept_as_intervention: bool = False
    renew_approval: bool = False  # go on with the run sheet after a capability change


class Resume(Body):
    renew_approval: bool = False  # go on with the run sheet after a capability change


class Note(Body):
    note: str = Field(min_length=1, max_length=500)


class Draft(Body):
    round_id: str = Field(min_length=1, max_length=100)
    run_sheet: RunSheet


def runtime_json(runtime: StageRuntime) -> dict:
    return runtime.model_dump(mode="json", exclude={"run_sheet"})


def add_stage_routes(
    router: APIRouter,
    anyone: Dependency,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    events: WorkbenchEventStore,
    governance: ChamberGovernance,
    *,
    access: Access | None = None,
) -> None:
    """Mount stage lifecycle, takeover/handback, on-site check, and run-sheet draft routes."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806

    def _emit_stage_event(
        event_type: str,
        stage_id: str,
        payload: dict[str, Any],
        *,
        needs_you: bool = False,
    ) -> None:
        row = workflow.store.find_stage(stage_id)
        project_id = None if row is None else row.project_id
        device_id = None if row is None else row.device_id
        events.publish_best_effort(
            event_type,
            {"stage_id": stage_id, **payload},
            project_id=project_id,
            device_id=device_id,
            needs_you=needs_you,
        )

    @router.post("/stages/{stage_id}/approve")
    async def approve(stage_id: str, actor: Fresh, body: Approve):
        approval = workflow.approve(stage_id, actor, body.expected_digest)
        _emit_stage_event("chamber.state", stage_id, {"action": "approved", "operator": actor.id})
        return approval.model_dump(mode="json")

    @router.post("/stages/{stage_id}/start")
    async def start(stage_id: str, actor: Operator):
        runtime = await workflow.start_stage(stage_id, actor)
        _emit_stage_event(
            "chamber.state",
            stage_id,
            {"action": "started", "state": runtime.state.value, "operator": actor.id},
        )
        return runtime_json(runtime)

    @router.post("/stages/{stage_id}/pause")
    async def pause(stage_id: str, actor: Operator, body: Pause | None = None):
        reason = body.reason if body else Pause().reason
        order = kept(lambda _: workflow.pause_stage(stage_id, actor, reason), "pause")
        runtime = await order
        _emit_stage_event(
            "chamber.state",
            stage_id,
            {"action": "paused", "state": runtime.state.value, "operator": actor.id},
            needs_you=True,
        )
        return runtime_json(runtime)

    @router.post("/stages/{stage_id}/resume")
    async def resume(stage_id: str, actor: Fresh, body: Resume | None = None):
        renew = body.renew_approval if body else False
        runtime = await workflow.resume_stage(stage_id, actor, renew)
        _emit_stage_event(
            "chamber.state",
            stage_id,
            {"action": "resumed", "state": runtime.state.value, "operator": actor.id},
        )
        return runtime_json(runtime)

    @router.post("/stages/{stage_id}/stop")
    async def stop(stage_id: str, actor: Operator):
        order = kept(lambda _: workflow.stop_stage(stage_id, actor), "stop")
        runtime = await order
        _emit_stage_event(
            "chamber.state",
            stage_id,
            {"action": "stopped", "state": runtime.state.value, "operator": actor.id},
            needs_you=True,
        )
        return runtime_json(runtime)

    @router.post("/stages/{stage_id}/takeover")
    async def takeover(stage_id: str, actor: Fresh):
        order = kept(lambda edge: workflow.takeover(stage_id, actor, edge), "takeover")
        runtime = await order
        row = workflow.store.find_stage(stage_id)
        if row is not None and row.device_id and governance.is_local(row.device_id):
            await governance.authority_for(row.device_id).human_takeover(
                row.device_id, actor, reason="stage_takeover"
            )
        _emit_stage_event(
            "chamber.takeover",
            stage_id,
            {"action": "takeover", "state": runtime.state.value, "operator": actor.id},
            needs_you=True,
        )
        return runtime_json(runtime)

    @router.post("/stages/{stage_id}/handback")
    async def handback(stage_id: str, actor: Operator, body: Handback | None = None):
        accept = body.accept_as_intervention if body else False
        renew = body.renew_approval if body else False
        runtime, differences = await workflow.handback(stage_id, actor, accept, renew)
        _emit_stage_event(
            "chamber.takeover",
            stage_id,
            {"action": "handback", "state": runtime.state.value, "operator": actor.id},
        )
        return {
            "stage": runtime_json(runtime),
            "differences": [item.model_dump(mode="json") for item in differences],
        }

    @router.post("/stages/{stage_id}/onsite-check")
    async def onsite_check(stage_id: str, body: Note, actor: Operator):
        args = (stage_id, actor, body.note)
        check = kept(lambda edge: workflow.record_onsite_check(*args, edge), "on-site check")
        return runtime_json(await check)

    @router.post("/drafts/run-sheet")
    async def draft(body: Draft, actor: Annotated[Actor, Depends(anyone)]):
        if access is not None and actor.kind == "model":
            # a role token is bound to no task: models draft only through their tools
            raise Denied(
                "model_role",
                "model roles file run sheets through their tools",
                reason="model_drafts_through_tools",
            )
        findings = workflow.submit_run_sheet(body.round_id, body.run_sheet, actor)
        return {
            "stage_id": body.run_sheet.stage_id,
            "findings": tagged_json(findings, workflow.rulebook),
        }
