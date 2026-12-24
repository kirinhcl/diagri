"""Planner tool handlers (architecture doc §4, §6): read capabilities and prior runs, check a
design, validate a run sheet, and file a draft. A draft always waits for operator approval."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from growbridge.agents.handlers_common import (
    MAX_ITEMS,
    Deps,
    DraftInput,
    ToolInput,
    bound_task,
    check_sheet,
    findings_json,
    require_experiment_project,
    require_project,
    require_round_project,
    sheet_protocol,
    submit_draft,
)
from growbridge.agents.handlers_evidence import build_evidence_tools
from growbridge.agents.tools import Tool
from growbridge.archive.models import RunSheet
from growbridge.planning.design import check_experimental_design, estimate_sample_size
from growbridge.planning.evidence_validity import evidence_gate, evidence_review
from growbridge.ports import Denied

ROLE = "planner"


class NoInput(ToolInput):
    pass


class PriorRunsInput(ToolInput):
    experiment_id: str


class DesignInput(ToolInput):
    project_id: str
    protocol_id: str


class SampleSizeInput(ToolInput):
    effect: float = Field(
        gt=0,
        description="The difference between two treatments to detect, in the primary endpoint's "
        "unit and without its sign.",
    )
    sd: float = Field(
        gt=0,
        description="A standard deviation of the primary endpoint, in the unit of `effect`. For "
        "`paired_block`: of the difference between two treatments in the same block, from block "
        "to block. For `two_group`: of the values under the same treatment, from round to round. "
        "Always for one tent per treatment, never between plants inside one tent. When it is not "
        "known, do not guess and do not call this tool: plan a pilot.",
    )
    alpha: float = Field(default=0.05, gt=0, lt=1)
    power: float = Field(default=0.8, gt=0, lt=1)
    design: Literal["paired_block", "two_group"] = Field(
        default="paired_block",
        description="The protocol's analysis method. It decides which `sd` is needed.",
    )


class ValidateInput(ToolInput):
    run_sheet: RunSheet
    round_id: str | None = None  # check the treatment of this round, as save_plan_draft will


def build_planner_tools(deps: Deps) -> list[Tool]:
    def capabilities(_: NoInput) -> dict:
        return deps.control.capabilities().model_dump(mode="json")

    def prior_runs(data: PriorRunsInput) -> dict:
        require_experiment_project(deps, data.experiment_id)
        snapshots = deps.archive.snapshots(data.experiment_id)
        rows = deps.archive.measurements(data.experiment_id)
        if deps.holdout is not None:  # a held-out outcome must not even be counted
            keep = deps.holdout.development_filter(bound_task(deps).project_id)
            rows = tuple(row for row in rows if keep(row))
        return {
            "experiment_id": data.experiment_id,
            "snapshots": [
                {"id": s.id, "version": s.version, "complete": s.complete, "coverage": s.coverage}
                for s in snapshots[-MAX_ITEMS:]
            ],
            "measurements": len(rows),
        }

    def design(data: DesignInput) -> dict:
        require_project(deps, data.project_id)
        protocol = deps.workflow.store.latest_protocol(data.protocol_id, data.project_id)
        if protocol is None:
            raise Denied(
                "state",
                f"no protocol {data.protocol_id} in project {data.project_id}",
                reason="protocol_not_found",
                params={"protocol_id": data.protocol_id, "project_id": data.project_id},
            )
        return {
            "findings": findings_json(check_experimental_design(protocol), deps.workflow.rulebook)
        }

    def sample_size(data: SampleSizeInput) -> dict:
        size = estimate_sample_size(data.effect, data.sd, data.alpha, data.power, data.design)
        return {"size": size, "design": data.design}

    def validate(data: ValidateInput) -> dict:
        if data.round_id is not None:
            require_round_project(deps, data.round_id)
        sheet = data.run_sheet
        require_project(deps, sheet.project_id)  # evidence is scoped by the sheet's project
        protocol = sheet_protocol(deps, sheet)
        findings = (
            *check_sheet(deps, sheet, data.round_id),
            *evidence_gate(sheet, deps.archive),
            *evidence_review(sheet, deps.archive, deps.workflow.catalog, protocol),
        )
        return {"findings": findings_json(findings, deps.workflow.rulebook)}

    def save_draft(data: DraftInput) -> dict:
        return submit_draft(deps, ROLE, data)

    return [
        Tool(
            "get_device_capabilities",
            "Read sensors, channels, level ranges and the controller's minimum running levels.",
            NoInput,
            capabilities,
        ),
        Tool(
            "find_prior_runs",
            "List snapshots and measurement counts of an experiment.",
            PriorRunsInput,
            prior_runs,
        ),
        Tool("check_experimental_design", "Check a saved protocol's design.", DesignInput, design),
        Tool(
            "estimate_sample_size",
            "Estimate the number of blocks (rounds, side by side) needed.",
            SampleSizeInput,
            sample_size,
        ),
        Tool(
            "validate_run_sheet",
            "Validate a run sheet without saving it. Pass round_id to also check that it applies "
            "the round's allocated treatment (timed actions on a host-controlled channel), as "
            "save_plan_draft does.",
            ValidateInput,
            validate,
        ),
        Tool(
            "save_plan_draft",
            "File a run sheet draft for operator review (not an approval).",
            DraftInput,
            save_draft,
            writes=True,
        ),
        *build_evidence_tools(deps),
    ]
