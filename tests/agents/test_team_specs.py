"""Tests for declarative TOML team specifications, content hashing, and topology validation."""

from __future__ import annotations

import tomllib
from fnmatch import fnmatchcase
from importlib import resources
from pathlib import Path

import pytest

from growbridge.agents import team_specs
from growbridge.agents.role_registry import CONTROL_TOOLS, default_role_registry
from growbridge.agents.team_specs import (
    list_builtin_team_specs,
    load_team_spec,
    parse_team_spec_toml,
)
from growbridge.agents.tool_gateway import AutonomyTier
from growbridge.ports import Denied


def test_builtin_team_specs_are_packaged_and_valid():
    names = list_builtin_team_specs()
    assert {"classic-5", "research-8", "steward-per-chamber"} <= set(names)
    for name in ("classic-5", "research-8", "steward-per-chamber"):
        spec = load_team_spec(name)
        assert spec.name == name
        assert len(spec.spec_hash) == 64
        reg = spec.to_role_registry()
        assert reg.lead_role == spec.lead
        # Zero CONTROL_TOOLS across every packaged spec
        for role_name, tools in reg.role_tools.items():
            assert not (tools & CONTROL_TOOLS), f"{name}.{role_name} leaked control tools"


def test_classic_5_spec_is_verbatim_equivalent_to_default_role_registry():
    spec = load_team_spec("classic-5")
    reg = spec.to_role_registry()
    default_reg = default_role_registry()

    assert (
        set(reg)
        == set(default_reg)
        == {
            "orchestrator",
            "planner",
            "researcher",
            "auditor",
            "literature",
        }
    )
    assert reg.lead_role == default_reg.lead_role == "orchestrator"
    assert reg.role_tools == default_reg.role_tools
    assert reg.web_reading_roles == default_reg.web_reading_roles
    assert reg.delegatable_targets("orchestrator") == default_reg.delegatable_targets(
        "orchestrator"
    )
    for role in default_reg:
        assert reg.system_for(role, literature=True) == default_reg.system_for(
            role, literature=True
        )
        assert reg.system_for(role, literature=False) == default_reg.system_for(
            role, literature=False
        )
        assert dict(reg.deliverables_for(role)) == dict(default_reg.deliverables_for(role))
        assert reg.undelivered_reason(role) == default_reg.undelivered_reason(role)
        assert reg.get(role).deadline_margin == default_reg.get(role).deadline_margin
        assert reg.get(role).include_memory_tools == default_reg.get(role).include_memory_tools
        assert reg.get(role).tool_builder is not None


def test_research_8_declares_controller_phenotyper_coordinator_and_readonly_redline():
    spec = load_team_spec("research-8")
    assert set(spec.roles) == {
        "orchestrator",
        "planner",
        "researcher",
        "auditor",
        "literature",
        "controller",
        "phenotyper",
        "coordinator",
    }
    reg = spec.to_role_registry()
    assert reg.lead_role == "orchestrator"
    assert reg.delegatable_targets("orchestrator") == frozenset(
        {"planner", "researcher", "literature", "controller", "phenotyper", "coordinator"}
    )
    assert reg.delegatable_targets("coordinator") == frozenset(
        {"planner", "controller", "phenotyper"}
    )
    # Auditor is independent and never delegated to
    assert not reg.can_delegate("orchestrator", "auditor")
    assert not reg.can_delegate("coordinator", "auditor")

    ctrl = spec.role("controller")
    assert ctrl.holds_chamber_right is True
    assert ctrl.autonomy_tier is AutonomyTier.L2
    assert "chamber.drift" in ctrl.wakes_on
    assert "chamber.alarm" in ctrl.wakes_on
    assert not (ctrl.tools & CONTROL_TOOLS)

    pheno = spec.role("phenotyper")
    assert "imaging.done" in pheno.wakes_on
    assert pheno.autonomy_tier is AutonomyTier.L1

    coord = spec.role("coordinator")
    assert {"allocation.changed", "queue.starved"} <= coord.wakes_on


def test_steward_per_chamber_declares_chamber_instance_topology():
    spec = load_team_spec("steward-per-chamber")
    assert spec.lead == "chief"
    assert spec.per_chamber_roles() == ("steward",)
    steward = spec.role("steward")
    assert steward.instance_per == "chamber"
    assert steward.holds_chamber_right is True
    assert steward.autonomy_tier is AutonomyTier.L2
    assert not (steward.tools & CONTROL_TOOLS)
    reg = spec.to_role_registry()
    assert reg.can_delegate("chief", "steward")
    assert not reg.can_delegate("chief", "auditor")


def test_spec_hash_is_deterministic_across_whitespace_and_sensitive_to_changes(tmp_path):
    base_toml = """
[team]
name = "custom-team"
lead = "lead"

[roles.lead]
is_lead = true
system = "Lead prompt."
tools = ["get_project_state"]
"""
    same_with_comments = """
# extra comment and whitespace
[team]
lead = "lead"
name = "custom-team"

[roles.lead]
tools = ["get_project_state"]
system = "Lead prompt."
is_lead = true
"""
    changed_toml = base_toml.replace("Lead prompt.", "Modified lead prompt.")

    s1 = parse_team_spec_toml(base_toml)
    s2 = parse_team_spec_toml(same_with_comments)
    s3 = parse_team_spec_toml(changed_toml)

    assert s1.spec_hash == s2.spec_hash
    assert s1.spec_hash != s3.spec_hash

    custom_file = tmp_path / "custom.toml"
    custom_file.write_text(base_toml, encoding="utf-8")
    loaded = load_team_spec(custom_file)
    assert loaded.spec_hash == s1.spec_hash
    assert loaded.source_path == custom_file


