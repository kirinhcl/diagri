"""What the orchestrator is told when a literature task ends (design 2026-12-10, §6.5).

The literature agent reads web pages and the orchestrator holds write tools, so the follow-up of
a literature task carries none of the agent's own words: code writes it from the archive alone,
naming the state, the cards the task proposed (count and ids) and the topics of its no-sources
reports (listed values only). The agent's reply is for people, in the workbench conversation.
"""

from __future__ import annotations

from growbridge.agents.literature_cards import NO_SOURCE_TOPICS, NO_SOURCES_KIND
from growbridge.archive.models import ResearchTask
from growbridge.archive.store import Archive
from growbridge.workflow.states import TaskState

OPENINGS = {
    TaskState.DONE: "The literature task finished.",
    TaskState.NEEDS_ATTENTION: "The literature task needs attention.",
    TaskState.NEEDS_REVIEW: "The literature task waits for review.",
    TaskState.ENDED: "The literature task was stopped.",
}


def reported_topics(archive: Archive, task_id: str) -> tuple[str, ...]:
    """The listed topics of the task's no-sources reports, in order, without repeats."""
    found = (
        topic
        for artifact in archive.artifacts(task_id)
        if artifact.kind == NO_SOURCES_KIND
        for topic in artifact.parameters.get("topics", ())
    )
    return tuple(dict.fromkeys(topic for topic in found if topic in NO_SOURCE_TOPICS))


def _cards_sentence(cards: tuple[str, ...]) -> str:
    if not cards:
        return "It proposed no evidence card."
    noun = "card" if len(cards) == 1 else "cards"
    return (
        f"It proposed {len(cards)} evidence {noun}, unverified until an operator checks each "
        f"against its archived source: {', '.join(cards)}."
    )


def literature_summary(archive: Archive | None, task: ResearchTask, state: TaskState) -> str:
    """One English paragraph on how the literature ``task`` ended, written by code."""
    opening = OPENINGS.get(state, f"The literature task is now {state.value}.")
    closing = "Its own reply is shown to the user in the workbench, not here."
    if archive is None:  # a dispatcher built without the archive: nothing to count
        return f"{opening} Its cards and reports are listed in the workbench. {closing}"
    topics = reported_topics(archive, task.id)
    reported = (
        f"It reported that searching found no usable source on: {', '.join(topics)}."
        if topics
        else "It filed no report that sources were missing."
    )
    cards = archive.evidence_ids_from(task.id)
    return " ".join((opening, _cards_sentence(cards), reported, closing))
