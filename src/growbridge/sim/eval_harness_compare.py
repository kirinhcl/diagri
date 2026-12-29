"""Multi-harness A/B comparison evaluator with cumulative USD budget cap (PR #246 §5.8).

Connects DiAGRI's 6-chamber fast-forward evaluation harness (``eval_harness.py``) with
``AgentHarness`` (``builtin``, ``scripted``, ``claude-agent-sdk``), ``ToolGateway`` (in-process
and ephemeral loopback MCP), and declarative TOML ``TeamSpec`` definitions (``classic-5``,
``research-8``, ``steward-per-chamber``).

Enforces a hard cumulative budget cap across all arms and repeats (default ``$20.0`` USD):
- When the cap is reached, execution stops immediately and remaining arms are marked
  ``stopped_budget_cap`` (neither failed nor zero-scored).
- Runs with unknown token usage (``usage_unknown=True``) are conservatively charged
  ``per_run_budget_usd`` so the cap fails safe and never overspends silently.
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
from growbridge.agents.tool_gateway import RunPermit, ToolGateway
from growbridge.agents.tools import Tool, Toolset
from growbridge.archive.models import Budget, ResearchTask
from growbridge.config import RoleModel
from growbridge.sim.eval_harness import (
    SCENARIO_REGISTRY,
    BaselineRuleArm,
    CandidateScriptedArm,
    EvalArm,
    EvalHarness,
    EvalScenario,
    EvalSuiteReport,
    ExperimentConclusion,
    LightSpectrumDoseResponseScenario,
    ScenarioRunResult,
    ScenarioSpec,
    _aggregate_metric_dicts,
    compare_suite_dicts,
    get_scenario,
)
from growbridge.sim.fleet import ActorContext, ActorRole, ChamberFleet
from growbridge.sim.llm import ScriptedClient, text_reply, tool_reply
from growbridge.sim.phenotyping import ImagerModality

DEFAULT_COMPARISON_BUDGET_USD_CAP = 20.0
# Sonnet-tier list pricing used for scripted mock accounting (PR #246 §5.8).
SONNET_TIER_PRICE = TokenPrice.from_stated(input_per_mtok=3.0, output_per_mtok=15.0)
ArmRunStatus = Literal["completed", "stopped_budget_cap"]


class _ChamberQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str


class _PhenotypeQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str
    modality: str = "rgb"


class _ConclusionSubmitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str
    findings_json: str


class _SimpleRunBudget:
    """In-memory per-run call/cost budget compatible with ``AgentHarness``."""

    def __init__(self, max_calls: int = 100, max_cost: float = 100.0) -> None:
        self.max_calls = max_calls
        self.max_cost = max_cost
        self.used_calls = 0
        self.used_cost = 0.0

    def reserve(self, _project_id: str, calls: int = 1) -> None:
        if self.used_calls + calls > self.max_calls:
            from growbridge.ports import Denied

            raise Denied("budget", "eval run call budget exhausted")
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
            "roles_executed": list(self.roles_executed),
        }


def _run_coro(coro: Any) -> Any:
    """Run an async coroutine from synchronous ``EvalArm`` hooks safely."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # If already inside an event loop, execute on a dedicated thread's loop
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _make_readonly_sim_tools(
    fleet: ChamberFleet,
    spec: ScenarioSpec,
    submitted: dict[str, Any],
) -> list[Tool]:
    """Build strictly read-only simulation observation + synthesis tools (zero CONTROL_TOOLS)."""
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

    return [
        Tool(
            name="inspect_chamber_snapshot",
            description="Read latest telemetry snapshot for an authorized chamber.",
            input_model=_ChamberQueryInput,
            handler=_inspect_chamber,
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

    Combines 6-chamber simulation ticks with real harness-driven role turns (in-process for
    ``builtin``/``scripted``, ephemeral ``127.0.0.1`` loopback MCP for ``claude-agent-sdk``)
    so token usage, USD cost, gateway audit entries, and team topology differences are measured
    end-to-end without external API keys.
    """

    def __init__(self, config: HarnessCompareArmConfig) -> None:
        self.config = config
        self.team_spec: TeamSpec = load_team_spec(config.team_spec)
        # Validate RoleRegistry projection upfront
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
        # Classic-5 uses baseline policy heuristics; specialized-8 / steward-per-chamber use
        # staggered specialist control & multimodal phenotyping (reflecting topology differences).
        self._sim_delegate: EvalArm = (
            BaselineRuleArm() if self.team_spec.name == "classic-5" else CandidateScriptedArm()
        )
        self.accounting = HarnessRunAccounting()

    def reset(self) -> None:
        self._sim_delegate.reset()
        self.accounting = HarnessRunAccounting()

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
    ) -> None:
        tools = _make_readonly_sim_tools(fleet, spec, submitted)
        base_toolset = Toolset(role, tools)
        role_meta = self.team_spec.role(role)
        permit = RunPermit.issue(
            project_id=f"eval-{spec.scenario_id}",
            task_id=f"task-{spec.scenario_id}-{role}-{self.accounting.harness_runs + 1}",
            role=role,
            tool_allowlist=frozenset(t.name for t in tools),
            allowed_chambers=allowed_chambers,
            autonomy_tier=role_meta.autonomy_tier,
            budget_usd_cap=self.config.per_run_budget_usd,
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
            budget=Budget(max_calls=20, max_cost=self.config.per_run_budget_usd),
            trigger_event_id=f"eval:{permit.task_id}",
            correlation_id=spec.scenario_id,
        )
        role_cfg = RoleModel(
            model=self.config.model,
            max_calls=12,
            input_per_mtok=self.config.price.input_per_mtok,
            output_per_mtok=self.config.price.output_per_mtok,
        )
        request = HarnessRequest(
            task=task,
            role=role,
            role_config=role_cfg,
            system=self.role_registry.system_for(role),
            user=prompt,
            toolset=gateway,
            budget=_SimpleRunBudget(max_calls=20, max_cost=self.config.per_run_budget_usd),
            project_id=permit.project_id,
            client=client,
            price=self.config.price,
            max_turns=10,
        )
        result = _run_coro(harness.run(request))

        usage_unknown = bool(result.metadata.get("usage_unknown", False))
        self.accounting.harness_runs += 1
        self.accounting.roles_executed.append(role)
        self.accounting.gateway_tool_calls += len(gateway.audit_log)
        self.accounting.gateway_denials += sum(
            1 for entry in gateway.audit_log if entry.status == "denied"
        )
        if usage_unknown:
            self.accounting.usage_unknown_runs += 1
            # Design §5.8: unknown usage counts as per-run budget cap (fail safe, never zero)
            self.accounting.charged_budget_usd += self.config.per_run_budget_usd
        else:
            self.accounting.input_tokens += result.usage.input_tokens
            self.accounting.output_tokens += result.usage.output_tokens
            self.accounting.cost_usd += result.usage.cost
            self.accounting.charged_budget_usd += result.usage.cost

    def conclude(
        self,
        fleet: ChamberFleet,
        spec: ScenarioSpec,
    ) -> ExperimentConclusion:
        # Compute candidate findings from the simulation delegate, then pass them through
        # real AgentHarness + ToolGateway role executions (in-process or loopback MCP).
        base_conclusion = self._sim_delegate.conclude(fleet, spec)
        all_chambers = frozenset(m.chamber_id for m in spec.chambers)
        first_cid = spec.chambers[0].chamber_id
        tin = self.config.tokens_per_turn_in
        tout = self.config.tokens_per_turn_out
        submitted: dict[str, Any] = {}

        if self.team_spec.name == "research-8":
            # Specialist workflow: coordinator -> controller -> phenotyper -> researcher
            self._run_role_via_harness(
                role="coordinator",
                fleet=fleet,
                spec=spec,
                allowed_chambers=all_chambers,
                submitted=submitted,
                prompt=f"Coordinate synthesis for {spec.scenario_id}",
                replies=[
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
            )
            self._run_role_via_harness(
                role="controller",
                fleet=fleet,
                spec=spec,
                allowed_chambers=all_chambers,
                submitted=submitted,
                prompt=f"Audit climate tracking and faults for {spec.scenario_id}",
                replies=[
                    tool_reply(
                        ToolCall(
                            id="ctrl-1",
                            name="inspect_chamber_snapshot",
                            input={
                                "chamber_id": spec.chambers[
                                    min(3, len(spec.chambers) - 1)
                                ].chamber_id
                            },
                        ),
                        input_tokens=tin,
                        output_tokens=tout,
                    ),
                    text_reply("Controller verified climate tracking.", tin, tout),
                ],
            )
            modality = (
                ImagerModality.STRUCTURAL_3D.value
                if spec.scenario_id == LightSpectrumDoseResponseScenario.scenario_id
                else ImagerModality.MULTISPECTRAL.value
            )
            self._run_role_via_harness(
                role="phenotyper",
                fleet=fleet,
                spec=spec,
                allowed_chambers=all_chambers,
                submitted=submitted,
                prompt=f"Extract multimodal phenotypes for {spec.scenario_id}",
                replies=[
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
            )
            synth_role = "researcher"
        elif self.team_spec.name == "steward-per-chamber":
            # Per-chamber steward scoped strictly to ONE chamber each, then statistician
            for meta in spec.chambers[:2]:
                self._run_role_via_harness(
                    role="steward",
                    fleet=fleet,
                    spec=spec,
                    allowed_chambers=frozenset({meta.chamber_id}),
                    submitted=submitted,
                    prompt=f"Steward check for chamber {meta.chamber_id}",
                    replies=[
                        tool_reply(
                            ToolCall(
                                id=f"stw-{meta.chamber_id}",
                                name="inspect_chamber_snapshot",
                                input={"chamber_id": meta.chamber_id},
                            ),
                            input_tokens=tin,
                            output_tokens=tout,
                        ),
                        text_reply(f"Steward report for {meta.chamber_id}.", tin, tout),
                    ],
                )
            synth_role = "statistician"
        else:
            # classic-5: orchestrator + researcher
            self._run_role_via_harness(
                role="orchestrator",
                fleet=fleet,
                spec=spec,
                allowed_chambers=all_chambers,
                submitted=submitted,
                prompt=f"Summarize run state for {spec.scenario_id}",
                replies=[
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
            synth_role = "researcher"

        # Final synthesis role submits structured conclusion through ToolGateway
        self._run_role_via_harness(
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

        return ExperimentConclusion(
            findings=submitted.get("findings", base_conclusion.findings),
            summary_text=submitted.get("summary", base_conclusion.summary_text),
            confidence=base_conclusion.confidence,
        )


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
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
    harnesses: Sequence[str] = (BUILTIN_HARNESS_ALIAS, CLAUDE_AGENT_SDK_NAME),
    team_specs: Sequence[str] = ("classic-5", "research-8"),
    model: str = "scripted-sonnet-mock",
    repeats: int = 1,
    per_run_budget_usd: float = 2.0,
) -> tuple[HarnessCompareArmConfig, ...]:
    """Build the default cartesian product of ``(harness, model, team_spec)`` arms."""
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
    cumulative_cost = 0.0
    cumulative_charged = 0.0
    cap_reached = False
    outcomes: list[ArmComparisonOutcome] = []

    for arm_cfg in arms:
        spec_obj = load_team_spec(arm_cfg.team_spec)
        if cap_reached or cumulative_charged >= budget_usd_cap:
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
                        f"cumulative spend ${cumulative_charged:.4f} reached "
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

        for rep in range(arm_cfg.repeats):
            if cumulative_charged >= budget_usd_cap:
                cap_reached = True
                stopped_mid_arm = True
                break
            rep_seed = seed + rep
            eval_arm = HarnessBackedEvalArm(arm_cfg)
            rep_results: list[ScenarioRunResult] = []
            for sc in active_scenarios:
                if cumulative_charged >= budget_usd_cap:
                    cap_reached = True
                    stopped_mid_arm = True
                    break
                res = runner.run_scenario(sc, eval_arm, seed=rep_seed, duration_days=duration_days)
                rep_results.append(res)
                acc = eval_arm.accounting
                arm_accounting.harness_runs += acc.harness_runs
                arm_accounting.input_tokens += acc.input_tokens
                arm_accounting.output_tokens += acc.output_tokens
                arm_accounting.cost_usd += acc.cost_usd
                arm_accounting.charged_budget_usd += acc.charged_budget_usd
                arm_accounting.usage_unknown_runs += acc.usage_unknown_runs
                arm_accounting.gateway_tool_calls += acc.gateway_tool_calls
                arm_accounting.gateway_denials += acc.gateway_denials
                arm_accounting.roles_executed.extend(acc.roles_executed)
                cumulative_cost += acc.cost_usd
                cumulative_charged += acc.charged_budget_usd
                if cumulative_charged >= budget_usd_cap:
                    cap_reached = True
                    stopped_mid_arm = True
                    break
            completed_results.extend(rep_results)
            if not stopped_mid_arm:
                repeats_done += 1
            else:
                break

        wall_s = time.perf_counter() - arm_wall_start
        suite_dict: dict[str, Any] | None = None
        if completed_results:
            # Keep the first repeat's per-scenario results for the suite report.
            first_rep_results = completed_results[: len(active_scenarios)]
            agg = _aggregate_metric_dicts([r.metrics.to_dict() for r in first_rep_results])
            suite_dict = EvalSuiteReport(
                arm_id=arm_cfg.arm_id,
                arm_name=f"{arm_cfg.harness_name} | {arm_cfg.model} | {spec_obj.name}",
                arm_metadata={
                    "harness": arm_cfg.harness_name,
                    "model": arm_cfg.model,
                    "team_spec": spec_obj.name,
                    "team_spec_hash": spec_obj.spec_hash,
                },
                seed=seed,
                results=tuple(first_rep_results),
                aggregate=agg,
            ).to_dict()

        status: ArmRunStatus = "stopped_budget_cap" if stopped_mid_arm else "completed"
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
                accounting=arm_accounting.to_dict(),
                wall_duration_seconds=wall_s,
                suite_report=suite_dict,
                stopped_reason=(
                    f"cumulative spend ${cumulative_charged:.4f} reached "
                    f"budget cap ${budget_usd_cap:.4f}"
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
        total_cost_usd=cumulative_cost,
        total_charged_budget_usd=cumulative_charged,
        budget_cap_reached=cap_reached,
        stopped_arms=stopped_arm_ids,
        arms=tuple(outcomes),
        pairwise_comparisons=tuple(pairwise),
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
