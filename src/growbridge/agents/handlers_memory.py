"""``list_project_rounds`` and ``read_round_history``: every role may list the rounds and snapshots
of its own project, and read one round in full (memory design 2026-11-17, section 5.5). Read-only;
another project's round reads exactly as an unknown one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from pydantic import Field

from growbridge.agents.context import task_language
from growbridge.agents.handlers_common import Deps, ToolInput, bound_task
from growbridge.agents.memory_project import (
    DEFAULT_PAGE,
    MAX_PAGE,
    project_rounds,
    read_reports,
    report_artifacts,
    rounds_page,
)
from growbridge.agents.memory_rounds import round_record
from growbridge.agents.memory_sources import MemorySources
from growbridge.agents.tools import Tool
from growbridge.archive.snapshot import in_thread
from growbridge.observer import episodes
from growbridge.observer.episodes import Episode, Window
from growbridge.ports import Denied
from growbridge.workflow import denials


class RoundHistoryInput(ToolInput):
    round_id: str


async def read_round_history(deps: Deps, data: RoundHistoryInput) -> dict:
    """The data gaps of a long round take a while to find, so a thread reads them. The record
    and its checks (the run, the project, whether the report may be used) come after that read,
    with nothing awaited in between; the episodes are as of the moment the read began."""
    src, project_id = _sources(deps)
    store = src.workflow.store
    if store.round(data.round_id).project_id != project_id:  # before any of its samples is read
        raise denials.unknown("round", data.round_id)
    windows = _round_windows(src, data.round_id)
    since, until = _span(windows)
    wanted = episodes.gap_windows(store, windows, since, until)
    gaps = await in_thread(lambda stop: episodes.read_gaps(src.archive, wanted, stop))
    src, project_id = _sources(deps)
    record = round_record(src, project_id, data.round_id)
    return {**record, "episodes": _round_episodes(src, project_id, windows, gaps)}


class ProjectRoundsInput(ToolInput):
    before_round_id: str | None = Field(
        default=None,
        description="Leave it out for the newest rounds. For the next page, pass the "
        "next_before_round_id of the page before.",
    )
    limit: int = Field(default=DEFAULT_PAGE, ge=1, le=MAX_PAGE)


async def list_project_rounds(deps: Deps, data: ProjectRoundsInput) -> dict:
    """The report files are hashed and read in a thread. Everything else, the scope included, is
    read after the last of them with nothing awaited in between; a report published meanwhile
    is read too."""
    reports: dict[str, dict | None] = {}
    while True:
        src, project_id = _sources(deps)
        page = rounds_page(src, project_id, data.before_round_id, data.limit)
        found = report_artifacts(src, page)
        unread = {key: artifact for key, artifact in found.items() if key not in reports}
        if not unread:
            return project_rounds(src, deps.runner, project_id, page, reports)
        reports = {**reports, **await in_thread(lambda stop, files=unread: read_reports(files))}


def _sources(deps: Deps) -> tuple[MemorySources, str]:
    """What the running task may read from, and its project."""
    task = bound_task(deps)
    if deps.memory is None:
        raise Denied("unavailable", "history is not available", reason="unavailable", params={})
    # names as the model writes
    return replace(deps.memory, language=task_language(task, deps.tasks)), task.project_id


def _round_windows(src: MemorySources, round_id: str) -> tuple[Window, ...]:
    """When the round's started stages ran, up to now."""
    now = src.clock.now()
    stages = src.workflow.store.stages_of_round(round_id)
    return tuple(episodes.stage_window(s, now) for s in stages if s.started_at is not None)


def _span(windows: Sequence[Window]) -> tuple[float, float]:
    """From the first start to the last end; nothing when no stage started."""
    starts, ends = [a for a, _, _ in windows], [b for _, b, _ in windows]
    return min(starts, default=0.0), max(ends, default=0.0)


def _round_episodes(
    src: MemorySources, project_id: str, windows: Sequence[Window], gaps: Sequence[Episode]
) -> list[dict]:
    """The episodes while this round's stages ran; only those windows are read."""
    if not windows:
        return []
    reads = (src.workflow.store, src.archive, src.book, project_id, *_span(windows))
    found = episodes.project_episodes(*reads, src.multi_user, windows=windows, gaps=gaps)
    inside = [e for e in found if any(a <= e.start <= b for a, b, _ in windows)]
    return [e.model_dump(mode="json") for e in inside]


def memory_tools(deps: Deps) -> list[Tool]:
    return [
        Tool(
            "list_project_rounds",
            "List every round of this project, newest first, a page at a time: its state, "
            "protocol, number among that protocol's rounds (protocol_round), stages, the data "
            "snapshots frozen from it and its report's label and conclusion. The *_left_out "
            "counts say how many are not shown. A null stage_index means the system does not "
            "know which stage it was: do not guess it. confirmatory_run is the snapshot's one "
            "pre-registered analysis: missing (an operator has not started it), pending "
            "(running), done, failed (it cannot be repeated), not_registered (its protocol "
            "version has no registered script) or unknown. The run of a snapshot whose complete is "
            "false cannot be started: do not wait or ask for it. An invalidated snapshot must not "
            "be used. experiment_in_several_rounds means a report on that snapshot is refused; "
            "snapshots_unavailable means the round has an experiment whose snapshots no tool can "
            "read. Read one round in full with read_round_history.",
            ProjectRoundsInput,
            lambda data: list_project_rounds(deps, data),
        ),
        Tool(
            "read_round_history",
            "Read one earlier round of this project in full: its report (or why it cannot be "
            "used: invalid, held_out, unavailable), the decisions people made and the device's "
            "episodes while it ran. Background only.",
            RoundHistoryInput,
            lambda data: read_round_history(deps, data),
        ),
    ]
