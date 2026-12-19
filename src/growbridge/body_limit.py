"""The request body size limit of the HTTP app.

``BodyLimit`` is a plain ASGI middleware. A request that declares a ``Content-Length`` above the
limit is refused without reading its body. Any other request (no length, a chunked body, or a
length that understates the body) is read here and counted as it arrives: the read stops as soon
as the count passes the limit and the request is refused; otherwise the whole body is handed to
the app, followed by the server's own ``receive`` so the app still learns of a disconnect.

A refusal is HTTP 413 with the coded error body (``param``, ``body_too_large``, ``limit_bytes``)
and ``Connection: close``. The app (routes, dependencies, sign-in, JSON parsing) never runs."""

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from starlette.responses import JSONResponse

from .httperror import CodedHTTPError

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

PAYLOAD_TOO_LARGE = 413


def declared_length(scope: Scope) -> int | None:
    """The largest ``Content-Length`` the request declares, or None when it declares none that
    parses (then the body is counted as it arrives)."""
    lengths = []
    for name, value in scope.get("headers", ()):
        if name.lower() == b"content-length":
            try:
                lengths.append(int(value))
            except ValueError:
                continue
    return max(lengths, default=None)


class BodyLimit:
    def __init__(self, app: ASGIApp, limit: int):
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = declared_length(scope)
        if length is not None and length > self.limit:
            await self.refuse(scope, receive, send)
            return
        parts: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client went away before its body was complete
            part = message.get("body", b"")
            size += len(part)
            if size > self.limit:
                await self.refuse(scope, receive, send)
                return
            parts.append(part)
            if not message.get("more_body", False):
                break
        await self.app(scope, replay(b"".join(parts), receive), send)

    async def refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        error = CodedHTTPError(
            PAYLOAD_TOO_LARGE,
            f"Request body is larger than {self.limit} bytes",
            code="param",
            reason="body_too_large",
            params={"limit_bytes": self.limit},
        )
        response = JSONResponse(
            status_code=error.status, content=error.body(), headers={"Connection": "close"}
        )
        await response(scope, receive, send)


def replay(body: bytes, receive: Receive) -> Receive:
    """A ``receive`` that gives the whole body once, then defers to the server's."""
    given = False

    async def replayed() -> Message:
        nonlocal given
        if given:
            return await receive()
        given = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replayed
