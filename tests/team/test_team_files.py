"""Drift checks for the team's instruction files.

The roles (.claude/agents/team-*.md), the lead's shift skill (.claude/skills/team-shift/) and the
project CLAUDE.md are the instructions an unattended lead follows. These tests keep them in step
with the record tool and keep anything private out of this public repository.
"""

import argparse
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AGENTS = REPO / ".claude" / "agents"
SKILL = REPO / ".claude" / "skills" / "team-shift"
SPEC = REPO / "docs" / "superpowers" / "specs" / "2026-12-15-ai-dev-team-design.md"
TEAM_AGENTS = sorted(AGENTS.glob("team-*.md"))
TEAM_FILES = [*TEAM_AGENTS, *sorted(SKILL.glob("*.md")), REPO / "CLAUDE.md"]

EXPECTED_AGENTS = {"team-designer", "team-implementer", "team-reviewer", "team-safety-reviewer"}
READ_ONLY_AGENTS = ("team-reviewer", "team-safety-reviewer")
REPORT_HEADINGS = ("## 做了什么", "## 决定", "## 没做完或存疑")
REQUIRED_COMMANDS = {"init", "inventory", "check-claims", "lock", "board", "validate"}

RECORD_COMMAND = re.compile(r"team_record\.py\s+([a-z][a-z-]*)")
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
ALLOWED_EMAIL = "noreply@anthropic.com"


def frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path.name}: no frontmatter"
    head, closed, _ = text[len("---\n") :].partition("\n---\n")
    assert closed, f"{path.name}: frontmatter is not closed"
    fields = {}
    for line in head.splitlines():
        key, colon, value = line.partition(":")
        if colon:
            fields[key.strip()] = value.strip()
    return fields


def tools(path: Path) -> set[str]:
    return {name.strip() for name in frontmatter(path)["tools"].split(",") if name.strip()}


def subcommands(parser: argparse.ArgumentParser) -> set[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices)
    raise AssertionError("the record parser has no subcommands")


def test_team_agent_files_have_matching_names_and_descriptions():
    assert {path.stem for path in TEAM_AGENTS} == EXPECTED_AGENTS
    for path in TEAM_AGENTS:
        fields = frontmatter(path)
        assert fields.get("name") == path.stem, path.name
        assert fields.get("description"), f"{path.name}: empty description"
        assert tools(path), f"{path.name}: no tools"


def test_team_reviewers_cannot_edit():
    for name in READ_ONLY_AGENTS:
        granted = tools(AGENTS / f"{name}.md")
        assert not granted & {"Edit", "Write", "NotebookEdit"}, name


def test_team_agents_report_in_three_sections():
    for path in TEAM_AGENTS:
        text = path.read_text(encoding="utf-8")
        for heading in REPORT_HEADINGS:
            assert heading in text, f"{path.name}: missing {heading}"


def test_team_shift_skill_is_named_team_shift():
    fields = frontmatter(SKILL / "SKILL.md")
    assert fields.get("name") == "team-shift"
    assert fields.get("description")


def test_team_every_record_command_in_instructions_exists(cli):
    known = subcommands(cli.build_parser())
    used: dict[str, set[str]] = {}
    for path in TEAM_FILES:
        for name in RECORD_COMMAND.findall(path.read_text(encoding="utf-8")):
            used.setdefault(name, set()).add(path.name)
    unknown = {name: files for name, files in used.items() if name not in known}
    assert not unknown, f"instructions use subcommands the record tool lacks: {unknown}"
    assert REQUIRED_COMMANDS <= used.keys(), REQUIRED_COMMANDS - used.keys()


def test_team_files_hold_no_addresses():
    for path in [*TEAM_FILES, SPEC]:
        text = path.read_text(encoding="utf-8")
        assert not IPV4.findall(text), f"{path.name}: IPv4 address"
        emails = {e for e in EMAIL.findall(text) if e != ALLOWED_EMAIL}
        assert not emails, f"{path.name}: e-mail address {emails}"
        assert "/Users/" not in text, f"{path.name}: absolute path with a user name"


def test_team_settings_hook_guards_missing_script():
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.startswith("[ ! -f") and "scripts/team_guard.py" in command
