"""L2 AI setpoint audit, post-hoc review, operator-signed undo, protocol deviation approval,
and atomic chamber human takeover/handback routes under ``/wb``.

Every write route verifies operator identity, project ownership, and chamber lock/ownership
before touching ``ModelActionLedger`` or ``AgentAuthorityService``, and publishes live SSE
updates via ``WorkbenchEventStore``.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field

from growbridge.archive.clock import Clock
from growbridge.control.agent_authority import AgentAuthorityService, ChamberAssignment
from growbridge.control.driver import ChamberDriver, DriverValidationError, is_driver_simulated
from growbridge.control.ledger import Ledger
from growbridge.ports import Actor, Denied
from growbridge.workbench.common import Body
from growbridge.workbench.events import WorkbenchEventStore
from growbridge.workbench.kept import kept
from growbridge.workbench.rounds import PathId
from growbridge.workbench.scope import project_read, project_write
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.model_actions import (
    MAX_UNREVIEWED_OUT_OF_SCOPE,
    UNDO_WINDOW_SECONDS,
    ModelActionLedger,
    ModelActionRecord,
    ModelActionState,
    ProtocolDeviation,
    UndoConflictError,
)
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.states import StageState

Dependency = Callable[..., Awaitable[Actor]]


class ReviewActionIn(Body):
    decision: Literal["approve", "veto"]
    note: str = Field(default="", max_length=500)


class UndoActionIn(Body):
    reason: str = Field(default="", max_length=500)
    force: bool = False


class ApproveDeviationIn(Body):
    note: str = Field(default="", max_length=500)


class ChamberTakeoverIn(Body):
    reason: str = Field(default="operator takeover", max_length=200)


class ChamberGovernance:
    """Resolves per-device ``AgentAuthorityService`` and ``ChamberDriver`` instances for the
    workbench without modifying ``runtime.py``."""

    def __init__(
        self,
        workflow: WorkflowService,
        clock: Clock,
        *,
        access: Access | None = None,
        authorities: Mapping[str, AgentAuthorityService] | None = None,
        drivers: Mapping[str, ChamberDriver] | None = None,
        local_devices: Collection[str] = (),
    ) -> None:
        self.workflow = workflow
        self.clock = clock
        self.access = access
        self._explicit_authorities: dict[str, AgentAuthorityService] = dict(authorities or {})
        self._cached_authorities: dict[str, AgentAuthorityService] = {}
        self._explicit_drivers: dict[str, ChamberDriver] = dict(drivers or {})
        self._fallback_ledger: Ledger | None = None
        self.local_devices: frozenset[str] = frozenset(local_devices)

    def is_local(self, device_id: str) -> bool:
        if self.access is not None:
            return self.access.is_local(device_id)
        return not self.local_devices or device_id in self.local_devices

    def driver_for(self, device_id: str) -> ChamberDriver | None:
        if device_id in self._explicit_drivers:
            return self._explicit_drivers[device_id]
        ctrl = self.workflow.control_for(device_id)
        driver = getattr(ctrl, "driver", None)
        return driver if driver is not None else None

    def _active_assignment(self, device_id: str) -> ChamberAssignment | None:
        active = self.workflow.active_stage(device_id)
        if active is None:
            return None
        return ChamberAssignment(
            device_id=device_id,
            project_id=active.project_id,
            assigned_at=active.started_at or 0.0,
        )

    def authority_for(self, device_id: str) -> AgentAuthorityService:
        if device_id in self._explicit_authorities:
            return self._explicit_authorities[device_id]
        cached = self._cached_authorities.get(device_id)
        if cached is not None:
            return cached
        ctrl = self.workflow.control_for(device_id)
        ledger = getattr(ctrl, "ledger", None)
        gate = getattr(ctrl, "gate", None)
        if not isinstance(ledger, Ledger):
            if self._fallback_ledger is None:
                self._fallback_ledger = Ledger(self.workflow.db)
            ledger = self._fallback_ledger

        service = AgentAuthorityService(
            ledger,
            self.clock,
            autonomy_check=self.workflow.autonomy_on,
            chamber_assignment=self._active_assignment,
            gate_provider=(lambda _dev, g=gate: g) if gate is not None else None,
            project_owner_check=None,
        )
        self._cached_authorities[device_id] = service
        return service

    def active_agent_right(self, device_id: str) -> Any | None:
        if not self.is_local(device_id):
            return None
        try:
            return self.authority_for(device_id).active_agent_right(device_id)
        except Exception:
            return None

    def active_agent_rights(self, device_id: str) -> list[int]:
        right = self.active_agent_right(device_id)
        return [] if right is None else [right.number]

    def is_taken_over(self, device_id: str) -> bool:
        if not self.is_local(device_id):
            return False
        try:
            return self.authority_for(device_id).is_taken_over(device_id)
        except Exception:
            return False


def _can_write_project(
    workflow: WorkflowService, access: Access | None, actor: Actor, project_id: str
) -> bool:
    return access is None or workflow.store.project_owner(project_id) == actor.id


def _holds_chamber(access: Access | None, actor: Actor, device_id: str | None) -> bool:
    if access is None or not device_id:
        return True
    return access.locks.holder_of_device(device_id) == actor.id


def _action_view(
    record: ModelActionRecord,
    *,
    now: float,
    can_write: bool,
    access: Access | None,
    actor: Actor,
    governance: ChamberGovernance,
) -> dict[str, Any]:
    remaining = (
        max(0.0, record.undo_window_until - now) if record.undo_window_until is not None else None
    )
    within = record.within_undo_window(now)
    driver = governance.driver_for(record.device_id) if record.device_id else None
    has_sim_driver = driver is not None and is_driver_simulated(driver)
    can_undo = (
        can_write
        and _holds_chamber(access, actor, record.device_id)
        and has_sim_driver
        and record.kind == "setpoint"
        and record.state is ModelActionState.APPLIED
        and record.previous_value is not None
        and record.reverted_by_action_id is None
        and record.review_state != "reverted"
    )
    can_review = (
        can_write
        and record.state in (ModelActionState.APPLIED, ModelActionState.UNKNOWN)
        and record.review_state == "pending_review"
    )
    return {
        **record.model_dump(mode="json"),
        "undo_remaining_seconds": remaining,
        "within_undo_window": within,
        "can_undo": can_undo,
        "can_review": can_review,
    }


def _deviation_view(deviation: ProtocolDeviation) -> dict[str, Any]:
    return deviation.model_dump(mode="json")


def _chamber_governance_rows(
    workflow: WorkflowService,
    project_id: str,
    actor: Actor,
    access: Access | None,
    governance: ChamberGovernance,
    action_devices: Collection[str],
) -> list[dict[str, Any]]:
    devices: list[str] = []
    for dev in action_devices:
        if dev and dev not in devices:
            devices.append(dev)
    id_rows = workflow.store.db.query(
        "SELECT DISTINCT device_id FROM wf_stages WHERE project_id = ?",
        (project_id,),
    )
    for row in id_rows:
        dev = str(row["device_id"] or "")
        if dev and dev not in devices:
            devices.append(dev)
    if access is not None:
        for row in access.locks.overview():
            dev = row["device_id"]
            if row["holder"] == actor.id and access.is_local(dev) and dev not in devices:
                devices.append(dev)
    elif not devices:
        for dev in sorted(governance.local_devices):
            if dev not in devices:
                devices.append(dev)

    visible: list[dict[str, Any]] = []
    for dev in devices:
        if access is not None and not access.sees_device(actor, dev):
            continue
        driver = governance.driver_for(dev)
        visible.append(
            {
                "device_id": dev,
                "taken_over": governance.is_taken_over(dev),
                "active_agent_rights": governance.active_agent_rights(dev),
                "has_driver": driver is not None,
                "simulated": bool(driver is not None and is_driver_simulated(driver)),
                "can_takeover": (
                    _can_write_project(workflow, access, actor, project_id)
                    and _holds_chamber(access, actor, dev)
                    and governance.is_local(dev)
                ),
            }
        )
    return visible


class LazyModelActions:
    """Delays ``ModelActionLedger`` migration until a route actually reads an existing table or
    performs a write, so ``create_workbench`` never writes to ``workflow.sqlite3`` before
    ``Runtime.start()`` has finished control startup."""

    def __init__(
        self,
        workflow: WorkflowService,
        clock: Clock,
        *,
        access: Access | None = None,
        existing: ModelActionLedger | None = None,
    ) -> None:
        self._workflow = workflow
        self._clock = clock
        self._access = access
        self._ledger: ModelActionLedger | None = existing

    def has_table(self) -> bool:
        if self._ledger is not None:
            return True
        row = self._workflow.store.db.one(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_actions'"
        )
        return row is not None

    def get(self) -> ModelActionLedger:
        if self._ledger is None:
            self._ledger = ModelActionLedger(
                self._workflow.store.db,
                self._clock,
                autonomy_check=self._workflow.autonomy_on,
                access=self._access,
            )
        return self._ledger

    def existing_or_none(self) -> ModelActionLedger | None:
        if self._ledger is not None:
            return self._ledger
        if self.has_table():
            return self.get()
        return None


def add_model_action_routes(
    router: APIRouter,
    operator: Dependency,
    fresh: Dependency,
    workflow: WorkflowService,
    ledger_source: ModelActionLedger | LazyModelActions,
    governance: ChamberGovernance,
    clock: Clock,
    *,
    access: Access | None = None,
    events: WorkbenchEventStore | None = None,
) -> None:
    """Mount L2 AI setpoint audit, review, undo, deviation approval, and chamber takeover routes."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806
    Fresh = Annotated[Actor, Depends(fresh)]  # noqa: N806

    def _existing_ledger() -> ModelActionLedger | None:
        if isinstance(ledger_source, LazyModelActions):
            return ledger_source.existing_or_none()
        return ledger_source

    def _ledger() -> ModelActionLedger:
        if isinstance(ledger_source, LazyModelActions):
            return ledger_source.get()
        return ledger_source

    def _require_owner_project(actor: Actor, project_id: str) -> None:
        unknown = denials.unknown("project", project_id)
        project_write(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown

    def _require_chamber_lock(actor: Actor, device_id: str) -> None:
        if not governance.is_local(device_id):
            raise denials.unknown("device", device_id)
        if access is not None and access.locks.holder_of_device(device_id) != actor.id:
            raise Denied(
                "not_lock_holder",
                "lock this greenhouse first",
                reason="local_greenhouse_not_held",
            )

    def _require_chamber_project(
        authority: AgentAuthorityService, device_id: str, project_id: str
    ) -> None:
        assignment = authority.assignment_of(device_id)
        if assignment is not None and assignment.project_id != project_id:
            raise denials.unknown("device", device_id)

    @router.get("/projects/{project_id}/model-actions")
    async def list_model_actions(
        project_id: PathId,
        actor: Operator,
        device_id: str | None = None,
        only_pending: bool = False,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        unknown = denials.unknown("project", project_id)
        project_read(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
        now = clock.now()
        can_write = _can_write_project(workflow, access, actor, project_id)
        ledger = _existing_ledger()
        if ledger is None:
            return {
                "project_id": project_id,
                "can_write": can_write,
                "unreviewed_out_of_scope_count": 0,
                "max_unreviewed_out_of_scope": MAX_UNREVIEWED_OUT_OF_SCOPE,
                "out_of_scope_paused": False,
                "undo_window_seconds": UNDO_WINDOW_SECONDS,
                "actions": [],
                "deviations": [],
                "chambers": _chamber_governance_rows(
                    workflow, project_id, actor, access, governance, ()
                ),
                "now": now,
            }
        records = (
            ledger.unreviewed_out_of_scope(project_id)
            if only_pending
            else ledger.list_for_project(project_id)
        )
        if device_id is not None:
            records = [r for r in records if r.device_id == device_id]
        if access is not None and not access.is_admin(actor):
            records = [
                r for r in records if not r.device_id or access.sees_device(actor, r.device_id)
            ]
        # Newest first for the operator audit feed.
        ordered = list(reversed(records))[:limit]
        deviations = ledger.deviations_for_project(project_id)
        if device_id is not None:
            deviations = [d for d in deviations if d.device_id == device_id]
        if access is not None and not access.is_admin(actor):
            deviations = [d for d in deviations if access.sees_device(actor, d.device_id)]
        action_devices = [r.device_id for r in records if r.device_id]
        unreviewed = ledger.unreviewed_out_of_scope_count(project_id)
        return {
            "project_id": project_id,
            "can_write": can_write,
            "unreviewed_out_of_scope_count": unreviewed,
            "max_unreviewed_out_of_scope": ledger.max_unreviewed_out_of_scope,
            "out_of_scope_paused": unreviewed >= ledger.max_unreviewed_out_of_scope,
            "undo_window_seconds": ledger.undo_window_seconds,
            "actions": [
                _action_view(
                    record,
                    now=now,
                    can_write=can_write,
                    access=access,
                    actor=actor,
                    governance=governance,
                )
                for record in ordered
            ],
            "deviations": [_deviation_view(item) for item in reversed(deviations)],
            "chambers": _chamber_governance_rows(
                workflow, project_id, actor, access, governance, action_devices
            ),
            "now": now,
        }

    @router.post("/projects/{project_id}/model-actions/{action_id}/review")
    async def review_model_action(
        project_id: PathId, action_id: PathId, body: ReviewActionIn, actor: Operator
    ):
        _require_owner_project(actor, project_id)
        ledger = _ledger()
        existing = ledger.get(action_id)
        if existing is None or existing.project_id != project_id:
            raise denials.unknown("model_action", action_id)
        updated = ledger.review_action(action_id, actor, body.decision, note=body.note)
        unreviewed = ledger.unreviewed_out_of_scope_count(project_id)
        if events is not None:
            events.publish_best_effort(
                "action.applied",
                {
                    "action_id": updated.action_id,
                    "variable": updated.target_key,
                    "review_state": updated.review_state,
                    "decision": body.decision,
                    "operator": actor.id,
                    "unreviewed_out_of_scope_count": unreviewed,
                },
                project_id=project_id,
                device_id=updated.device_id,
            )
        return {
            "action": _action_view(
                updated,
                now=clock.now(),
                can_write=True,
                access=access,
                actor=actor,
                governance=governance,
            ),
            "unreviewed_out_of_scope_count": unreviewed,
            "out_of_scope_paused": unreviewed >= ledger.max_unreviewed_out_of_scope,
        }

    @router.post("/projects/{project_id}/model-actions/{action_id}/undo")
    async def undo_model_action(
        project_id: PathId, action_id: PathId, body: UndoActionIn, actor: Operator
    ):
        _require_owner_project(actor, project_id)
        ledger = _ledger()
        original = ledger.get(action_id)
        if original is None or original.project_id != project_id:
            raise denials.unknown("model_action", action_id)
        if not original.device_id:
            raise denials.unknown("device", "")
        _require_chamber_lock(actor, original.device_id)
        driver = governance.driver_for(original.device_id)
        if driver is None:
            raise Denied(
                "unavailable",
                "simulated chamber driver is not available for undo",
                reason="unavailable",
                params={},
            )
        authority = governance.authority_for(original.device_id)
        try:
            result = await kept(
                lambda _: ledger.undo_action(
                    action_id,
                    actor,
                    driver,
                    authority=authority,
                    reason=body.reason,
                    force=body.force,
                ),
                "operator undo of model setpoint action",
            )
        except DriverValidationError as error:
            raise Denied(
                "param",
                str(error),
                reason="param_bad_format",
                params={"field": error.variable},
            ) from error
        except UndoConflictError as conflict:
            raise Denied(
                "state",
                str(conflict),
                reason="device_differs_from_run_sheet",
                params={
                    "stage_id": action_id,
                    "channels": [conflict.variable],
                    "diffs": [
                        {
                            "variable": conflict.variable,
                            "expected": conflict.expected_value,
                            "current": conflict.current_value,
                            "previous": conflict.previous_value,
                        }
                    ],
                },
            ) from conflict
        unreviewed = ledger.unreviewed_out_of_scope_count(project_id)
        if events is not None:
            events.publish_best_effort(
                "action.reverted",
                {
                    "action_id": result.original_action.action_id,
                    "undo_action_id": result.undo_action.action_id,
                    "variable": result.original_action.target_key,
                    "restored_value": result.undo_action.applied_value,
                    "operator": actor.id,
                    "within_undo_window": result.within_undo_window,
                    "unreviewed_out_of_scope_count": unreviewed,
                },
                project_id=project_id,
                device_id=original.device_id,
            )
        now = clock.now()
        return {
            "original_action": _action_view(
                result.original_action,
                now=now,
                can_write=True,
                access=access,
                actor=actor,
                governance=governance,
            ),
            "undo_action": _action_view(
                result.undo_action,
                now=now,
                can_write=True,
                access=access,
                actor=actor,
                governance=governance,
            ),
            "within_undo_window": result.within_undo_window,
            "unreviewed_out_of_scope_count": unreviewed,
            "out_of_scope_paused": unreviewed >= ledger.max_unreviewed_out_of_scope,
        }

    @router.post("/projects/{project_id}/deviations/{deviation_id}/approve")
    async def approve_protocol_deviation(
        project_id: PathId, deviation_id: PathId, body: ApproveDeviationIn, actor: Operator
    ):
        _require_owner_project(actor, project_id)
        ledger = _ledger()
        existing = ledger.get_deviation(deviation_id)
        if existing is None or existing.project_id != project_id:
            raise denials.unknown("protocol_deviation", deviation_id)
        was_approved = existing.approved_at is not None
        updated = ledger.approve_deviation(deviation_id, actor, note=body.note)
        if events is not None and not was_approved:
            events.publish_best_effort(
                "action.applied",
                {
                    "deviation_id": updated.deviation_id,
                    "action_id": updated.action_id,
                    "factor_name": updated.factor_name,
                    "approved_by": actor.id,
                },
                project_id=project_id,
                device_id=updated.device_id,
            )
        return {"deviation": _deviation_view(updated)}

    @router.post("/projects/{project_id}/chambers/{device_id}/takeover")
    async def chamber_takeover(
        project_id: PathId,
        device_id: PathId,
        actor: Fresh,
        body: ChamberTakeoverIn | None = None,
    ):
        _require_owner_project(actor, project_id)
        _require_chamber_lock(actor, device_id)
        reason = body.reason if body is not None else ChamberTakeoverIn().reason
        authority = governance.authority_for(device_id)
        _require_chamber_project(authority, device_id, project_id)
        revoked = await kept(
            lambda _: authority.human_takeover(device_id, actor, reason=reason),
            "chamber human takeover",
        )
        stage_payload: dict[str, Any] | None = None
        active = workflow.active_stage(device_id)
        if (
            active is not None
            and active.project_id == project_id
            and active.state in (StageState.RUNNING, StageState.PAUSED)
        ):
            stage_rt = await kept(
                lambda edge: workflow.takeover(active.stage_id, actor, edge),
                "stage takeover during chamber takeover",
            )
            stage_payload = stage_rt.model_dump(mode="json", exclude={"run_sheet"})
        if events is not None:
            events.publish_best_effort(
                "chamber.takeover",
                {
                    "action": "takeover",
                    "device_id": device_id,
                    "revoked_agent_rights": list(revoked),
                    "stage_id": None if stage_payload is None else stage_payload["stage_id"],
                    "operator": actor.id,
                    "reason": reason,
                },
                project_id=project_id,
                device_id=device_id,
                needs_you=True,
            )
        return {
            "project_id": project_id,
            "device_id": device_id,
            "taken_over": True,
            "revoked_agent_rights": list(revoked),
            "stage": stage_payload,
        }

    @router.post("/projects/{project_id}/chambers/{device_id}/handback")
    async def chamber_handback(project_id: PathId, device_id: PathId, actor: Operator):
        _require_owner_project(actor, project_id)
        _require_chamber_lock(actor, device_id)
        authority = governance.authority_for(device_id)
        _require_chamber_project(authority, device_id, project_id)
        authority.human_handback(device_id, actor)
        if events is not None:
            events.publish_best_effort(
                "chamber.takeover",
                {
                    "action": "handback",
                    "device_id": device_id,
                    "operator": actor.id,
                },
                project_id=project_id,
                device_id=device_id,
                needs_you=False,
            )
        return {
            "project_id": project_id,
            "device_id": device_id,
            "taken_over": False,
        }
