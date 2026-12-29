"""The ``history`` a model task starts with (memory design 2026-11-17, section 5.4).

Computed by code from stored records and read-only for the model: the project's closed rounds,
the device's recurring problems and recent episodes, and the notes people wrote about the device.
Bounded to ``HISTORY_CHARS`` characters of JSON, trimmed least important first. A history that
cannot be built never stops the task: it becomes ``{"error": "history unavailable"}``.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from growbridge.agents.memory_rounds import round_summaries
from growbridge.agents.memory_sources import MemorySources
from growbridge.archive.snapshot import in_thread
from growbridge.observer import episodes
from growbridge.observer.episodes import DAY, EPISODE_DAYS, Episode, patterns, project_episodes

log = logging.getLogger(__name__)

HISTORY_CHARS = 6000
NOTE_DAYS = 30
MAX_EPISODES = 10
MAX_NOTES = 5
UNAVAILABLE = {"error": "history unavailable"}
SHRUNK_REPORT = ("label", "conclusion", "invalid", "held_out", "unavailable")


@dataclass(frozen=True)
class HistoryGaps:
    """The data gaps of a history, read beforehand, and the moment the history is as of."""

    now: float
    gaps: tuple[Episode, ...] | None  # None: they could not be read


async def read_history_gaps(src: MemorySources, project_id: str) -> HistoryGaps:
    """The one long read of a history, in a thread, for ``build_history``. A failure is logged and
    makes the history unavailable; it never stops the task."""
    now = src.clock.now()
    try:
        store = src.workflow.store
        windows = episodes.stage_windows(store, project_id, now)
        wanted = episodes.gap_windows(store, windows, now - EPISODE_DAYS * DAY, now)
        read = await in_thread(lambda stop: episodes.read_gaps(src.archive, wanted, stop))
        return HistoryGaps(now, read)
    except Exception:
        log.exception("the data gaps of project %s could not be read", project_id)
        return HistoryGaps(now, None)


def build_history(
    src: MemorySources,
    project_id: str,
    skip_rounds: Collection[str],
    read: HistoryGaps | None = None,
) -> dict:
    """``read`` comes from ``read_history_gaps``. Without it the samples are read here, which
    takes too long for the event loop of a running service: only a replay and tests do that."""
    if read is not None and read.gaps is None:
        return dict(UNAVAILABLE)
    try:
        return trim(_history(src, project_id, skip_rounds, read))
    except Exception:  # background only: the task goes on without it
        log.exception("the history of project %s could not be built", project_id)
        return dict(UNAVAILABLE)


def _history(
    src: MemorySources, project_id: str, skip: Collection[str], read: HistoryGaps | None
) -> dict:
    now = src.clock.now() if read is None else read.now
    since = now - EPISODE_DAYS * DAY
    reads = (src.workflow.store, src.archive, src.book, project_id, since, now, src.multi_user)
    found = project_episodes(*reads, gaps=None if read is None else read.gaps)
    newest = sorted(found, key=lambda e: e.start, reverse=True)[:MAX_EPISODES]
    return {
        "rounds": round_summaries(src, project_id, skip),
        "patterns": [p.model_dump(mode="json") for p in patterns(found, now, src.timezone)],
        "episodes": [episode_line(e, src.timezone) for e in newest],
        "notes": _notes(src, now),
    }


def _notes(src: MemorySources, now: float) -> list[dict]:
    devices = src.all_device_ids()
    if src.notes is None or not devices:
        return []
    since = now - NOTE_DAYS * DAY
    zone = ZoneInfo(src.timezone)
    if len(devices) == 1:
        recent = src.notes.recent(devices[0], since=since, limit=MAX_NOTES)
        return [
            {"at": _local(n.at, zone), "by": n.actor, "sensor": n.sensor, "text": n.text}
            for n in recent
        ]
    collected: list[tuple[float, dict]] = []
    for dev in devices:
        for n in src.notes.recent(dev, since=since, limit=MAX_NOTES):
            collected.append(
                (
                    n.at,
                    {
                        "device_id": dev,
                        "at": _local(n.at, zone),
                        "by": n.actor,
                        "sensor": n.sensor,
                        "text": n.text,
                    },
                )
            )
    collected.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in collected[:MAX_NOTES]]


def _local(at: float, zone: ZoneInfo) -> str:
    return datetime.fromtimestamp(at, zone).strftime("%Y-%m-%d %H:%M")


def episode_line(e: Episode, timezone: str) -> str:
    """One line per episode, local time first."""
    when = _local(e.start, ZoneInfo(timezone))
    minutes = None if e.end is None else round((e.end - e.start) / 60)
    if e.kind == "protection":
        return f"{when} protect:{e.subject} {e.detail['channel']} -> {e.detail['level']}"
    if e.kind == "data_gap":
        return f"{when} no countable samples for {minutes} min"
    value = f" at {e.detail['value']:g}" if "value" in e.detail else ""
    span = " (still frozen)" if minutes is None else f" for {minutes} min"
    notes = f"; notes: {' | '.join(e.notes)}" if e.notes else ""
    return f"{when} {e.subject} frozen{value}{span}{notes}"


# --- size bound ----------------------------------------------------------------------------------


def trim(history: dict, limit: int = HISTORY_CHARS) -> dict:
    """Drop entries until the JSON fits: episodes, then notes, then each round's decisions, then
    patterns; then rounds shrink to their id, state, label and conclusion (oldest first), so the
    model can still read them in full with ``read_round_history``; whole rounds go last."""
    trimmed = copy.deepcopy(history)
    steps: tuple[Callable[[dict], bool], ...] = (
        lambda h: _pop(h["episodes"]),
        lambda h: _pop(h["notes"]),
        _drop_decision,
        lambda h: _pop(h["patterns"]),
        _shrink_round,
        lambda h: _pop(h["rounds"]),
    )
    for step in steps:
        while _size(trimmed) > limit and step(trimmed):
            pass
    return trimmed


def _size(history: dict) -> int:
    return len(json.dumps(history, ensure_ascii=False))


def _pop(items: list) -> bool:
    """Drop the last (oldest or least important) entry; False when there is none."""
    if not items:
        return False
    items.pop()
    return True


def _shrink_round(history: dict) -> bool:
    """The oldest round not yet shrunk keeps only what names it and its outcome."""
    for item in reversed(history["rounds"]):
        report = item.get("report") or {}
        small = {k: report[k] for k in SHRUNK_REPORT if k in report}
        shrunk = {"round_id": item["round_id"], "state": item.get("state"), "report": small}
        if item != shrunk:
            item.clear()
            item.update(shrunk)
            return True
    return False


def _drop_decision(history: dict) -> bool:
    """The oldest decision of the round that has the most."""
    rounds = [r for r in history["rounds"] if r.get("decisions")]
    if not rounds:
        return False
    return _pop(max(rounds, key=lambda r: len(r["decisions"]))["decisions"])
