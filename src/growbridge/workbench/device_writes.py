"""Device writes by an operator from the stage page, under ``/wb``: a level set by hand and a pump
run on a stage the operator took over, and the pump-off, which needs no takeover and no stage.

``operator`` refuses model tokens, so a model never reaches these routes.
"""

from collections.abc import Collection
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import Field, StrictInt

from growbridge.archive.models import Channel
from growbridge.config import Settings
from growbridge.ports import ActionRequest, Actor, ControlPort, Denied, StageRuntime
from growbridge.workbench.common import REQUEST_ID, Body
from growbridge.workbench.devices import PumpOffIn, checked_level, written
from growbridge.workbench.environment import resolve_device_target
from growbridge.workbench.scope import stage_write
from growbridge.workflow.access import Access
from growbridge.workflow.operator_pump_off import OperatorPumpOff
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

MAX_IRRIGATION_SECONDS = 60


class ManualWrite(Body):
    stage_id: str = Field(min_length=1, max_length=100)
    request_id: str = Field(pattern=REQUEST_ID)
    level: StrictInt
    note: str = Field(default="", max_length=200)


class Irrigation(Body):
    stage_id: str = Field(min_length=1, max_length=100)
    request_id: str = Field(pattern=REQUEST_ID)
    seconds: float = Field(gt=0, le=MAX_IRRIGATION_SECONDS)
    note: str = Field(default="", max_length=200)


def manual_stage(
    workflow: WorkflowService, access: Access | None, stage_id: str, actor: Actor
) -> StageRuntime:
    stage_write(access, actor, stage_id)
    stage = workflow.stage(stage_id)
    if stage.state is not StageState.MANUAL or stage.manual_right is None:
        raise Denied(
            "state",
            "the stage is not under manual control",
            reason="stage_not_in_manual",
            params={"stage_id": stage_id, "state": stage.state.value},
        )
    return stage


def action_request(
    body: ManualWrite | Irrigation, stage: StageRuntime, actor: Actor, channel: Channel, level: int
) -> ActionRequest:
    note = body.note.strip()
    return ActionRequest(
        request_id=body.request_id,
        right_number=stage.manual_right or 0,
        channel=channel,
        level=level,
        trigger=f"manual: {note}" if note else "manual",
        experiment_id=stage.experiment_id,
        stage_id=stage.stage_id,
        operator=actor.id,
    )


def add_device_write_routes(
    router: APIRouter,
    operator: Any,
    on_site: Any,
    workflow: WorkflowService,
    control: ControlPort,
    access: Access | None,
    pump_off: OperatorPumpOff,
    *,
    settings: Settings | None = None,
    local_devices: Collection[str] = (),
) -> None:
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    OnSite = Annotated[Actor, Depends(on_site)]  # noqa: N806

    @router.post("/manual/{channel}")
    async def manual(channel: Channel, body: ManualWrite, actor: Operator):
        checked_level(channel, body.level)
        if channel is Channel.PUMP and body.level != 0:
            raise Denied(
                "pump_on_forbidden",
                "the pump is only started by an irrigation run",
                reason="pump_on_forbidden",
            )
        stage = manual_stage(workflow, access, body.stage_id, actor)
        request = action_request(body, stage, actor, channel, body.level)
        target_control = workflow.control_for(stage.run_sheet.device_id)
        return (await target_control.submit(request)).model_dump(mode="json")

    @router.post("/irrigation")
    async def irrigation(body: Irrigation, actor: OnSite):
        stage = manual_stage(workflow, access, body.stage_id, actor)
        request = action_request(body, stage, actor, Channel.PUMP, 1)
        target_control = workflow.control_for(stage.run_sheet.device_id)
        record = await target_control.irrigate(request, body.seconds)
        return record.model_dump(mode="json")

    @router.post("/pump/off")  # any entry, never a re-authentication: it only stops water
    async def switch_pump_off(body: PumpOffIn, actor: Operator):
        if body.greenhouse_id is not None or body.device_id is not None:
            target, _ = resolve_device_target(
                actor,
                access,
                pump_off.device_id,
                local_devices,
                greenhouse_id=body.greenhouse_id,
                device_id=body.device_id,
                settings=settings,
                require_lock=True,
            )
            return await written(pump_off.press(body.request_id, actor, device_id=target))
        return await written(pump_off.press(body.request_id, actor))