def test_team_spec_validation_rejects_control_tools_web_mismatch_and_bad_topology():
    # 1. CONTROL_TOOLS rejected with Denied
    with pytest.raises(Denied) as exc:
        parse_team_spec_toml(
            """
[team]
name = "bad-ctrl"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["run_pump"]
"""
        )
    assert (exc.value.code, exc.value.reason) == ("model_role", "tool_not_allowed")

    # 2. Web-reading tool without reads_web = true rejected
    with pytest.raises(ValueError, match="reads_web = true"):
        parse_team_spec_toml(
            """
[team]
name = "bad-web"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["get_project_state"]
[roles.scout]
delegatable = true
system = "Scout."
tools = ["search_web"]
"""
        )

    # 3. Lead role cannot set reads_web = true
    with pytest.raises(ValueError, match="lead role"):
        parse_team_spec_toml(
            """
[team]
name = "bad-lead-web"
lead = "lead"
[roles.lead]
is_lead = true
reads_web = true
system = "Lead."
tools = ["search_web"]
"""
        )

    # 4. Delegation cycle rejected
    with pytest.raises(ValueError, match="delegation cycle"):
        parse_team_spec_toml(
            """
[team]
name = "cycle"
lead = "a"
[roles.a]
is_lead = true
delegatable = true
can_delegate_to = ["b"]
system = "A."
tools = ["delegate_task"]
[roles.b]
delegatable = true
can_delegate_to = ["a"]
system = "B."
tools = ["delegate_task"]
"""
        )

    # 5. Delegation to non-delegatable role (auditor) rejected
    with pytest.raises(ValueError, match="non-delegatable"):
        parse_team_spec_toml(
            """
[team]
name = "bad-aud"
lead = "lead"
[roles.lead]
is_lead = true
can_delegate_to = ["auditor"]
system = "Lead."
tools = ["delegate_task"]
[roles.auditor]
delegatable = false
system = "Auditor."
tools = ["get_project_state"]
"""
        )

    # 6. Unknown wakes_on event rejected
    with pytest.raises(ValueError, match="unknown wakes_on"):
        parse_team_spec_toml(
            """
[team]
name = "bad-evt"
lead = "lead"
[roles.lead]
is_lead = true
wakes_on = ["bogus.event"]
system = "Lead."
tools = ["get_project_state"]
"""
        )

    # 7. More than one role holding chamber right rejected
    with pytest.raises(ValueError, match="holds_chamber_right"):
        parse_team_spec_toml(
            """
[team]
name = "two-holders"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["get_project_state"]
[roles.c1]
delegatable = true
holds_chamber_right = true
system = "C1."
tools = ["get_project_state"]
[roles.c2]
delegatable = true
holds_chamber_right = true
system = "C2."
tools = ["get_project_state"]
"""
        )


def test_package_data_covers_all_team_spec_tomls_and_loads_via_importlib_resources():
    root = Path(__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = config["tool"]["setuptools"]["package-data"]["growbridge"]

    def _matches(path: str, pattern: str) -> bool:
        parts, globs = path.split("/"), pattern.split("/")
        return len(parts) == len(globs) and all(map(fnmatchcase, parts, globs))

    specs_dir = root / "src" / "growbridge" / "agents" / "specs"
    files = [
        "agents/specs/" + p.relative_to(specs_dir).as_posix()
        for p in specs_dir.rglob("*.toml")
        if p.is_file()
    ]
    assert files, "expected packaged team spec TOMLs"
    unmatched = [f for f in files if not any(_matches(f, p) for p in patterns)]
    assert unmatched == []

    # Verify importlib.resources sees and loads every built-in spec
    res_root = resources.files("growbridge.agents").joinpath("specs")
    res_names = {entry.name[:-5] for entry in res_root.iterdir() if entry.name.endswith(".toml")}
    assert {"classic-5", "research-8", "steward-per-chamber"} <= res_names
    for name in res_names:
        assert load_team_spec(name).name == name


def test_team_spec_strict_booleans_single_lead_immutability_and_prompt_hash(monkeypatch):
    # Non-boolean values must be rejected (never coerced via bool("false") == True)
    for bad_field in (
        'delegatable = "false"',
        'reads_web = "true"',
        'include_memory_tools = "false"',
        'holds_chamber_right = "no"',
        'is_lead = "true"',
    ):
        with pytest.raises(ValueError, match="must be a boolean"):
            parse_team_spec_toml(
                f"""
[team]
name = "bad-bool"
lead = "lead"
[roles.lead]
is_lead = true
system = "Lead."
tools = ["get_project_state"]
[roles.worker]
system = "Worker."
tools = ["get_project_state"]
{bad_field}
"""
            )

    # Second role with is_lead = true rejected
    with pytest.raises(ValueError, match="only team lead"):
        parse_team_spec_toml(
            """
[team]
name = "two-leads"
lead = "lead1"
[roles.lead1]
is_lead = true
system = "L1."
tools = ["get_project_state"]
[roles.lead2]
is_lead = true
system = "L2."
tools = ["get_project_state"]
"""
        )

    # TeamSpec.roles and TeamRoleSpec.deliverables are immutable MappingProxyType
    spec = load_team_spec("classic-5")
    with pytest.raises(TypeError):
        spec.roles["rogue"] = spec.role("planner")  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.role("planner").deliverables["rogue"] = None  # type: ignore[index]

    # spec_hash reflects resolved built-in prompt content, not only prompt_ref string
    hash_before = load_team_spec("classic-5").spec_hash
    monkeypatch.setitem(team_specs._BUILTIN_PROMPTS, "builtin:planner", "MODIFIED PLANNER PROMPT")
    hash_after = load_team_spec("classic-5").spec_hash
    assert hash_after != hash_before
