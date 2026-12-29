"""Cross-Chamber Coordinator tool handlers for the ``research-8`` team specification.

Provides strictly project-scoped multi-chamber ownership views, deterministic randomized
block allocation drafting (registered as an artifact requiring operator approval — never mutating
live assignments or starting stages), and scoped delegation to ``planner``, ``controller``, and
``phenotyper`` roles.
"""

from __future__ import annotations

import json
import random
from typing import Any

from pydantic import Field, field_validator

from growbridge.agents.handlers_common import (
    Deps,
    ToolInput,
    project_chambers,
    require_chamber_project,
    require_project,
)
from growbridge.agents.handlers_orchestrator import build_orchestrator_tools
from growbridge.agents.role_registry import RoleRegistry
from growbridge.agents.tools import Tool
from growbridge.archive.ids import file_digest, new_id
from growbridge.archive.models import Artifact
from growbridge.ports import Denied
from growbridge.workflow.model_actions import is_driver_simulated
from growbridge.workflow.states import StageState

ROLE = "coordinator"


def _strip_non_empty(value: str, field_name: str) -> str:
    trimmed = value.strip()
    if not trimmed:
        raise ValueError(f"{field_name} must not be blank or whitespace-only")
    return trimmed


class ProjectChambersInput(ToolInput):
    project_id: str = Field(min_length=1, max_length=128)

    @field_validator("project_id")
    @classmethod
    def _non_blank_project(cls, value: str) -> str:
        return _strip_non_empty(value, "project_id")


class AllocationDraftInput(ToolInput):
    """Deterministic randomized multi-chamber treatment allocation draft."""

    project_id: str = Field(min_length=1, max_length=128)
    protocol_id: str = Field(min_length=1, max_length=128)
    chamber_ids: tuple[str, ...] = Field(min_length=1, max_length=32)
    treatment_ids: tuple[str, ...] = Field(min_length=1, max_length=16)
    blocks: int = Field(default=1, ge=1, le=32)
    seed: int = Field(default=1, ge=0, le=2_147_483_647)
    notes: str = Field(default="", max_length=1000)

    @field_validator("project_id", "protocol_id")
    @classmethod
    def _non_blank_ids(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, info.field_name)

    @field_validator("chamber_ids", "treatment_ids")
    @classmethod
    def _non_blank_tuple(cls, values: tuple[str, ...], info: Any) -> tuple[str, ...]:
        return tuple(_strip_non_empty(v, info.field_name) for v in values)


def _chamber_summary(deps: Deps, project_id: str, device_id: str) -> dict[str, Any]:
    drivers = deps.chamber_drivers or {}
    driver = drivers.get(device_id)
    authority = deps.authority
    assignment = authority.assignment_of(device_id) if authority is not None else None
    active_stage_id: str | None = None
    store = getattr(deps.workflow, "store", None)
    if store is not None:
        for st in store.stages_in((StageState.RUNNING, StageState.PAUSED)):
            if st.project_id == project_id and st.device_id == device_id:
                active_stage_id = st.stage_id
                break
    return {
        "device_id": device_id,
        "project_id": project_id,
        "is_simulated": is_driver_simulated(driver) if driver is not None else None,
        "connected": bool(driver.connected()) if driver is not None else None,
        "taken_over": bool(authority.is_taken_over(device_id)) if authority is not None else False,
        "expires_at": assignment.expires_at if assignment is not None else None,
        "active_stage_id": active_stage_id,
    }


def _balanced_randomized_plan(
    chamber_ids: tuple[str, ...],
    treatment_ids: tuple[str, ...],
    blocks: int,
    seed: int,
) -> list[dict[str, Any]]:
    """Produce a deterministic randomized block assignment mapping chambers to treatments."""
    rng = random.Random(seed)
    assignments: list[dict[str, Any]] = []
    n_chambers = len(chamber_ids)
    n_treatments = len(treatment_ids)
    for block in range(1, blocks + 1):
        # Repeat treatments evenly across available chambers, then shuffle deterministically.
        pool = [treatment_ids[i % n_treatments] for i in range(n_chambers)]
        rng.shuffle(pool)
        for chamber_id, treatment_id in zip(chamber_ids, pool, strict=True):
            assignments.append(
                {
                    "block": block,
                    "chamber_id": chamber_id,
                    "treatment_id": treatment_id,
                }
            )
    return assignments


