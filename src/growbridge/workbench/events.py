"""Durable workbench event log and Server-Sent Events (SSE) streams under ``/wb``.

- ``GET /wb/projects/{project_id}/events``: per-project SSE stream with monotonic event IDs,
  ``Last-Event-ID`` replay on reconnect, and periodic heartbeats.
- ``GET /wb/me/events``: cross-project SSE stream for the signed-in operator, defaulting to
  ``needs_you`` events (and strictly filtered to projects/chambers the caller may see).

Operators only: unauthenticated callers get 401 ``session``, model role tokens get 403
``model_role``, and another operator's project is refused identically to a missing project before
streaming begins.
"""

import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from growbridge.archive.clock import Clock
from growbridge.archive.db import Database, is_busy
from growbridge.jsonsafe import json_safe
from growbridge.ports import Actor
from growbridge.workbench.rounds import PathId
from growbridge.workbench.scope import project_read
from growbridge.workflow import denials
from growbridge.workflow.access import Access
from growbridge.workflow.service import WorkflowService

Dependency = Callable[..., Awaitable[Actor]]

NAMESPACE = "workbench_events"
STEPS = (
    "CREATE TABLE wb_events("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
    "event_type TEXT NOT NULL, "
    "project_id TEXT, "
    "device_id TEXT, "
    "needs_you INTEGER NOT NULL DEFAULT 0, "
    "payload TEXT NOT NULL, "
    "at REAL NOT NULL)",
    "CREATE INDEX wb_events_project ON wb_events(project_id, seq)",
    "CREATE INDEX wb_events_needs_you ON wb_events(needs_you, seq)",
)

EVENT_TYPES = frozenset(
    {
        "bot.state",
        "bot.report",
        "action.applied",
        "action.reverted",
        "action.needs_review",
        "chamber.state",
        "chamber.takeover",
        "queue.position",
        "imaging.done",
    }
)

BATCH_LIMIT = 200
DEFAULT_HEARTBEAT_SECONDS = 20.0
RETRY_MS = 3000
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkbenchEvent:
    seq: int
    event_type: str
    at: float
    project_id: str | None
    device_id: str | None
    needs_you: bool
    payload: dict[str, Any]

    def envelope(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "type": self.event_type,
            "at": self.at,
            "project_id": self.project_id,
            "device_id": self.device_id,
            "needs_you": self.needs_you,
            "payload": self.payload,
        }


def _safe_event_name(name: str) -> str:
    cleaned = "".join(ch for ch in str(name) if ch not in "\r\n\x00").strip()
    return cleaned or "message"


def format_sse(event: WorkbenchEvent) -> str:
    """Format one ``WorkbenchEvent`` as a standard SSE frame."""
    data = json.dumps(json_safe(event.envelope()), ensure_ascii=False, separators=(",", ":"))
    return f"id: {event.seq}\nevent: {_safe_event_name(event.event_type)}\ndata: {data}\n\n"


def parse_last_event_id(header_value: str | None, query_value: int | None) -> int:
    """Resolve the cursor from ``Last-Event-ID`` header (preferred) or query parameter."""
    if header_value is not None:
        text = header_value.strip()
        if text.isdigit():
            return int(text)
    if query_value is not None and query_value >= 0:
        return query_value
    return 0


