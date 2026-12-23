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
LOOPBACK = "127.0.0.1"  # names no machine; the deploy check curls the server's own loopback
SHELL_GLOB = re.compile(r"<(?:root|main)>/[^`\s'\"]*\*")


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


def test_team_agents_state_the_check_and_contributing_rules():
    # spec C5 (how tests and lint run in a worktree) and C8 (CONTRIBUTING), for every role
    markers = {
        "C5": ("PYTHONPATH=src", "xdist", "ruff --no-cache", "bare `pytest`"),
        "C8": ("own branch", "docs/wiki/zh-CN/", "same commit", "conventional commit"),
    }
    for path in TEAM_AGENTS:
        text = path.read_text(encoding="utf-8")
        for rule, needed in markers.items():
            missing = [m for m in needed if m not in text]
            assert not missing, f"{path.name}: {rule} lines lack {missing}"


def test_team_files_state_the_disk_rule():
    # scratch copies, environments and test folders once filled the disk and stopped a shift
    check = "`df -h /System/Volumes/Data`"
    levels = (check, "Below 5 GB free:", "Below 2 GB:")
    # the folder name carries the role: two agents of one task must not share a folder
    needed = {
        "team-designer": ("`<T>-design`", *levels),
        "team-implementer": ("`<T>-dev`", *levels, "The only exception"),
        "team-reviewer": ("`<T>-review-<k>`", check, "Below 2 GB free:", "one exception"),
        "team-safety-reviewer": ("`<T>-safety-<k>`", "one exception"),
    }
    assert set(needed) == EXPECTED_AGENTS
    for name, own in needed.items():
        text = (AGENTS / f"{name}.md").read_text(encoding="utf-8")
        common = ("plain `mkdir`", "pick another name", "you did not make")
        missing = [m for m in (*own, *common) if m not in text]
        assert not missing, f"{name}.md: the disk rule lacks {missing}"
    for name in READ_ONLY_AGENTS:
        text = (AGENTS / f"{name}.md").read_text(encoding="utf-8")
        assert "You change nothing" in text, f"{name}.md: read-only is the rule"
        assert "Never make a copy, an environment or large data" in text, name
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    row = next((line for line in skill.splitlines() if line.startswith("| Disk |")), "")
    assert "10 GB" in row and "2 GB" in row, "SKILL.md: Fixed values has no Disk row"
    assert skill.count("`df -h /System/Volumes/Data`") >= 2, "checked at the start and per dispatch"
    limits = SPEC.read_text(encoding="utf-8").partition("## 8. ")[2].partition("\n## 9. ")[0]
    assert "10 GB" in limits and "2 GB" in limits, "the design's limits lack the disk rule"


def test_team_files_keep_corrected_facts():
    stale = {
        "run_in_background": "the Agent tool has no run_in_background parameter",
        "switch -c <branch>-": "later agents work detached; no <branch>-fix/-design branches",
        "localhost:<port>": "the workbench check uses 127.0.0.1 and port from config.toml",
    }
    for path in TEAM_FILES:
        text = path.read_text(encoding="utf-8")
        for needle, why in stale.items():
            assert needle not in text, f"{path.name}: {needle!r} ({why})"
    # SSH aliases live only in the private charter (spec C14): deploy.md points there
    deploy = (SKILL / "deploy.md").read_text(encoding="utf-8")
    assert "`<server>` is the server alias and `<pi>` the Pi alias" in deploy
    assert "~/.config/diagri-server/config.toml" in deploy


def test_team_shift_keeps_final_review_fixes():
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    deploy = (SKILL / "deploy.md").read_text(encoding="utf-8")
    claude = (REPO / "CLAUDE.md").read_text(encoding="utf-8")
    present = {
        "gh pr merge --admin --help": (skill, "the guard-loaded canary (spec C15)"),
        "openssl rand -hex 2": (skill, "the lock session is unique per shift"),
        "..origin/<branch> ^origin/main`": (skill, "the approved-diff check skips main's commits"),
        'install -c ~/diagri-server/constraints-tested.txt -e "$HOME/diagri-server[agents]"': (
            deploy,
            "the server runs model roles on the agents extra",
        ),
        "log --first-parent --oneline <previous>..<sha>": (deploy, "explain all that ships"),
        "-- src/growbridge/__init__.py src/growbridge/remote_ble.py": (deploy, "Pi file list"),
        "set-state <id> in-review --note": (claude, "set-state needs --note and --shift"),
        "包括团队以外合并进来的改动": (skill, "the unattended question promises the full list"),
        "On the server, in the Terminal panel: `cat ~/diagri-server/DEPLOYED_FROM.txt`": (
            deploy,
            "the attended session reads the running version through the Terminal panel",
        ),
    }
    for needle, (text, why) in present.items():
        assert needle in text, f"missing {needle!r} ({why})"
    stale = {
        "lock release --session <shift id>`": "release names the lock session",
        "Never push to a branch your team did not create": "only outside PRs are off limits",
        "-e ~/diagri-server`": "the server install keeps the agents extra",
        "BatchMode": "unattended shifts never contact the server (Ruling 16)",
    }
    for needle, why in stale.items():
        for path in TEAM_FILES:
            assert needle not in path.read_text(encoding="utf-8"), f"{path.name}: {why}"


def test_team_commands_use_no_shell_globs():
    # zsh stops a command whose glob matches nothing ("no matches found"); the instructions
    # use grep -r --include='<pattern>' or ls <dir> | grep instead (Ruling 17)
    for path in TEAM_FILES:
        found = SHELL_GLOB.findall(path.read_text(encoding="utf-8"))
        assert not found, f"{path.name}: shell glob {found}"


def test_team_decision_sections_match_the_record_tool(cli):
    headings = re.findall(r"^## \S+", cli.DECISION_BODY, flags=re.M)
    assert headings == ["## 背景", "## 决定", "## 理由", "## 错了的代价"]
    sections = "`## 背景`, `## 决定`, `## 理由` and `## 错了的代价`"
    for name in ("SKILL.md", "migration.md"):
        assert sections in (SKILL / name).read_text(encoding="utf-8"), name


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
        addresses = {a for a in IPV4.findall(text) if a != LOOPBACK}
        assert not addresses, f"{path.name}: IPv4 address {addresses}"
        emails = {e for e in EMAIL.findall(text) if e != ALLOWED_EMAIL}
        assert not emails, f"{path.name}: e-mail address {emails}"
        assert "/Users/" not in text, f"{path.name}: absolute path with a user name"


def test_team_settings_hook_guards_missing_script():
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.startswith("[ ! -f") and "scripts/team_guard.py" in command
