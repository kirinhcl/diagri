"""Durable workbench event log and Server-Sent Events (SSE) streams under ``/wb``.

- ``GET /wb/projects/{project_id}/events``: per-project SSE stream with monotonic event IDs,
  ``Last-Event-ID`` replay on reconnect, bounded batch streaming, and periodic heartbeats.
- ``GET /wb/me/events``: cross-project SSE stream for the signed-in operator, defaulting to
  ``needs_you`` events (and strictly filtered to projects/chambers the caller may see).

Operators only: unauthenticated callers get 401 ``session``, model role tokens get 403
``model_role``, another operator's project is refused identically to a missing project before
streaming begins, and active streams continuously re-validate the operator session (logout,
expiration, disabled account, secret reset, recovery number change, or role/ownership change
closes the stream immediately).
"""

import asyncio
import json
import logging
import sqlite3
import threading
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
Revalidator = Callable[[Request], Actor | None]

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
        "stream.resync",
    }
)

MAX_SQLITE_INT = (1 << 63) - 1
BATCH_LIMIT = 200
MIN_HEARTBEAT_SECONDS = 5.0
MAX_HEARTBEAT_SECONDS = 120.0
DEFAULT_HEARTBEAT_SECONDS = 20.0
BUSY_BACKOFF_SECONDS = 0.2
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
    """Resolve the cursor from ``Last-Event-ID`` header (preferred) or query parameter.

    Strictly accepts ASCII decimal integers within SQLite's signed 64-bit range; malformed,
    non-ASCII, negative, or out-of-range values fall back safely instead of raising 500.
    """
    if header_value is not None:
        text = header_value.strip()
        if text and text.isascii() and text.isdigit():
            digits = text.lstrip("0") or "0"
            parsed = int(digits) if len(digits) <= len(str(MAX_SQLITE_INT)) else None
            if parsed is not None and 0 <= parsed <= MAX_SQLITE_INT:
                return parsed
    if query_value is not None and 0 <= query_value <= MAX_SQLITE_INT:
        return query_value
    return 0


