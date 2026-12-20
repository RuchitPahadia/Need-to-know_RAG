"""Outermost ASGI middleware: request size limit, response headers, and last-resort error containment.

- Body limit (THREAT_MODEL T16): the body is buffered up to the limit *before* the app sees it, so a
  chunked request (no Content-Length) or a lying Content-Length cannot bypass it (audit api-auth#1).
- Every response, including 413/500/503 produced outside the routes, gets `Cache-Control: no-store`
  and `nosniff` (T8, audit api-auth#3).
- Unhandled exceptions stop here. Starlette re-raises after its 500 handler, which made uvicorn log
  the full message and traceback, bypassing the "exception type only" logging policy (T7, audit api-auth#2).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from core.logging import get_logger

log = get_logger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

_SECURITY_HEADERS = [(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")]


class GuardMiddleware:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int) -> None:
        self.app = app
        self.max_body = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_guarded(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                names = {k for k, _ in _SECURITY_HEADERS}
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in names]
                message = {**message, "headers": headers + _SECURITY_HEADERS}
            await send(message)

        declared = _content_length(scope)
        if declared is not None and declared > self.max_body:
            await _respond(send_guarded, 413, "Request too large")
            return
        body, too_large = await _read_body(receive, self.max_body)
        if too_large:
            await _respond(send_guarded, 413, "Request too large")
            return

        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()  # after the body: wait for disconnect, as the server would

        try:
            await self.app(scope, replay, send_guarded)
        except Exception as exc:
            if not started:
                log.error("unhandled_error", error=type(exc).__name__)
                await _respond(send_guarded, 503 if _is_db_error(exc) else 500, "Internal error")
            # else: the app's own handler already logged the type and sent the response; swallow it here


def _content_length(scope: Scope) -> int | None:
    for k, v in scope.get("headers", []):
        if k.lower() == b"content-length":
            try:
                return int(v)
            except ValueError:
                return None
    return None


async def _read_body(receive: Receive, limit: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return b"", True
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks), False


async def _respond(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _is_db_error(exc: BaseException) -> bool:
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, psycopg.Error)