class WorkbenchEventStore:
    """SQLite-backed monotonic event log with lightweight in-process subscriber wakeups."""

    def __init__(self, db: Database, clock: Clock):
        self.db = db
        self.clock = clock
        db.migrate(NAMESPACE, STEPS)
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    def publish(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        project_id: str | None = None,
        device_id: str | None = None,
        needs_you: bool = False,
    ) -> WorkbenchEvent:
        """Persist an event with a strictly increasing ``seq`` and wake active SSE subscribers."""
        at = self.clock.now()
        safe_payload = json_safe(dict(payload or {}))
        encoded = json.dumps(safe_payload, ensure_ascii=False, separators=(",", ":"))
        with self.db.transaction():
            cursor = self.db.execute(
                "INSERT INTO wb_events(event_type, project_id, device_id, needs_you, payload, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _safe_event_name(event_type),
                    project_id,
                    device_id,
                    1 if needs_you else 0,
                    encoded,
                    at,
                ),
            )
            seq = int(cursor.lastrowid or 0)
        event = WorkbenchEvent(
            seq=seq,
            event_type=_safe_event_name(event_type),
            at=at,
            project_id=project_id,
            device_id=device_id,
            needs_you=bool(needs_you),
            payload=safe_payload,
        )
        self._notify()
        return event

    def publish_best_effort(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        project_id: str | None = None,
        device_id: str | None = None,
        needs_you: bool = False,
    ) -> WorkbenchEvent | None:
        """Persist an event unless the database is busy with another process's lock."""
        try:
            return self.publish(
                event_type,
                payload,
                project_id=project_id,
                device_id=device_id,
                needs_you=needs_you,
            )
        except sqlite3.OperationalError as error:
            if not is_busy(error):
                raise
            log.debug("skipped workbench event %s: database busy", event_type)
            return None

    def after(
        self,
        cursor: int = 0,
        *,
        project_id: str | None = None,
        needs_you_only: bool = False,
        limit: int = BATCH_LIMIT,
    ) -> tuple[WorkbenchEvent, ...]:
        clauses = ["seq > ?"]
        params: list[object] = [cursor]
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if needs_you_only:
            clauses.append("needs_you = 1")
        sql = (
            "SELECT seq, event_type, project_id, device_id, needs_you, payload, at "
            f"FROM wb_events WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
        )
        params.append(max(1, min(limit, BATCH_LIMIT)))
        rows = self.db.query(sql, params)
        return tuple(_row_to_event(row) for row in rows)

    def latest_seq(self) -> int:
        row = self.db.one("SELECT MAX(seq) AS seq FROM wb_events")
        return int(row["seq"]) if row and row["seq"] is not None else 0

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Event]:
        loop = asyncio.get_running_loop()
        entry = (loop, asyncio.Event())
        self._waiters.add(entry)
        return entry

    def unsubscribe(self, entry: tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        self._waiters.discard(entry)

    def _notify(self) -> None:
        for loop, waiter in tuple(self._waiters):
            if loop.is_closed():
                self._waiters.discard((loop, waiter))
                continue
            try:
                loop.call_soon_threadsafe(waiter.set)
            except RuntimeError:
                self._waiters.discard((loop, waiter))


def _row_to_event(row: Any) -> WorkbenchEvent:
    try:
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            payload = {}
    except (ValueError, TypeError):
        payload = {}
    return WorkbenchEvent(
        seq=int(row["seq"]),
        event_type=str(row["event_type"]),
        at=float(row["at"]),
        project_id=row["project_id"],
        device_id=row["device_id"],
        needs_you=bool(row["needs_you"]),
        payload=payload,
    )


def actor_sees_event(access: Access | None, actor: Actor, event: WorkbenchEvent) -> bool:
    """Whether ``actor`` is permitted to receive ``event`` under multi-user isolation."""
    if access is None or access.is_admin(actor):
        return True
    if event.project_id is not None and not access.sees_project(actor, event.project_id):
        return False
    if event.device_id is not None and not access.sees_device(actor, event.device_id):
        return False
    return event.project_id is not None or event.device_id is not None


async def _event_stream(
    request: Request,
    store: WorkbenchEventStore,
    *,
    cursor: int,
    project_id: str | None,
    needs_you_only: bool,
    keep: Callable[[WorkbenchEvent], bool],
    still_allowed: Callable[[], bool],
    follow: bool,
    max_events: int | None,
    heartbeat_seconds: float,
) -> AsyncIterator[str]:
    emitted = 0
    yield f"retry: {RETRY_MS}\n\n"

    def drain(from_seq: int) -> tuple[list[WorkbenchEvent], int]:
        found: list[WorkbenchEvent] = []
        next_seq = from_seq
        while True:
            batch = store.after(
                next_seq,
                project_id=project_id,
                needs_you_only=needs_you_only,
                limit=BATCH_LIMIT,
            )
            if not batch:
                break
            for item in batch:
                next_seq = item.seq
                if keep(item):
                    found.append(item)
            if len(batch) < BATCH_LIMIT:
                break
        return found, next_seq

    # Initial catch-up replay after Last-Event-ID.
    replayed, cursor = drain(cursor)
    for item in replayed:
        yield format_sse(item)
        emitted += 1
        if max_events is not None and emitted >= max_events:
            return

    if not follow:
        yield ": heartbeat\n\n"
        return

    subscription = store.subscribe()
    _, wakeup = subscription
    try:
        while True:
            if await request.is_disconnected() or not still_allowed():
                return
            wakeup.clear()
            # Drain once after clearing so events published between replay and subscribe are kept.
            batch, cursor = drain(cursor)
            if batch:
                for item in batch:
                    yield format_sse(item)
                    emitted += 1
                    if max_events is not None and emitted >= max_events:
                        return
                continue
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=heartbeat_seconds)
            except TimeoutError:
                if await request.is_disconnected() or not still_allowed():
                    return
                yield ": heartbeat\n\n"
    finally:
        store.unsubscribe(subscription)


