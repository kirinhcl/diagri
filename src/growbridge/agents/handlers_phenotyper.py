"""Phenotyper tool handlers for the ``research-8`` team specification.

Provides strictly project-chamber-scoped access to RGB, multispectral, thermal, and 3D phenotype
capture records and shared-imager capture queueing alongside stage inspection, dataset freezing,
and sandboxed exploratory trait analysis. Never imports ``growbridge.sim`` and never holds any
device-control or stage-control tools.
"""

from __future__ import annotations

import inspect
from typing import Any, Literal

from pydantic import Field, field_validator

from growbridge.agents.handlers_common import (
    Deps,
    ToolInput,
    bound_task,
    project_chambers,
    require_chamber_project,
    unavailable,
)
from growbridge.agents.handlers_evidence import query_evidence_tool
from growbridge.agents.handlers_researcher import (
    FreezeInput,
    InspectInput,
    LocalAnalysisInput,
    _freeze,
    _inspect,
    _local_analysis,
)
from growbridge.agents.tools import Tool
from growbridge.ports import Denied

ROLE = "phenotyper"
Modality = Literal["rgb", "multispectral", "thermal", "structural_3d"]
MAX_CAPTURES_RETURNED = 100


def _strip_non_empty(value: str, field_name: str) -> str:
    trimmed = value.strip()
    if not trimmed:
        raise ValueError(f"{field_name} must not be blank or whitespace-only")
    return trimmed