class WorkbenchEventStore:
    """SQLite-backed monotonic event log with thread-safe in-process subscriber wakeups."""

    def __init__(self, db: Database, clock: Clock):
        self.db = db
        self.clock = clock
        db.migrate(NAMESPACE, STEPS)
        self._lock = threading.Lock()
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
        self.notify_waiters()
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
        with self._lock:
            self._waiters.add(entry)
        return entry

    def unsubscribe(self, entry: tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        with self._lock:
            self._waiters.discard(entry)

    def notify_waiters(self) -> None:
        """Wake all subscribed SSE loops (thread-safe); used on publish and session changes."""
        with self._lock:
            snapshot = tuple(self._waiters)
        stale: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        for loop, waiter in snapshot:
            if loop.is_closed():
                stale.append((loop, waiter))
                continue
            try:
                loop.call_soon_threadsafe(waiter.set)
            except RuntimeError:
                stale.append((loop, waiter))
        if stale:
            with self._lock:
                for entry in stale:
                    self._waiters.discard(entry)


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
    """Whether ``actor`` is permitted to receive ``event`` under multi-user isolation.

    For non-admin operators, device-scoped events also respect the greenhouse lock temporal
    boundary (``event.at >= locked_at``), matching ``EnvironmentView`` fail-closed semantics.
    """
    if access is None or access.is_admin(actor):
        return True
    if event.project_id is not None and not access.sees_project(actor, event.project_id):
        return False
    if event.device_id is not None:
        if not access.sees_device(actor, event.device_id):
            return False
        locked_at = access.locks.locked_at(event.device_id)
        if locked_at is None or event.at < locked_at:
            return False
    return event.project_id is not None or event.device_id is not None


async def _event_stream(
    request: Request,
    store: WorkbenchEventStore,
    *,
    cursor: int,
    project_id: str | None,
    needs_you_only: bool,
    access: Access | None,
    resolve_actor: Callable[[], Actor | None],
    follow: bool,
    max_events: int | None,
    heartbeat_seconds: float,
) -> AsyncIterator[str]:
    emitted = 0

    def active_actor() -> Actor | None:
        actor = resolve_actor()
        if actor is None:
            return None
        if (
            project_id is not None
            and access is not None
            and not access.sees_project(actor, project_id)
        ):
            return None
        return actor

    if active_actor() is None:
        return

    yield f"retry: {RETRY_MS}\n\n"

    # Detect ahead-of-DB Last-Event-ID (e.g. after database restore/reset) and resync cleanly.
    try:
        latest = store.latest_seq()
    except sqlite3.OperationalError as error:
        if not is_busy(error):
            raise
        latest = cursor
    if cursor > latest:
        cursor = latest
        resync = WorkbenchEvent(
            seq=latest,
            event_type="stream.resync",
            at=store.clock.now(),
            project_id=project_id,
            device_id=None,
            needs_you=False,
            payload={"reason": "cursor_ahead_of_log", "latest_seq": latest},
        )
        yield format_sse(resync)
        emitted += 1
        if max_events is not None and emitted >= max_events:
            return

    async def stream_available() -> AsyncIterator[str]:
        nonlocal cursor, emitted
        while True:
            actor = active_actor()
            if actor is None or await request.is_disconnected():
                return
            batch_limit = (
                BATCH_LIMIT if max_events is None else min(BATCH_LIMIT, max_events - emitted)
            )
            try:
                batch = store.after(
                    cursor,
                    project_id=project_id,
                    needs_you_only=needs_you_only,
                    limit=batch_limit,
                )
            except sqlite3.OperationalError as error:
                if not is_busy(error):
                    raise
                if not follow:
                    return
                await asyncio.sleep(BUSY_BACKOFF_SECONDS)
                continue
            if not batch:
                return
            for item in batch:
                actor = active_actor()
                if actor is None or await request.is_disconnected():
                    return
                cursor = item.seq
                if actor_sees_event(access, actor, item):
                    emitted += 1
                    yield format_sse(item)
                    if max_events is not None and emitted >= max_events:
                        return
            if len(batch) < batch_limit:
                return
            await asyncio.sleep(0)

    # Initial catch-up replay after Last-Event-ID, streamed batch-by-batch.
    async for frame in stream_available():
        yield frame
        if max_events is not None and emitted >= max_events:
            return

    if active_actor() is None:
        return

    if not follow:
        yield ": heartbeat\n\n"
        return

    subscription = store.subscribe()
    _, wakeup = subscription
    try:
        while True:
            if await request.is_disconnected() or active_actor() is None:
                return
            wakeup.clear()
            got_any = False
            async for frame in stream_available():
                got_any = True
                yield frame
                if max_events is not None and emitted >= max_events:
                    return
            if active_actor() is None:
                return
            if got_any:
                continue
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=heartbeat_seconds)
            except TimeoutError:
                if await request.is_disconnected() or active_actor() is None:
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
    revalidate: Revalidator | None = None,
) -> None:
    """Mount ``GET /wb/projects/{project_id}/events`` and ``GET /wb/me/events``."""
    Operator = Annotated[Actor, Depends(operator)]  # noqa: N806

    def resolver_for(request: Request, initial: Actor) -> Callable[[], Actor | None]:
        if revalidate is None:
            return lambda: initial
        return lambda: revalidate(request)

    @router.get("/projects/{project_id}/events")
    async def project_events(
        project_id: PathId,
        request: Request,
        actor: Operator,
        last_event_id_header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
        last_event_id: Annotated[int | None, Query(ge=0, le=MAX_SQLITE_INT)] = None,
        follow: bool = True,
        max_events: Annotated[int | None, Query(ge=1, le=500)] = None,
        heartbeat_seconds: Annotated[
            float | None, Query(ge=MIN_HEARTBEAT_SECONDS, le=MAX_HEARTBEAT_SECONDS)
        ] = None,
    ):
        unknown = denials.unknown("project", project_id)
        project_read(access, actor, project_id, lambda: unknown)
        if not workflow.store.has_project(project_id):
            raise unknown
        cursor = parse_last_event_id(last_event_id_header, last_event_id)
        interval = DEFAULT_HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds
        stream = _event_stream(
            request,
            events,
            cursor=cursor,
            project_id=project_id,
            needs_you_only=False,
            access=access,
            resolve_actor=resolver_for(request, actor),
            follow=follow,
            max_events=max_events,
            heartbeat_seconds=interval,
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
        last_event_id: Annotated[int | None, Query(ge=0, le=MAX_SQLITE_INT)] = None,
        include_all: bool = False,
        follow: bool = True,
        max_events: Annotated[int | None, Query(ge=1, le=500)] = None,
        heartbeat_seconds: Annotated[
            float | None, Query(ge=MIN_HEARTBEAT_SECONDS, le=MAX_HEARTBEAT_SECONDS)
        ] = None,
    ):
        cursor = parse_last_event_id(last_event_id_header, last_event_id)
        interval = DEFAULT_HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds
        stream = _event_stream(
            request,
            events,
            cursor=cursor,
            project_id=None,
            needs_you_only=not include_all,
            access=access,
            resolve_actor=resolver_for(request, actor),
            follow=follow,
            max_events=max_events,
            heartbeat_seconds=interval,
        )
        return StreamingResponse(
            stream,
            media_type="text/event-stream; charset=utf-8",
            headers=SSE_HEADERS,
        )
