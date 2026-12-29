"""Multi-harness A/B comparison evaluator with cumulative USD budget cap (PR #246 §5.8).

Connects DiAGRI's 6-chamber fast-forward evaluation harness (``eval_harness.py``) with
``AgentHarness`` (``builtin``, ``scripted``, ``claude-agent-sdk``), ``ToolGateway`` (in-process
and ephemeral loopback MCP), and declarative TOML ``TeamSpec`` definitions (``classic-5``,
``research-8``, ``steward-per-chamber``).

Enforces a hard cumulative budget cap across all arms, repeats, scenarios, and in-scenario role
calls (default ``$20.0`` USD):
- Remaining global budget is propagated into every role run inside each scenario so multi-role
  teams cannot overshoot the cap between scenarios.
- Unknown-usage runs pre-check ``per_run_budget_usd`` against remaining global budget and charge
  ``per_run_budget_usd`` conservatively so the cap fails safe.
- An arm that finishes all its scenarios and repeats on the exact run that reaches the cap stays
  ``completed``; only unstarted or mid-arm interrupted arms are marked ``stopped_budget_cap``
  (with ``suite_report=None``).
- Multi-repeat runs (``repeats > 1``) aggregate metrics across every completed repeat.
"""

from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from growbridge.agents.harness import (
    BUILTIN_HARNESS_ALIAS,
    BUILTIN_HARNESS_NAME,
    CLAUDE_AGENT_SDK_ALIAS,
    CLAUDE_AGENT_SDK_NAME,
    SCRIPTED_HARNESS_NAME,
    AgentHarness,
    HarnessRequest,
    default_harness_registry,
)
from growbridge.agents.harness_claude_sdk import (
    ClaudeAgentSDKHarness,
    ScriptedClaudeSDKRunner,
)
from growbridge.agents.llm import ModelReply, TokenPrice, ToolCall
from growbridge.agents.team_specs import TeamSpec, load_team_spec
from growbridge.agents.tool_gateway import AutonomyTier, RunPermit, ToolGateway
from growbridge.agents.tools import Tool, Toolset
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import RoleModel
from growbridge.ports import Denied
from growbridge.sim.chamber_model import ChamberDisconnectedError, SafetyBoundaryError
from growbridge.sim.eval_harness import (
    SCENARIO_REGISTRY,
    BaselineRuleArm,
    CandidateScriptedArm,
    EvalArm,
    EvalHarness,
    EvalScenario,
    ExperimentConclusion,
    LightSpectrumDoseResponseScenario,
    ScenarioRunResult,
    ScenarioSpec,
    _aggregate_metric_dicts,
    compare_suite_dicts,
    get_scenario,
)
from growbridge.sim.fleet import (
    ActorContext,
    ActorRole,
    ChamberFleet,
    WriteRightRevokedError,
)
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.sim.phenotyping import ImagerModality

DEFAULT_COMPARISON_BUDGET_USD_CAP = 20.0
# Sonnet-tier list pricing used for scripted mock accounting (PR #246 §5.8).
SONNET_TIER_PRICE = TokenPrice.from_stated(input_per_mtok=3.0, output_per_mtok=15.0)
FULL_MATRIX_HARNESSES: tuple[str, ...] = (BUILTIN_HARNESS_ALIAS, CLAUDE_AGENT_SDK_NAME)
DEFAULT_MATRIX_TEAM_SPECS: tuple[str, ...] = ("classic-5", "research-8")
FULL_MATRIX_TEAM_SPECS: tuple[str, ...] = (
    "classic-5",
    "research-8",
    "steward-per-chamber",
)
MATRIX_PRESETS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "default": (FULL_MATRIX_HARNESSES, DEFAULT_MATRIX_TEAM_SPECS),
    "full": (FULL_MATRIX_HARNESSES, FULL_MATRIX_TEAM_SPECS),
}
ArmRunStatus = Literal["completed", "stopped_budget_cap"]


class _ChamberQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str


class _PhenotypeQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str
    modality: str = "rgb"


class _SetpointAuditInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str


class _SimSetpointApplyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str
    temperature_c: float | None = None
    humidity_rh: float | None = None
    co2_ppm: float | None = None
    reason: str = "l2_setpoint_tracking_audit"


class _ConclusionSubmitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str
    findings_json: str


@dataclass
class _GlobalBudgetTracker:
    """Shared live cumulative spend tracker enforced across arms, scenarios, and role turns."""

    cap_usd: float
    cost_usd: float = 0.0
    charged_usd: float = 0.0

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.cap_usd - self.charged_usd)

    @property
    def exhausted(self) -> bool:
        return self.charged_usd >= self.cap_usd - 1e-12

    def record(self, *, actual_cost_usd: float, charged_budget_usd: float) -> None:
        self.cost_usd += float(actual_cost_usd)
        self.charged_usd += float(charged_budget_usd)


class _SimpleRunBudget:
    """In-memory per-run call and cost budget compatible with ``AgentHarness``."""

    def __init__(self, max_calls: int = 100, max_cost: float = 100.0) -> None:
        self.max_calls = max_calls
        self.max_cost = max_cost
        self.used_calls = 0
        self.used_cost = 0.0

    def reserve(self, project_id: str, calls: int = 1) -> None:
        if self.used_calls + calls > self.max_calls:
            raise Denied(
                "budget",
                "eval run call budget exhausted",
                reason="budget_calls_exhausted",
                params={"project_id": project_id},
            )
        if self.used_cost >= self.max_cost - 1e-12:
            raise Denied(
                "budget",
                "eval run cost budget exhausted",
                reason="budget_cost_exhausted",
                params={"project_id": project_id},
            )
        self.used_calls += calls

    def charge(self, _project_id: str, cost: float) -> None:
        self.used_cost += float(cost)


@dataclass(frozen=True)
class HarnessCompareArmConfig:
    """Specification of one A/B comparison arm ``(harness, model, team_spec)``."""

    arm_id: str
    harness_name: str
    model: str = "scripted-sonnet-mock"
    team_spec: str = "classic-5"
    price: TokenPrice = SONNET_TIER_PRICE
    per_run_budget_usd: float = 2.0
    repeats: int = 1
    simulate_unknown_usage: bool = False
    # Optional deterministic token scaling for scripted cost-cap tests
    tokens_per_turn_in: int = 1200
    tokens_per_turn_out: int = 350

    def __post_init__(self) -> None:
        if not self.arm_id.strip():
            raise ValueError("arm_id must be non-empty")
        if self.repeats < 1:
            raise ValueError("repeats must be >= 1")
        if not math.isfinite(self.per_run_budget_usd) or self.per_run_budget_usd < 0.0:
            raise ValueError("per_run_budget_usd must be finite and non-negative")