SSE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
}


def add_event_routes(
    router: APIRouter,
    operator: Dependency,
    workflow: WorkflowService,
    events: WorkbenchEventStore,
    access: Access | None = None,
) -> None:
    """Mount ``GET /wb/projects/{project_id}/events`` and ``GET /wb/me/events``."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    @router.get("/projects/{project_id}/events")
    async def project_events(
        project_id: PathId,
        request: Request,
        actor: Operator,
        last_event_id_header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
        last_event_id: Annotated[int | None, Query(ge=0)] = None,
        follow: bool = True,
        max_events: Annotated[int | None, Query(ge=1, le=500)] = None,
        heartbeat_seconds: Annotated[float, Query(gt=0.0, le=120.0)] = DEFAULT_HEARTBEAT_SECONDS,
    ):
        unknown = denials.unknown("project", project_id)
        project_read(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
        cursor = parse_last_event_id(last_event_id_header, last_event_id)
        stream = _event_stream(
            request,
            events,
            cursor=cursor,
            project_id=project_id,
            needs_you_only=False,
            keep=lambda item: actor_sees_event(access, actor, item),
            still_allowed=lambda: access is None or access.sees_project(actor, project_id),
            follow=follow,
            max_events=max_events,
            heartbeat_seconds=heartbeat_seconds,
        )
        return StreamingResponse(
            stream,
            media_type="text/event-stream; charset=utf-8",
            headers=SSE_HEADERS,
        )

    @router.get("/me/events")
    async def my_events(
        request: Request,
        actor: Operator,
        last_event_id_header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
        last_event_id: Annotated[int | None, Query(ge=0)] = None,
        include_all: bool = False,
        follow: bool = True,
        max_events: Annotated[int | None, Query(ge=1, le=500)] = None,
        heartbeat_seconds: Annotated[float, Query(gt=0.0, le=120.0)] = DEFAULT_HEARTBEAT_SECONDS,
    ):
        cursor = parse_last_event_id(last_event_id_header, last_event_id)
        stream = _event_stream(
            request,
            events,
            cursor=cursor,
            project_id=None,
            needs_you_only=not include_all,
            keep=lambda item: actor_sees_event(access, actor, item),
            still_allowed=lambda: True,
            follow=follow,
            max_events=max_events,
            heartbeat_seconds=heartbeat_seconds,
        )
        return StreamingResponse(
            stream,
            media_type="text/event-stream; charset=utf-8",
            headers=SSE_HEADERS,
        )
