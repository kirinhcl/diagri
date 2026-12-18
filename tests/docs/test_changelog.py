"""CHANGELOG.md and its changelog.d/ fragments keep the format the deploy fold relies on."""

import re
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHANGELOG = ROOT / "CHANGELOG.md"
FRAGMENTS = ROOT / "changelog.d"
GROUPS = ("Added", "Changed", "Fixed")
FRAGMENT_NAME = re.compile(r"[a-z0-9][a-z0-9.-]*\.md")
GROUP_HEADING = re.compile(r"### (\S.*)")
BULLET = re.compile(r"- \S")
CONTINUATION = re.compile(r"  \S")
PRIVATE = re.compile(
    r"\b[TD]-\d{4}\b"  # ids from the team's private record
    r"|\.local/"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"  # IPv4 addresses
    r"|/[U]sers/|/home/[a-z]"
)


def fragment_problems(text: str) -> list[str]:
    """What is wrong with one fragment; an empty list when its format is right.

    A fragment holds one or more of ``### Added``, ``### Changed`` and ``### Fixed``,
    each at most once and in that order, each followed by one or more ``- `` bullets.
    A bullet may go on over lines indented by two spaces; blank lines are free.
    """
    problems = []
    seen: list[str] = []
    bullets = 0
    for number, line in enumerate(text.splitlines(), start=1):
        heading = GROUP_HEADING.fullmatch(line)
        if heading:
            group = heading.group(1)
            if group not in GROUPS:
                problems.append(f"line {number}: unknown group {group!r}, use one of {GROUPS}")
                continue
            if seen and bullets == 0:
                problems.append(f"line {number}: group {seen[-1]!r} has no bullet")
            if group in seen or (seen and GROUPS.index(group) < GROUPS.index(seen[-1])):
                problems.append(f"line {number}: group {group!r} repeated or out of order")
            seen.append(group)
            bullets = 0
        elif not line.strip():
            continue
        elif BULLET.match(line):
            if not seen:
                problems.append(f"line {number}: bullet before any group heading")
            bullets += 1
        elif CONTINUATION.match(line):
            if bullets == 0:
                problems.append(f"line {number}: indented line without a bullet above it")
        else:
            problems.append(f"line {number}: not a group heading, a bullet or its continuation")
    if not seen:
        problems.append("no group heading (### Added, ### Changed or ### Fixed)")
    elif bullets == 0:
        problems.append(f"group {seen[-1]!r} has no bullet")
    if PRIVATE.search(text):
        problems.append("holds a private id, a private path or an address")
    return problems


def fragments() -> list[Path]:
    return sorted(p for p in FRAGMENTS.glob("*.md") if p.name != "README.md")


@pytest.mark.parametrize("path", fragments(), ids=lambda p: p.name)
def test_fragment_format(path):
    assert FRAGMENT_NAME.fullmatch(path.name), f"{path.name}: use a-z, 0-9, dots and hyphens"
    assert fragment_problems(path.read_text(encoding="utf-8")) == []


def test_only_markdown_fragments():
    others = sorted(p.name for p in FRAGMENTS.iterdir() if p.suffix != ".md")
    assert others == []


def test_fragment_readme_explains_the_format():
    readme = (FRAGMENTS / "README.md").read_text(encoding="utf-8")
    for group in GROUPS:
        assert f"### {group}" in readme


@pytest.mark.parametrize(
    "text",
    [
        "### Fixed\n\n- The pump stops on time.\n",
        "### Added\n\n- A page.\n- Another page,\n  over two lines.\n\n### Fixed\n\n- A bug.\n",
    ],
)
def test_a_good_fragment_passes(text):
    assert fragment_problems(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "",
        "- A bullet with no group.\n",
        "### Removed\n\n- Something.\n",
        "### Fixed\n",
        "### Fixed\n\n### Added\n\n- Out of order.\n",
        "### Fixed\n\n- One.\n\n### Fixed\n\n- Twice.\n",
        "### Fixed\n\nA paragraph, not a bullet.\n",
        "### Fixed\n\n- Done for " + "T-" + "0001.\n",
        "### Fixed\n\n- Reached at 192.0.2.1.\n",
    ],
)
def test_a_bad_fragment_fails(text):
    assert fragment_problems(text) != []


def changelog_sections() -> list[tuple[str, str]]:
    """(heading, body) of each ``## `` section of CHANGELOG.md."""
    parts = re.split(r"^## (.+)$", CHANGELOG.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return list(zip(parts[1::2], parts[2::2], strict=True))


def test_changelog_starts_with_unreleased():
    headings = [heading for heading, _ in changelog_sections()]
    assert headings[0] == "Unreleased"


def test_changelog_deploys_are_dated_newest_first():
    dated = [heading for heading, _ in changelog_sections()[1:]]
    days = [date.fromisoformat(heading) for heading in dated]
    assert days == sorted(days, reverse=True)
    assert len(set(days)) == len(days)


def test_changelog_groups_are_known_and_in_order():
    for heading, body in changelog_sections():
        groups = GROUP_HEADING.findall(body)
        assert set(groups) <= set(GROUPS), heading
        assert groups == sorted(groups, key=GROUPS.index), heading
        assert len(set(groups)) == len(groups), heading


def test_changelog_is_public():
    assert not PRIVATE.search(CHANGELOG.read_text(encoding="utf-8"))