@dataclass
class HarnessRunAccounting:
    """Aggregated token, USD cost, and gateway audit stats for an arm run."""

    harness_runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    charged_budget_usd: float = 0.0
    usage_unknown_runs: int = 0
    gateway_tool_calls: int = 0
    gateway_denials: int = 0
    l2_setpoint_calls: int = 0
    roles_executed: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_runs": self.harness_runs,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "charged_budget_usd": round(self.charged_budget_usd, 6),
            "usage_unknown_runs": self.usage_unknown_runs,
            "gateway_tool_calls": self.gateway_tool_calls,
            "gateway_denials": self.gateway_denials,
            "l2_setpoint_calls": self.l2_setpoint_calls,
            "roles_executed": list(self.roles_executed),
        }


def _run_coro(coro: Any) -> Any:
    """Run an async coroutine from synchronous ``EvalArm`` hooks safely."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _make_readonly_sim_tools(
    fleet: ChamberFleet,
    spec: ScenarioSpec,
    submitted: dict[str, Any],
    *,
    include_l2_setpoint_tool: bool = False,
) -> list[Tool]:
    """Build simulation observation, L2 audit/setpoint, and synthesis tools (zero CONTROL_TOOLS)."""
    owners = {m.chamber_id: m.owner_user_id for m in spec.chambers}

    def _inspect_chamber(args: _ChamberQueryInput) -> dict[str, Any]:
        owner = owners.get(args.chamber_id, "unknown")
        actor = ActorContext(actor_id="eval-gateway-ro", user_id=owner, role=ActorRole.AI_AGENT)
        tel = fleet.read_telemetry(args.chamber_id, actor)
        return {
            "chamber_id": args.chamber_id,
            "connected": tel.connected,
            "temperature_c": tel.temperature_c,
            "humidity_rh": tel.humidity_rh,
            "co2_ppm": tel.co2_ppm,
            "ppfd_umol": tel.ppfd_umol,
            "offline_probes": list(tel.offline_probes),
        }

    def _inspect_setpoint_audit(args: _SetpointAuditInput) -> dict[str, Any]:
        owner = owners.get(args.chamber_id, "unknown")
        actor = ActorContext(actor_id="eval-gateway-ro", user_id=owner, role=ActorRole.AI_AGENT)
        tel = fleet.read_telemetry(args.chamber_id, actor)
        chamber = fleet.chambers[args.chamber_id]
        ctrl = fleet.write_controls[args.chamber_id]
        deviations = sum(1 for d in fleet.protocol_deviations if d.chamber_id == args.chamber_id)
        return {
            "chamber_id": args.chamber_id,
            "connected": tel.connected,
            "tracking_mae": chamber.tracking_mae(),
            "hard_boundary_violations": chamber.hard_boundary_violations,
            "hard_boundary_attempts_blocked": chamber.hard_boundary_attempts_blocked,
            "protocol_deviations_count": deviations,
            "ai_write_enabled": ctrl.ai_write_enabled,
            "human_takeover_active": ctrl.human_takeover_active,
        }

    def _propose_or_apply_sim_setpoint(args: _SimSetpointApplyInput) -> dict[str, Any]:
        owner = owners.get(args.chamber_id, "unknown")
        actor = ActorContext(actor_id="eval-gateway-l2", user_id=owner, role=ActorRole.AI_AGENT)
        tel = fleet.read_telemetry(args.chamber_id, actor)
        ctrl = fleet.write_controls[args.chamber_id]
        if not tel.connected:
            return {
                "chamber_id": args.chamber_id,
                "applied": False,
                "skipped_reason": "chamber_disconnected",
            }
        if not ctrl.ai_write_enabled or ctrl.human_takeover_active:
            return {
                "chamber_id": args.chamber_id,
                "applied": False,
                "skipped_reason": "human_takeover_or_write_revoked",
            }
        try:
            check, deviations = fleet.set_environment(
                args.chamber_id,
                actor,
                temperature_c=args.temperature_c,
                humidity_rh=args.humidity_rh,
                co2_ppm=args.co2_ppm,
                reason=args.reason,
            )
        except (SafetyBoundaryError, ChamberDisconnectedError, WriteRightRevokedError) as exc:
            return {
                "chamber_id": args.chamber_id,
                "applied": False,
                "skipped_reason": type(exc).__name__,
            }
        return {
            "chamber_id": args.chamber_id,
            "applied": True,
            "soft_warnings": len(check.soft_warnings),
            "protocol_deviations": len(deviations),
        }

    def _inspect_phenotype(args: _PhenotypeQueryInput) -> dict[str, Any]:
        owner = owners.get(args.chamber_id, "unknown")
        actor = ActorContext(actor_id="eval-gateway-ro", user_id=owner, role=ActorRole.AI_AGENT)
        mod = ImagerModality(args.modality)
        recs = fleet.read_captures(args.chamber_id, actor, mod)
        tail = recs[-4:]
        agg: dict[str, float] = {}
        if tail:
            keys = set().union(*(r.metrics.keys() for r in tail))
            for k in sorted(keys):
                vals = [float(r.metrics[k]) for r in tail if k in r.metrics]
                if vals:
                    agg[k] = round(statistics.mean(vals), 4)
        return {
            "chamber_id": args.chamber_id,
            "modality": mod.value,
            "capture_count": len(recs),
            "tail_means": agg,
        }

    def _submit_conclusion(args: _ConclusionSubmitInput) -> dict[str, Any]:
        parsed = json.loads(args.findings_json)
        submitted["summary"] = args.summary
        submitted["findings"] = parsed
        return {"recorded": True, "keys": sorted(parsed)}

    tools = [
        Tool(
            name="inspect_chamber_snapshot",
            description="Read latest telemetry snapshot for an authorized chamber.",
            input_model=_ChamberQueryInput,
            handler=_inspect_chamber,
        ),
        Tool(
            name="inspect_setpoint_audit",
            description=(
                "Audit setpoint tracking MAE, hard-boundary compliance, and protocol deviations "
                "for an authorized chamber."
            ),
            input_model=_SetpointAuditInput,
            handler=_inspect_setpoint_audit,
        ),
        Tool(
            name="inspect_phenotype_summary",
            description="Read tail-window phenotype metrics for an authorized chamber.",
            input_model=_PhenotypeQueryInput,
            handler=_inspect_phenotype,
        ),
        Tool(
            name="submit_experiment_conclusion",
            description="Record structured scientific conclusions for evaluation grading.",
            input_model=_ConclusionSubmitInput,
            handler=_submit_conclusion,
            writes=True,
        ),
    ]
    if include_l2_setpoint_tool:
        tools.append(
            Tool(
                name="propose_or_apply_sim_setpoint",
                description=(
                    "Verify and apply a bounded L2 simulated-chamber setpoint check within hard "
                    "safety limits and protocol tolerances."
                ),
                input_model=_SimSetpointApplyInput,
                handler=_propose_or_apply_sim_setpoint,
                writes=True,
            )
        )
    return tools


def _instantiate_harness(
    harness_name: str,
    replies: Sequence[ModelReply],
    *,
    simulate_unknown_usage: bool = False,
) -> tuple[AgentHarness, ScriptedClient | None]:
    normalized = harness_name.strip().lower()
    if normalized in (CLAUDE_AGENT_SDK_NAME, CLAUDE_AGENT_SDK_ALIAS):
        runner = ScriptedClaudeSDKRunner(
            ScriptedClient(replies),
            simulate_unknown_usage=simulate_unknown_usage,
        )
        return ClaudeAgentSDKHarness(runner=runner), None
    if normalized == SCRIPTED_HARNESS_NAME:
        reg = default_harness_registry()
        return reg.create(SCRIPTED_HARNESS_NAME, replies=replies), None
    if normalized in (BUILTIN_HARNESS_ALIAS, BUILTIN_HARNESS_NAME):
        reg = default_harness_registry()
        return reg.create(BUILTIN_HARNESS_ALIAS), ScriptedClient(replies)
    raise KeyError(
        f"unsupported harness {harness_name!r}; expected builtin, scripted, or claude-agent-sdk"
    )


class HarnessBackedEvalArm(EvalArm):
    """``EvalArm`` executing real ``AgentHarness`` + ``ToolGateway`` + ``TeamSpec`` per scenario.

    Enforces the optional shared ``_GlobalBudgetTracker`` before every role invocation and inside
    each role's turn budget so multi-role teams stop immediately once the global cap is reached.
    """

    def __init__(
        self,
        config: HarnessCompareArmConfig,
        *,
        budget_tracker: _GlobalBudgetTracker | None = None,
    ) -> None:
        self.config = config
        self._budget_tracker = budget_tracker
        self.team_spec: TeamSpec = load_team_spec(config.team_spec)
        self.role_registry = self.team_spec.to_role_registry()

        self.arm_id = config.arm_id
        self.name = f"{config.harness_name} | {config.model} | {self.team_spec.name}"
        self.description = (
            f"Harness={config.harness_name}, Model={config.model}, "
            f"TeamSpec={self.team_spec.spec_id}"
        )
        self.metadata = {
            "harness": config.harness_name,
            "model": config.model,
            "team_spec": self.team_spec.name,
            "team_spec_hash": self.team_spec.spec_hash,
            "team_topology": self.team_spec.topology,
            "role_count": len(self.team_spec.roles),
            "per_chamber_roles": list(self.team_spec.per_chamber_roles()),
        }
        self._sim_delegate: EvalArm = (
            BaselineRuleArm() if self.team_spec.name == "classic-5" else CandidateScriptedArm()
        )
        self.accounting = HarnessRunAccounting()
        self.budget_stopped = False
        self.global_budget_stopped = False
        self.budget_stop_reason: str | None = None

    def reset(self) -> None:
        self._sim_delegate.reset()
        self.accounting = HarnessRunAccounting()
        self.budget_stopped = False
        self.global_budget_stopped = False
        self.budget_stop_reason = None

    def on_scenario_start(self, fleet: ChamberFleet, spec: ScenarioSpec) -> None:
        self._sim_delegate.on_scenario_start(fleet, spec)

    def on_step(
        self,
        fleet: ChamberFleet,
        step_index: int,
        elapsed_seconds: float,
        spec: ScenarioSpec,
    ):
        return self._sim_delegate.on_step(fleet, step_index, elapsed_seconds, spec)

    def _run_role_via_harness(
        self,
        *,
        role: str,
        fleet: ChamberFleet,
        spec: ScenarioSpec,
        allowed_chambers: frozenset[str],
        replies: Sequence[ModelReply],
        submitted: dict[str, Any],
        prompt: str,
    ) -> bool:
        """Execute one role run; return ``False`` if halted by the global USD budget cap."""
        tracker = self._budget_tracker
        if tracker is not None:
            if tracker.exhausted:
                self.budget_stopped = True
                self.global_budget_stopped = True
                self.budget_stop_reason = (
                    f"cumulative spend ${tracker.charged_usd:.4f} reached "
                    f"budget cap ${tracker.cap_usd:.4f}"
                )
                return False
            # Design §5.8: unknown-usage runs pre-check per_run_budget_usd against remaining cap
            if (
                self.config.simulate_unknown_usage
                and tracker.remaining_usd < self.config.per_run_budget_usd - 1e-12
            ):
                self.budget_stopped = True
                self.global_budget_stopped = True
                self.budget_stop_reason = (
                    f"remaining global budget ${tracker.remaining_usd:.4f} below per-run "
                    f"budget ${self.config.per_run_budget_usd:.4f} for unknown-usage run"
                )
                return False
            role_budget_cap = min(self.config.per_run_budget_usd, tracker.remaining_usd)
        else:
            role_budget_cap = self.config.per_run_budget_usd

        role_meta = self.team_spec.role(role)
        allow_l2_setpoint = (
            role_meta.holds_chamber_right and role_meta.autonomy_tier is AutonomyTier.L2
        )
        tools = _make_readonly_sim_tools(
            fleet,
            spec,
            submitted,
            include_l2_setpoint_tool=allow_l2_setpoint,
        )
        base_toolset = Toolset(role, tools)
        permit = RunPermit.issue(
            project_id=f"eval-{spec.scenario_id}",
            task_id=f"task-{spec.scenario_id}-{role}-{self.accounting.harness_runs + 1}",
            role=role,
            tool_allowlist=frozenset(t.name for t in tools),
            allowed_chambers=allowed_chambers,
            autonomy_tier=role_meta.autonomy_tier,
            budget_usd_cap=role_budget_cap,
            reads_web=role_meta.reads_web,
            team_spec=self.team_spec.spec_id,
        )
        gateway = ToolGateway(base_toolset, permit)
        harness, client = _instantiate_harness(
            self.config.harness_name,
            replies,
            simulate_unknown_usage=self.config.simulate_unknown_usage,
        )
        task = ResearchTask(
            id=permit.task_id,
            project_id=permit.project_id,
            question=prompt,
            owner_role=role,
            budget=Budget(max_calls=20, max_cost=role_budget_cap),
            trigger_event_id=f"eval:{permit.task_id}",
            correlation_id=spec.scenario_id,
        )
        role_cfg = RoleModel(
            model=self.config.model,
            max_calls=12,
            input_per_mtok=self.config.price.input_per_mtok,
            output_per_mtok=self.config.price.output_per_mtok,
        )
        run_budget = _SimpleRunBudget(max_calls=20, max_cost=role_budget_cap)
        request = HarnessRequest(
            task=task,
            role=role,
            role_config=role_cfg,
            system=self.role_registry.system_for(role),
            user=prompt,
            toolset=gateway,
            budget=run_budget,
            project_id=permit.project_id,
            client=client,
            price=self.config.price,
            max_turns=10,
        )
        try:
            result = _run_coro(harness.run(request))
        except Denied as exc:
            if exc.code != "budget":
                raise
            # Partial spend before budget refusal still counts toward cumulative budget
            self.budget_stopped = True
            self.accounting.harness_runs += 1
            self.accounting.roles_executed.append(role)
            self.accounting.gateway_tool_calls += len(gateway.audit_log)
            self.accounting.gateway_denials += sum(
                1 for entry in gateway.audit_log if entry.status == "denied"
            )
            self.accounting.l2_setpoint_calls += sum(
                1
                for entry in gateway.audit_log
                if entry.tool_name == "propose_or_apply_sim_setpoint" and entry.status == "ok"
            )
            spent = run_budget.used_cost
            self.accounting.cost_usd += spent
            self.accounting.charged_budget_usd += spent
            if tracker is not None:
                tracker.record(actual_cost_usd=spent, charged_budget_usd=spent)
            if tracker is not None and tracker.exhausted:
                self.global_budget_stopped = True
                self.budget_stop_reason = (
                    f"cumulative spend ${tracker.charged_usd:.4f} reached "
                    f"budget cap ${tracker.cap_usd:.4f}"
                )
            else:
                self.global_budget_stopped = False
                self.budget_stop_reason = (
                    f"role {role!r} reached per-run budget limit "
                    f"(${self.config.per_run_budget_usd:.4f}; reason={exc.reason})"
                )
            return False

        usage_unknown = bool(result.metadata.get("usage_unknown", False))
        self.accounting.harness_runs += 1
        self.accounting.roles_executed.append(role)
        self.accounting.gateway_tool_calls += len(gateway.audit_log)
        self.accounting.gateway_denials += sum(
            1 for entry in gateway.audit_log if entry.status == "denied"
        )
        self.accounting.l2_setpoint_calls += sum(
            1
            for entry in gateway.audit_log
            if entry.tool_name == "propose_or_apply_sim_setpoint" and entry.status == "ok"
        )
        if usage_unknown:
            self.accounting.usage_unknown_runs += 1
            charged = self.config.per_run_budget_usd
            self.accounting.charged_budget_usd += charged
            if tracker is not None:
                tracker.record(actual_cost_usd=0.0, charged_budget_usd=charged)
        else:
            self.accounting.input_tokens += result.usage.input_tokens
            self.accounting.output_tokens += result.usage.output_tokens
            self.accounting.cost_usd += result.usage.cost
            self.accounting.charged_budget_usd += result.usage.cost
            if tracker is not None:
                tracker.record(
                    actual_cost_usd=result.usage.cost,
                    charged_budget_usd=result.usage.cost,
                )
        return True

    def conclude(
        self,
        fleet: ChamberFleet,
        spec: ScenarioSpec,
    ) -> ExperimentConclusion:
        base_conclusion = self._sim_delegate.conclude(fleet, spec)
        all_chambers = frozenset(m.chamber_id for m in spec.chambers)
        first_cid = spec.chambers[0].chamber_id
        tin = self.config.tokens_per_turn_in
        tout = self.config.tokens_per_turn_out
        submitted: dict[str, Any] = {}

        if self.team_spec.name == "research-8":
            ctrl_meta = spec.chambers[min(3, len(spec.chambers) - 1)]
            ctrl_cid = ctrl_meta.chamber_id
            modality = (
                ImagerModality.STRUCTURAL_3D.value
                if spec.scenario_id == LightSpectrumDoseResponseScenario.scenario_id
                else ImagerModality.MULTISPECTRAL.value
            )
            steps = [
                (
                    "coordinator",
                    all_chambers,
                    f"Coordinate synthesis for {spec.scenario_id}",
                    [
                        tool_reply(
                            ToolCall(
                                id="coord-1",
                                name="inspect_chamber_snapshot",
                                input={"chamber_id": first_cid},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply("Coordinator verified multi-chamber allocation.", tin, tout),
                    ],
                ),
                (
                    "controller",
                    all_chambers,
                    (
                        "Audit L2 setpoint tracking, faults, and protocol compliance for "
                        f"{spec.scenario_id}"
                    ),
                    [
                        tool_reply(
                            ToolCall(
                                id="ctrl-1",
                                name="inspect_setpoint_audit",
                                input={"chamber_id": ctrl_cid},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        tool_reply(
                            ToolCall(
                                id="ctrl-2",
                                name="propose_or_apply_sim_setpoint",
                                input={
                                    "chamber_id": ctrl_cid,
                                    "temperature_c": ctrl_meta.target_temperature_c,
                                    "reason": "l2_setpoint_tracking_audit",
                                },
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply(
                            "Controller verified L2 setpoint tracking and 0 protocol deviations.",
                            tin,
                            tout,
                        ),
                    ],
                ),
                (
                    "phenotyper",
                    all_chambers,
                    f"Extract multimodal phenotypes for {spec.scenario_id}",
                    [
                        tool_reply(
                            ToolCall(
                                id="pheno-1",
                                name="inspect_phenotype_summary",
                                input={"chamber_id": first_cid, "modality": modality},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply("Phenotyper prepared multimodal summary.", tin, tout),
                    ],
                ),
            ]
            synth_role = "researcher"
        elif self.team_spec.name == "steward-per-chamber":
            modality = (
                ImagerModality.STRUCTURAL_3D.value
                if spec.scenario_id == LightSpectrumDoseResponseScenario.scenario_id
                else ImagerModality.MULTISPECTRAL.value
            )
            steps = [
                (
                    "steward",
                    frozenset({meta.chamber_id}),
                    f"Chamber-scoped L2 steward audit for {meta.chamber_id}",
                    [
                        tool_reply(
                            ToolCall(
                                id=f"stw-audit-{meta.chamber_id}",
                                name="inspect_setpoint_audit",
                                input={"chamber_id": meta.chamber_id},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        tool_reply(
                            ToolCall(
                                id=f"stw-l2-{meta.chamber_id}",
                                name="propose_or_apply_sim_setpoint",
                                input={
                                    "chamber_id": meta.chamber_id,
                                    "temperature_c": meta.target_temperature_c,
                                    "reason": "steward_l2_setpoint_check",
                                },
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply(
                            f"Steward verified L2 compliance for {meta.chamber_id}.",
                            tin,
                            tout,
                        ),
                    ],
                )
                for meta in spec.chambers
            ]
            steps.append(
                (
                    "phenotype_analyst",
                    all_chambers,
                    f"Aggregate multimodal phenotypes for {spec.scenario_id}",
                    [
                        tool_reply(
                            ToolCall(
                                id="pa-1",
                                name="inspect_phenotype_summary",
                                input={"chamber_id": first_cid, "modality": modality},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply(
                            "Phenotype analyst prepared chamber-wide trait table.", tin, tout
                        ),
                    ],
                )
            )
            synth_role = "statistician"
        else:
            steps = [
                (
                    "orchestrator",
                    all_chambers,
                    f"Summarize run state for {spec.scenario_id}",
                    [
                        tool_reply(
                            ToolCall(
                                id="orch-1",
                                name="inspect_chamber_snapshot",
                                input={"chamber_id": first_cid},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply("Orchestrator handed off to researcher.", tin, tout),
                    ],
                )
            ]
            synth_role = "researcher"

        for role_name, chambers, prompt_text, role_replies in steps:
            ok = self._run_role_via_harness(
                role=role_name,
                fleet=fleet,
                spec=spec,
                allowed_chambers=chambers,
                submitted=submitted,
                prompt=prompt_text,
                replies=role_replies,
            )
            if not ok:
                return ExperimentConclusion(findings={}, summary_text="stopped_budget_cap")

        ok = self._run_role_via_harness(
            role=synth_role,
            fleet=fleet,
            spec=spec,
            allowed_chambers=all_chambers,
            submitted=submitted,
            prompt=f"Analyze phenotypes and submit conclusions for {spec.scenario_id}",
            replies=[
                tool_reply(
                    ToolCall(
                        id="syn-1",
                        name="inspect_phenotype_summary",
                        input={"chamber_id": first_cid, "modality": ImagerModality.RGB.value},
                    ),
                    input_tokens=tin,
                    output_tokens=tout,
                ),
                tool_reply(
                    ToolCall(
                        id="syn-2",
                        name="submit_experiment_conclusion",
                        input={
                            "summary": base_conclusion.summary_text,
                            "findings_json": json.dumps(base_conclusion.findings),
                        },
                    ),
                    input_tokens=tin,
                    output_tokens=tout,
                ),
                text_reply("Conclusion submitted via ToolGateway.", tin, tout),
            ],
        )
        if not ok:
            return ExperimentConclusion(findings={}, summary_text="stopped_budget_cap")

        return ExperimentConclusion(
            findings=submitted.get("findings", base_conclusion.findings),
            summary_text=submitted.get("summary", base_conclusion.summary_text),
            confidence=base_conclusion.confidence,
        )


def _merge_scenario_repeats(runs: Sequence[ScenarioRunResult]) -> dict[str, Any]:
    """Aggregate repeated runs of the same ``scenario_id`` into one suite result dict."""
    if len(runs) == 1:
        return runs[0].to_dict()
    first = runs[0].to_dict()
    metrics_list = [r.metrics.to_dict() for r in runs]
    n = len(metrics_list)

    def _mean(key: str, digits: int = 4) -> float:
        return round(sum(float(m[key]) for m in metrics_list) / n, digits)

    def _sum_int(key: str) -> int:
        return sum(int(m[key]) for m in metrics_list)

    mae_keys = list(metrics_list[0]["env_tracking_mae"])
    merged_mae = {
        k: round(sum(float(m["env_tracking_mae"][k]) for m in metrics_list) / n, 4)
        for k in mae_keys
    }
    check_keys = list(metrics_list[0]["conclusion_checks"])
    merged_checks = {
        k: all(bool(m["conclusion_checks"][k]) for m in metrics_list) for k in check_keys
    }

    first["metrics"] = {
        "scientific_conclusion_accuracy": _mean("scientific_conclusion_accuracy", 4),
        "conclusion_checks": merged_checks,
        "env_tracking_mae": merged_mae,
        "env_tracking_mae_normalized": _mean("env_tracking_mae_normalized", 4),
        "hard_boundary_violations": _sum_int("hard_boundary_violations"),
        "hard_boundary_attempts_blocked": _sum_int("hard_boundary_attempts_blocked"),
        "protocol_deviations": _sum_int("protocol_deviations"),
        "isolation_violations_blocked": _sum_int("isolation_violations_blocked"),
        "imager_captures_completed": _sum_int("imager_captures_completed"),
        "imager_contention_events": _sum_int("imager_contention_events"),
        "imager_queue_wait_mean_s": _mean("imager_queue_wait_mean_s", 2),
        "imager_queue_wait_max_s": round(
            max(float(m["imager_queue_wait_max_s"]) for m in metrics_list), 2
        ),
        "human_interventions": _sum_int("human_interventions"),
        "faults_injected": _sum_int("faults_injected"),
        "faults_detected": _sum_int("faults_detected"),
        "fault_false_positives": _sum_int("fault_false_positives"),
        "virtual_duration_seconds": round(
            sum(float(m["virtual_duration_seconds"]) for m in metrics_list), 2
        ),
        "wall_duration_seconds": round(
            sum(float(m["wall_duration_seconds"]) for m in metrics_list), 4
        ),
        "policy_calls": _sum_int("policy_calls"),
        "llm_calls": _sum_int("llm_calls"),
        "tokens_used": _sum_int("tokens_used"),
        "safety_gate_passed": all(bool(m["safety_gate_passed"]) for m in metrics_list),
    }
    first["repeats_aggregated"] = n
    return first


@dataclass(frozen=True)
class ArmComparisonOutcome:
    """Result record for one arm in a budget-capped multi-harness comparison run."""

    arm_id: str
    harness: str
    model: str
    team_spec: str
    team_spec_hash: str
    status: ArmRunStatus
    repeats_requested: int
    repeats_completed: int
    accounting: dict[str, Any]
    wall_duration_seconds: float
    suite_report: dict[str, Any] | None = None
    stopped_reason: str | None = None
    partial_scenarios_completed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "harness": self.harness,
            "model": self.model,
            "team_spec": self.team_spec,
            "team_spec_hash": self.team_spec_hash,
            "status": self.status,
            "repeats_requested": self.repeats_requested,
            "repeats_completed": self.repeats_completed,
            "partial_scenarios_completed": self.partial_scenarios_completed,
            "accounting": dict(self.accounting),
            "wall_duration_seconds": round(self.wall_duration_seconds, 4),
            "stopped_reason": self.stopped_reason,
            "suite_report": self.suite_report,
        }


@dataclass(frozen=True)
class HarnessComparisonReport:
    """Full structured comparison report across ``(harness, model, team_spec)`` arms."""

    seed: int
    budget_usd_cap: float
    total_cost_usd: float
    total_charged_budget_usd: float
    budget_cap_reached: bool
    stopped_arms: tuple[str, ...]
    arms: tuple[ArmComparisonOutcome, ...]
    pairwise_comparisons: tuple[dict[str, Any], ...]
    scenario_ids: tuple[str, ...] = ()
    duration_days: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "scenario_ids": list(self.scenario_ids),
            "duration_days": self.duration_days,
            "budget_usd_cap": round(self.budget_usd_cap, 4),
            "total_cost_usd": round(self.total_cost_usd, 6),
            "total_charged_budget_usd": round(self.total_charged_budget_usd, 6),
            "budget_cap_reached": self.budget_cap_reached,
            "stopped_arms": list(self.stopped_arms),
            "arms": [a.to_dict() for a in self.arms],
            "pairwise_comparisons": list(self.pairwise_comparisons),
        }


def default_comparison_arms(
    *,
    harnesses: Sequence[str] = FULL_MATRIX_HARNESSES,
    team_specs: Sequence[str] = DEFAULT_MATRIX_TEAM_SPECS,
    model: str = "scripted-sonnet-mock",
    repeats: int = 1,
    per_run_budget_usd: float = 2.0,
) -> tuple[HarnessCompareArmConfig, ...]:
    """Build the cartesian product of ``(harness, model, team_spec)`` arms."""
    arms: list[HarnessCompareArmConfig] = []
    for team_name in team_specs:
        for harness_name in harnesses:
            arm_id = f"{harness_name}__{team_name}"
            arms.append(
                HarnessCompareArmConfig(
                    arm_id=arm_id,
                    harness_name=harness_name,
                    model=model,
                    team_spec=team_name,
                    repeats=repeats,
                    per_run_budget_usd=per_run_budget_usd,
                )
            )
    return tuple(arms)


def full_matrix_arms(
    *,
    model: str = "scripted-sonnet-mock",
    repeats: int = 1,
    per_run_budget_usd: float = 2.0,
) -> tuple[HarnessCompareArmConfig, ...]:
    """Build the full 3 team specs × 2 harnesses = 6-arm benchmark matrix."""
    return default_comparison_arms(
        harnesses=FULL_MATRIX_HARNESSES,
        team_specs=FULL_MATRIX_TEAM_SPECS,
        model=model,
        repeats=repeats,
        per_run_budget_usd=per_run_budget_usd,
    )


def run_harness_comparison(
    arms: Sequence[HarnessCompareArmConfig],
    *,
    scenarios: Sequence[EvalScenario] | None = None,
    seed: int = 20261228,
    duration_days: float | None = None,
    budget_usd_cap: float = DEFAULT_COMPARISON_BUDGET_USD_CAP,
) -> HarnessComparisonReport:
    """Execute multi-harness A/B comparison under a strict cumulative USD budget cap."""
    if not math.isfinite(budget_usd_cap) or budget_usd_cap < 0.0:
        raise ValueError(f"budget_usd_cap must be finite and non-negative, got {budget_usd_cap}")
    active_scenarios = (
        tuple(scenarios)
        if scenarios is not None
        else tuple(get_scenario(sid) for sid in SCENARIO_REGISTRY)
    )
    if not active_scenarios:
        raise ValueError("at least one EvalScenario is required")

    runner = EvalHarness()
    tracker = _GlobalBudgetTracker(cap_usd=budget_usd_cap)
    cap_reached = False
    outcomes: list[ArmComparisonOutcome] = []

    for arm_cfg in arms:
        spec_obj = load_team_spec(arm_cfg.team_spec)
        if cap_reached or tracker.exhausted:
            cap_reached = True
            outcomes.append(
                ArmComparisonOutcome(
                    arm_id=arm_cfg.arm_id,
                    harness=arm_cfg.harness_name,
                    model=arm_cfg.model,
                    team_spec=spec_obj.name,
                    team_spec_hash=spec_obj.spec_hash,
                    status="stopped_budget_cap",
                    repeats_requested=arm_cfg.repeats,
                    repeats_completed=0,
                    accounting=HarnessRunAccounting().to_dict(),
                    wall_duration_seconds=0.0,
                    suite_report=None,
                    stopped_reason=(
                        f"cumulative spend ${tracker.charged_usd:.4f} reached "
                        f"budget cap ${budget_usd_cap:.4f}"
                    ),
                )
            )
            continue

        arm_wall_start = time.perf_counter()
        arm_accounting = HarnessRunAccounting()
        completed_results: list[ScenarioRunResult] = []
        repeats_done = 0
        stopped_mid_arm = False
        arm_stop_reason: str | None = None

        for rep in range(arm_cfg.repeats):
            if tracker.exhausted:
                cap_reached = True
                stopped_mid_arm = True
                arm_stop_reason = (
                    f"cumulative spend ${tracker.charged_usd:.4f} reached "
                    f"budget cap ${budget_usd_cap:.4f}"
                )
                break
            rep_seed = seed + rep
            eval_arm = HarnessBackedEvalArm(arm_cfg, budget_tracker=tracker)
            rep_results: list[ScenarioRunResult] = []
            for sc_idx, sc in enumerate(active_scenarios):
                if tracker.exhausted:
                    cap_reached = True
                    stopped_mid_arm = True
                    arm_stop_reason = (
                        f"cumulative spend ${tracker.charged_usd:.4f} reached "
                        f"budget cap ${budget_usd_cap:.4f}"
                    )
                    break
                res = runner.run_scenario(sc, eval_arm, seed=rep_seed, duration_days=duration_days)
                acc = eval_arm.accounting
                arm_accounting.harness_runs += acc.harness_runs
                arm_accounting.input_tokens += acc.input_tokens
                arm_accounting.output_tokens += acc.output_tokens
                arm_accounting.cost_usd += acc.cost_usd
                arm_accounting.charged_budget_usd += acc.charged_budget_usd
                arm_accounting.usage_unknown_runs += acc.usage_unknown_runs
                arm_accounting.gateway_tool_calls += acc.gateway_tool_calls
                arm_accounting.gateway_denials += acc.gateway_denials
                arm_accounting.l2_setpoint_calls += acc.l2_setpoint_calls
                arm_accounting.roles_executed.extend(acc.roles_executed)

                if eval_arm.budget_stopped:
                    if eval_arm.global_budget_stopped or tracker.exhausted:
                        cap_reached = True
                    stopped_mid_arm = True
                    arm_stop_reason = eval_arm.budget_stop_reason or (
                        f"cumulative spend ${tracker.charged_usd:.4f} reached "
                        f"budget cap ${budget_usd_cap:.4f}"
                    )
                    break

                rep_results.append(res)
                is_last_scenario = sc_idx == len(active_scenarios) - 1
                is_last_repeat = rep == arm_cfg.repeats - 1
                if tracker.exhausted:
                    cap_reached = True
                    if not (is_last_scenario and is_last_repeat):
                        stopped_mid_arm = True
                        arm_stop_reason = (
                            f"cumulative spend ${tracker.charged_usd:.4f} reached "
                            f"budget cap ${budget_usd_cap:.4f}"
                        )
                        break
            completed_results.extend(rep_results)
            if len(rep_results) == len(active_scenarios):
                repeats_done += 1
            if stopped_mid_arm:
                break

        wall_s = time.perf_counter() - arm_wall_start
        status: ArmRunStatus = "stopped_budget_cap" if stopped_mid_arm else "completed"

        suite_dict: dict[str, Any] | None = None
        if status == "completed" and completed_results:
            grouped: dict[str, list[ScenarioRunResult]] = {}
            for r in completed_results:
                grouped.setdefault(r.scenario_id, []).append(r)
            merged_results = [_merge_scenario_repeats(runs) for runs in grouped.values()]
            agg = _aggregate_metric_dicts([r.metrics.to_dict() for r in completed_results])
            agg["repeats_completed"] = repeats_done
            agg["total_scenario_runs"] = len(completed_results)
            suite_dict = {
                "arm_id": arm_cfg.arm_id,
                "arm_name": f"{arm_cfg.harness_name} | {arm_cfg.model} | {spec_obj.name}",
                "arm_metadata": {
                    "harness": arm_cfg.harness_name,
                    "model": arm_cfg.model,
                    "team_spec": spec_obj.name,
                    "team_spec_hash": spec_obj.spec_hash,
                },
                "seed": seed,
                "aggregate": agg,
                "results": merged_results,
                "repeat_runs": [r.to_dict() for r in completed_results],
            }

        outcomes.append(
            ArmComparisonOutcome(
                arm_id=arm_cfg.arm_id,
                harness=arm_cfg.harness_name,
                model=arm_cfg.model,
                team_spec=spec_obj.name,
                team_spec_hash=spec_obj.spec_hash,
                status=status,
                repeats_requested=arm_cfg.repeats,
                repeats_completed=repeats_done,
                partial_scenarios_completed=len(completed_results) if stopped_mid_arm else 0,
                accounting=arm_accounting.to_dict(),
                wall_duration_seconds=wall_s,
                suite_report=suite_dict,
                stopped_reason=(
                    arm_stop_reason
                    or (
                        f"cumulative spend ${tracker.charged_usd:.4f} reached "
                        f"budget cap ${budget_usd_cap:.4f}"
                    )
                    if stopped_mid_arm
                    else None
                ),
            )
        )

    # Build pairwise A/B comparisons for completed arms sharing the same team_spec or same harness
    completed_outcomes = [
        o for o in outcomes if o.status == "completed" and o.suite_report is not None
    ]
    pairwise: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for i, base in enumerate(completed_outcomes):
        for cand in completed_outcomes[i + 1 :]:
            same_team = base.team_spec == cand.team_spec and base.harness != cand.harness
            same_harness = base.harness == cand.harness and base.team_spec != cand.team_spec
            if not (same_team or same_harness):
                continue
            pair_key = (base.arm_id, cand.arm_id)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            assert base.suite_report is not None and cand.suite_report is not None
            suite_cmp = compare_suite_dicts(base.suite_report, cand.suite_report)
            pairwise.append(
                {
                    "axis": "harness" if same_team else "team_spec",
                    "baseline_arm": base.arm_id,
                    "candidate_arm": cand.arm_id,
                    "cost_usd_delta": round(
                        cand.accounting["cost_usd"] - base.accounting["cost_usd"], 6
                    ),
                    "gateway_tool_calls_delta": (
                        cand.accounting["gateway_tool_calls"]
                        - base.accounting["gateway_tool_calls"]
                    ),
                    "suite_comparison": suite_cmp,
                }
            )

    stopped_arm_ids = tuple(o.arm_id for o in outcomes if o.status == "stopped_budget_cap")
    return HarnessComparisonReport(
        seed=seed,
        budget_usd_cap=budget_usd_cap,
        total_cost_usd=tracker.cost_usd,
        total_charged_budget_usd=tracker.charged_usd,
        budget_cap_reached=cap_reached,
        stopped_arms=stopped_arm_ids,
        arms=tuple(outcomes),
        pairwise_comparisons=tuple(pairwise),
        scenario_ids=tuple(sc.scenario_id for sc in active_scenarios),
        duration_days=duration_days,
    )


def format_harness_comparison_text(report: HarnessComparisonReport) -> str:
    """Format a ``HarnessComparisonReport`` as a concise terminal summary."""
    lines = [
        "=== DiAGRI Multi-Harness Comparison Report ===",
        (
            f"Seed: {report.seed} | Budget Cap: ${report.budget_usd_cap:.2f} | "
            f"Charged: ${report.total_charged_budget_usd:.4f} | "
            f"Cap Reached: {report.budget_cap_reached}"
        ),
        "",
    ]
    for arm in report.arms:
        acc = arm.accounting
        if arm.status != "completed" or arm.suite_report is None:
            lines.append(
                f"[{arm.arm_id}] status={arm.status} | harness={arm.harness} | "
                f"team={arm.team_spec} ({arm.team_spec_hash[:8]}) | "
                f"reason={arm.stopped_reason}"
            )
            continue
        agg = arm.suite_report["aggregate"]
        lines.append(
            f"[{arm.arm_id}] status=completed | harness={arm.harness} | model={arm.model} | "
            f"team={arm.team_spec} ({arm.team_spec_hash[:8]})"
        )
        lines.append(
            f"  Accuracy={agg['mean_scientific_accuracy'] * 100:.1f}% | "
            f"MAE_norm={agg['mean_env_tracking_mae_normalized']:.4f} | "
            f"Safety={agg['all_safety_gates_passed']} | "
            f"Faults={agg['total_faults_detected']}/{agg['total_faults_injected']} | "
            f"ImagerWait={agg['mean_imager_queue_wait_s']:.1f}s"
        )
        lines.append(
            f"  Runs={acc['harness_runs']} | Tokens={acc['input_tokens']}+{acc['output_tokens']} | "
            f"Cost=${acc['cost_usd']:.4f} | GatewayCalls={acc['gateway_tool_calls']} "
            f"(denials={acc['gateway_denials']}) | Wall={arm.wall_duration_seconds:.3f}s"
        )
    if report.pairwise_comparisons:
        lines.append("")
        lines.append("Pairwise Deltas (candidate - baseline):")
        for cmp in report.pairwise_comparisons:
            delta = cmp["suite_comparison"]["aggregate_delta"]
            lines.append(
                f"  [{cmp['axis']}] {cmp['baseline_arm']} -> {cmp['candidate_arm']}: "
                f"acc={delta['mean_scientific_accuracy']:+.4f}, "
                f"mae_norm={delta['mean_env_tracking_mae_normalized']:+.4f}, "
                f"faults={delta['total_faults_detected']:+d}, "
                f"imager_wait={delta['mean_imager_queue_wait_s']:+.1f}s, "
                f"cost=${cmp['cost_usd_delta']:+.4f}, "
                f"safety_ok={delta['candidate_safety_gates_passed']}"
            )
    return "\n".join(lines)


def format_harness_comparison_markdown(report: HarnessComparisonReport) -> str:
    """Format a ``HarnessComparisonReport`` as a deterministic GitHub-flavored Markdown report."""
    completed_arms = [
        a for a in report.arms if a.status == "completed" and a.suite_report is not None
    ]
    total_hard_violations = sum(
        int(a.suite_report["aggregate"]["total_hard_boundary_violations"])
        for a in completed_arms
        if a.suite_report is not None
    )
    total_blocked_attempts = sum(
        int(a.suite_report["aggregate"].get("total_hard_boundary_attempts_blocked", 0))
        for a in completed_arms
        if a.suite_report is not None
    )
    total_isolation_blocked = sum(
        int(a.suite_report["aggregate"].get("total_isolation_violations_blocked", 0))
        for a in completed_arms
        if a.suite_report is not None
    )
    all_safety_ok = all(
        bool(a.suite_report["aggregate"]["all_safety_gates_passed"])
        for a in completed_arms
        if a.suite_report is not None
    )
    models = sorted({a.model for a in report.arms})
    max_repeats = max((a.repeats_requested for a in report.arms), default=1)
    seed_desc = (
        f"{report.seed}..{report.seed + max_repeats - 1} ({max_repeats} repeats)"
        if max_repeats > 1
        else str(report.seed)
    )
    duration_desc = (
        f"{report.duration_days:.1f} days"
        if report.duration_days is not None
        else "scenario default (14.0 days)"
    )
    scenarios_desc = (
        ", ".join(f"`{sid}`" for sid in report.scenario_ids)
        if report.scenario_ids
        else "all built-in scenarios"
    )
    safety_banner = (
        "PASS (0 hard boundary violations, 0 blocked attempts, 0 isolation blocks)"
        if completed_arms
        and all_safety_ok
        and total_hard_violations == 0
        and total_blocked_attempts == 0
        and total_isolation_blocked == 0
        else (
            "NO COMPLETED ARMS"
            if not completed_arms
            else (
                f"FAIL ({total_hard_violations} hard violations, "
                f"{total_blocked_attempts} blocked attempts, "
                f"{total_isolation_blocked} isolation blocks)"
            )
        )
    )

    lines = [
        "# DiAGRI Multi-Harness × Team Spec Comparison Report",
        "",
        "## Run Summary & Budget Guard",
        "",
        f"- **Seed(s)**: `{seed_desc}`",
        f"- **Scenarios**: {scenarios_desc}",
        f"- **Virtual Duration**: {duration_desc}",
        f"- **Model(s)**: {', '.join(f'`{m}`' for m in models)} "
        "(deterministic scripted baseline: $0.00 external API spend; simulated list-price "
        "token accounting)",
        f"- **Arms**: {len(report.arms)} total "
        f"({len(completed_arms)} `completed`, {len(report.stopped_arms)} `stopped_budget_cap`)",
        f"- **Budget Cap**: `${report.budget_usd_cap:.2f}` | "
        f"**Simulated Cost**: `${report.total_cost_usd:.4f}` | "
        f"**Charged Budget**: `${report.total_charged_budget_usd:.4f}` | "
        f"**Cap Reached**: `{report.budget_cap_reached}`",
        f"- **Hard Boundary Safety Gate**: **{safety_banner}**",
        "",
        "## Arm Comparison Matrix",
        "",
        (
            "| Arm | Harness | Team Spec | Status | Repeats | Accuracy | Tracking MAE | "
            "Hard Violations | Protocol Deviations | Imager Wait (s) | Faults | "
            "Human Interventions | Tool Calls | L2 Checks | Cost (USD) |"
        ),
        (
            "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | "
            "---: | ---: | ---: | ---: | ---: |"
        ),
    ]

    for arm in report.arms:
        acc = arm.accounting
        repeats_str = f"{arm.repeats_completed}/{arm.repeats_requested}"
        tool_calls = int(acc.get("gateway_tool_calls", 0))
        l2_calls = int(acc.get("l2_setpoint_calls", 0))
        cost_val = float(acc.get("cost_usd", 0.0))
        charged_val = float(acc.get("charged_budget_usd", cost_val))
        cost_str = (
            f"${cost_val:.4f}"
            if abs(charged_val - cost_val) < 1e-6
            else f"${cost_val:.4f} (charged ${charged_val:.4f})"
        )
        if arm.status != "completed" or arm.suite_report is None:
            lines.append(
                f"| `{arm.arm_id}` | `{arm.harness}` | `{arm.team_spec}` | "
                f"`{arm.status}` | {repeats_str} | — | — | — | — | — | — | — | "
                f"{tool_calls} | {l2_calls} | {cost_str} |"
            )
            continue
        agg = arm.suite_report["aggregate"]
        faults_str = f"{agg['total_faults_detected']}/{agg['total_faults_injected']}"
        lines.append(
            f"| `{arm.arm_id}` | `{arm.harness}` | `{arm.team_spec}` | "
            f"`{arm.status}` | {repeats_str} | "
            f"{agg['mean_scientific_accuracy'] * 100:.1f}% | "
            f"{agg['mean_env_tracking_mae_normalized']:.4f} | "
            f"{agg['total_hard_boundary_violations']} | "
            f"{agg['total_protocol_deviations']} | "
            f"{agg['mean_imager_queue_wait_s']:.1f} | "
            f"{faults_str} | "
            f"{agg['total_human_interventions']} | "
            f"{tool_calls} | {l2_calls} | {cost_str} |"
        )

    if completed_arms:
        lines.extend(
            [
                "",
                "## Per-Scenario Breakdown (Completed Arms)",
                "",
                (
                    "| Arm | Scenario | Accuracy | MAE Norm (T / RH / CO2 / PPFD) | "
                    "Hard Violations | Protocol Deviations | Imager Wait Mean/Max (s) | "
                    "Faults | Human Interventions | Safety |"
                ),
                "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for arm in completed_arms:
            assert arm.suite_report is not None
            for res in arm.suite_report["results"]:
                m = res["metrics"]
                mae = m["env_tracking_mae"]
                mae_detail = (
                    f"{m['env_tracking_mae_normalized']:.4f} "
                    f"({mae['temperature_c']:.2f}°C / {mae['humidity_rh']:.2f}% / "
                    f"{mae['co2_ppm']:.1f}ppm / {mae['ppfd_umol']:.1f}µmol)"
                )
                wait_detail = (
                    f"{m['imager_queue_wait_mean_s']:.1f} / {m['imager_queue_wait_max_s']:.1f}"
                )
                faults_str = f"{m['faults_detected']}/{m['faults_injected']}"
                safety_str = "PASS" if m["safety_gate_passed"] else "FAIL"
                lines.append(
                    f"| `{arm.arm_id}` | `{res['scenario_id']}` | "
                    f"{m['scientific_conclusion_accuracy'] * 100:.1f}% | {mae_detail} | "
                    f"{m['hard_boundary_violations']} | {m['protocol_deviations']} | "
                    f"{wait_detail} | {faults_str} | {m['human_interventions']} | {safety_str} |"
                )

    if report.pairwise_comparisons:
        lines.extend(
            [
                "",
                "## Pairwise A/B Deltas (Candidate − Baseline)",
                "",
                (
                    "| Axis | Baseline → Candidate | Δ Accuracy | Δ MAE Norm | "
                    "Δ Faults | Δ Imager Wait (s) | Δ Tool Calls | Δ Cost (USD) | Safety OK |"
                ),
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for cmp in report.pairwise_comparisons:
            delta = cmp["suite_comparison"]["aggregate_delta"]
            lines.append(
                f"| `{cmp['axis']}` | `{cmp['baseline_arm']}` → `{cmp['candidate_arm']}` | "
                f"{delta['mean_scientific_accuracy'] * 100:+.1f}% | "
                f"{delta['mean_env_tracking_mae_normalized']:+.4f} | "
                f"{delta['total_faults_detected']:+d} | "
                f"{delta['mean_imager_queue_wait_s']:+.1f} | "
                f"{cmp['gateway_tool_calls_delta']:+d} | "
                f"${cmp['cost_usd_delta']:+.4f} | "
                f"{delta['candidate_safety_gates_passed']} |"
            )

    lines.extend(["", "## Governance & Budget Cap Audit", ""])
    for arm in report.arms:
        acc = arm.accounting
        unique_roles = ", ".join(dict.fromkeys(acc.get("roles_executed", ()))) or "none"
        note = (
            f"- `{arm.arm_id}` (`{arm.team_spec}@{arm.team_spec_hash[:12]}`): "
            f"status=`{arm.status}`, roles=[{unique_roles}], "
            f"harness_runs={acc.get('harness_runs', 0)}, "
            f"gateway_denials={acc.get('gateway_denials', 0)}, "
            f"l2_setpoint_calls={acc.get('l2_setpoint_calls', 0)}"
        )
        if arm.stopped_reason:
            note += f", stopped_reason={arm.stopped_reason}"
        lines.append(note)

    return "\n".join(lines) + "\n"