class ListPhenotypeCapturesInput(ToolInput):
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    modality: Modality | None = None
    limit: int = Field(default=20, ge=1, le=MAX_CAPTURES_RETURNED)

    @field_validator("device_id")
    @classmethod
    def _non_blank_device(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_non_empty(value, "device_id")


class RequestPhenotypeCaptureInput(ToolInput):
    device_id: str = Field(min_length=1, max_length=128)
    modality: Modality = "rgb"
    reason: str = Field(
        min_length=1,
        max_length=300,
        description="Why this capture is needed for phenotyping or quality verification.",
    )

    @field_validator("device_id", "reason")
    @classmethod
    def _non_blank(cls, value: str, info: Any) -> str:
        return _strip_non_empty(value, info.field_name)


def _record_to_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, dict):
        return dict(record)
    to_dict = getattr(record, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    return {
        "capture_id": getattr(record, "capture_id", None),
        "chamber_id": getattr(record, "chamber_id", None),
        "modality": str(getattr(record, "modality", "")),
        "completed_at": getattr(record, "completed_at", None),
        "metrics": dict(getattr(record, "metrics", {})),
    }


def _coerce_modality(imagers: Any, modality: str) -> Any:
    """Resolve ``modality`` to the pool's own enum value when available (never imports sim)."""
    specs_fn = getattr(imagers, "specs", None)
    if callable(specs_fn):
        for spec in specs_fn():
            candidate = getattr(spec, "modality", None)
            if candidate is not None and _modality_str(candidate) == modality:
                return candidate
    return modality


def _modality_str(value: Any) -> str:
    return str(getattr(value, "value", value)).strip().lower()


def _owner_user_id(deps: Deps, project_id: str) -> str:
    store = getattr(deps.workflow, "store", None)
    if store is not None and hasattr(store, "project_owner"):
        owner = store.project_owner(project_id)
        if isinstance(owner, str) and owner.strip():
            return owner.strip()
    return project_id


def _visible_chambers(deps: Deps, project_id: str) -> tuple[str, ...]:
    allowed = project_chambers(deps, project_id)
    if allowed is not None:
        return allowed
    single = getattr(deps.control, "device_id", None)
    return (single,) if single is not None else ()


def build_phenotyper_tools(deps: Deps, *, role: str = ROLE) -> list[Tool]:
    """Build the ``phenotyper`` role tools scoped to the running project's chambers."""

    def list_phenotype_captures(data: ListPhenotypeCapturesInput) -> dict[str, Any]:
        task = bound_task(deps)
        if data.device_id is not None:
            require_chamber_project(deps, data.device_id)
            target_chambers = frozenset({data.device_id})
        else:
            target_chambers = frozenset(_visible_chambers(deps, task.project_id))

        owner_uid = _owner_user_id(deps, task.project_id)
        captures: list[dict[str, Any]] = []
        pending_requests: list[dict[str, Any]] = []
        imagers = deps.imagers
        if imagers is not None:
            raw_records: Any = ()
            if hasattr(imagers, "completed_records"):
                raw_records = imagers.completed_records
                if callable(raw_records):
                    raw_records = raw_records()
            elif hasattr(imagers, "list_captures"):
                raw_records = imagers.list_captures()
            for rec in raw_records:
                rec_dict = _record_to_dict(rec)
                cid = str(rec_dict.get("chamber_id", ""))
                if cid not in target_chambers:
                    continue
                # Isolate historical captures across chamber reassignments by user_id.
                rec_uid = rec_dict.get("user_id")
                if rec_uid is not None and str(rec_uid).strip() != owner_uid:
                    continue
                if data.modality is not None and _modality_str(rec_dict.get("modality")) != (
                    data.modality
                ):
                    continue
                captures.append(rec_dict)

            # Include only THIS user's/project's own pending imaging queue items.
            raw_requests = getattr(imagers, "requests", None)
            if callable(raw_requests):
                raw_requests = raw_requests()
            if isinstance(raw_requests, dict):
                iter_reqs = raw_requests.values()
            elif raw_requests is not None:
                iter_reqs = raw_requests
            else:
                iter_reqs = ()
            for req in iter_reqs:
                req_dict = _record_to_dict(req)
                cid = str(req_dict.get("chamber_id", ""))
                status = str(req_dict.get("status", "")).lower()
                if cid not in target_chambers:
                    continue
                req_uid = req_dict.get("user_id")
                if req_uid is not None and str(req_uid).strip() != owner_uid:
                    continue
                if status not in ("queued", "warming_up", "capturing"):
                    continue
                if data.modality is not None and _modality_str(req_dict.get("modality")) != (
                    data.modality
                ):
                    continue
                pending_requests.append(req_dict)

        captures.sort(key=lambda item: float(item.get("completed_at") or 0.0), reverse=True)
        return {
            "project_id": task.project_id,
            "chambers": sorted(target_chambers),
            "captures": captures[: data.limit],
            "total_captures": len(captures),
            "pending_requests": pending_requests,
        }

    def request_phenotype_capture(data: RequestPhenotypeCaptureInput) -> dict[str, Any]:
        task = require_chamber_project(deps, data.device_id)
        imagers = deps.imagers
        if imagers is None:
            unavailable("imaging queue")

        user_id = _owner_user_id(deps, task.project_id)
        submit_fn = (
            getattr(imagers, "submit_request", None)
            or getattr(imagers, "request_capture", None)
            or getattr(imagers, "submit_capture", None)
        )
        if not callable(submit_fn):
            unavailable("imaging queue")

        call_kwargs: dict[str, Any] = {
            "chamber_id": data.device_id,
            "user_id": user_id,
            "modality": _coerce_modality(imagers, data.modality),
        }
        try:
            sig = inspect.signature(submit_fn)
            if "reason" in sig.parameters or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                call_kwargs["reason"] = data.reason.strip()
        except (TypeError, ValueError):
            pass

        try:
            req = submit_fn(**call_kwargs)
        except Denied:
            raise
        except (KeyError, ValueError) as err:
            raise Denied(
                "scope",
                f"imaging request rejected for chamber {data.device_id}: {err}",
                reason="unknown_device",
                params={"device_id": data.device_id},
            ) from None
        except Exception as err:
            if type(err).__name__ == "QuotaExceededError":
                quota = int(getattr(err, "quota", 0) or 0)
                raise Denied(
                    "quota",
                    str(err),
                    reason="quota_proposal_limit",
                    params={"max_proposals": quota},
                ) from None
            raise

        if hasattr(req, "reason") and not getattr(req, "reason", ""):
            try:
                req.reason = data.reason.strip()
            except Exception:
                pass

        info = _record_to_dict(req)
        return {
            "queued": True,
            "request_id": info.get("request_id"),
            "device_id": data.device_id,
            "modality": _modality_str(info.get("modality", data.modality)),
            "imager_id": info.get("imager_id"),
            "status": info.get("status", "queued"),
            "reason": data.reason.strip(),
        }

    return [
        Tool(
            "inspect_stage_data",
            "Read-only preview of a started stage's data coverage, gaps, measurements, "
            "and snapshots within this project.",
            InspectInput,
            lambda d: _inspect(deps, d, expected_role=role),
        ),
        Tool(
            "freeze_dataset",
            "Freeze a stage's data into a verified snapshot for phenotype trait extraction.",
            FreezeInput,
            lambda d: _freeze(deps, d, expected_role=role),
            writes=True,
        ),
        Tool(
            "run_local_analysis",
            "Run an exploratory Python script in the sandbox on a verified snapshot of this "
            "project to compute canopy or multimodal phenotype summaries.",
            LocalAnalysisInput,
            lambda d: _local_analysis(deps, d, expected_role=role),
            sandbox=True,
        ),
        query_evidence_tool(deps),
        Tool(
            "list_phenotype_captures",
            "List completed RGB, multispectral, thermal, or 3D phenotype capture records and "
            "pending imaging requests strictly for chambers assigned to this project.",
            ListPhenotypeCapturesInput,
            list_phenotype_captures,
        ),
        Tool(
            "request_phenotype_capture",
            "Queue a shared-imager RGB, multispectral, thermal, or 3D phenotyping capture for "
            "a chamber assigned to this project (subject to per-user fair imaging quota).",
            RequestPhenotypeCaptureInput,
            request_phenotype_capture,
            writes=True,
        ),
    ]