def build_coordinator_tools(
    deps: Deps,
    *,
    registry: RoleRegistry | None = None,
    role: str = ROLE,
) -> list[Tool]:
    """Build the ``coordinator`` (cross-chamber coordination) role tools."""
    base_tools = build_orchestrator_tools(deps, registry=registry, role=role)

    def list_project_chambers(data: ProjectChambersInput) -> dict[str, Any]:
        require_project(deps, data.project_id)
        allowed = project_chambers(deps, data.project_id)
        if allowed is None:
            single = getattr(deps.control, "device_id", None)
            allowed = (single,) if single is not None else ()
        return {
            "project_id": data.project_id,
            "chambers": [_chamber_summary(deps, data.project_id, cid) for cid in allowed],
        }

    def draft_chamber_allocation(data: AllocationDraftInput) -> dict[str, Any]:
        task = require_project(deps, data.project_id)
        if len(set(data.chamber_ids)) != len(data.chamber_ids):
            raise Denied(
                "param",
                "chamber_ids must not contain duplicate chambers",
                reason="param_bad_format",
                params={"field": "chamber_ids"},
            )
        if len(set(data.treatment_ids)) != len(data.treatment_ids):
            raise Denied(
                "param",
                "treatment_ids must not contain duplicate treatments",
                reason="param_bad_format",
                params={"field": "treatment_ids"},
            )
        for cid in data.chamber_ids:
            require_chamber_project(deps, cid)

        protocol = deps.workflow.store.latest_protocol(data.protocol_id, data.project_id)
        if protocol is None:
            raise Denied(
                "state",
                f"no protocol {data.protocol_id} in project {data.project_id}",
                reason="protocol_not_found",
                params={"protocol_id": data.protocol_id, "project_id": data.project_id},
            )

        known_treatments = {t.id for t in protocol.treatments}
        if known_treatments:
            unknown = [tid for tid in data.treatment_ids if tid not in known_treatments]
            if unknown:
                raise Denied(
                    "param",
                    f"unknown treatment_id {unknown[0]!r} for protocol {data.protocol_id}",
                    reason="unknown_treatment",
                    params={"treatment_id": unknown[0]},
                )

        assignments = _balanced_randomized_plan(
            data.chamber_ids, data.treatment_ids, data.blocks, data.seed
        )
        draft_id = new_id("alloc")
        payload = {
            "draft_id": draft_id,
            "project_id": data.project_id,
            "protocol_id": data.protocol_id,
            "protocol_version": protocol.version,
            "seed": data.seed,
            "blocks": data.blocks,
            "chamber_ids": list(data.chamber_ids),
            "treatment_ids": list(data.treatment_ids),
            "assignments": assignments,
            "notes": data.notes.strip(),
            "requires_operator_approval": True,
        }

        artifact_id: str | None = None
        if deps.archive is not None:
            out_dir = deps.work_root / "allocations"
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"{draft_id}.json"
            path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            artifact = Artifact(
                id=draft_id,
                task_id=task.id,
                kind="allocation_draft",
                path=str(path),
                sha256=file_digest(path),
                label="exploratory",
                parameters={
                    "project_id": data.project_id,
                    "protocol_id": data.protocol_id,
                    "seed": data.seed,
                    "blocks": data.blocks,
                },
            )
            deps.archive.add_artifact(artifact)
            artifact_id = artifact.id

        return {
            "drafted": True,
            "draft_id": draft_id,
            "artifact_id": artifact_id,
            "project_id": data.project_id,
            "protocol_id": data.protocol_id,
            "seed": data.seed,
            "blocks": data.blocks,
            "assignments": assignments,
            "requires_operator_approval": True,
        }

    return [
        *base_tools,
        Tool(
            "list_project_chambers",
            "List chambers assigned to this project along with connection, simulation, "
            "human-takeover, and active-stage status. Never exposes other projects' chambers.",
            ProjectChambersInput,
            list_project_chambers,
        ),
        Tool(
            "draft_chamber_allocation",
            "Draft a deterministic randomized block allocation of protocol treatments across "
            "chambers assigned to this project. Saves a draft artifact for operator review; "
            "never modifies live chamber assignments or starts stages.",
            AllocationDraftInput,
            draft_chamber_allocation,
            writes=True,
        ),
    ]
