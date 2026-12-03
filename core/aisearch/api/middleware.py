"""Pure ASGI middleware. Not ``BaseHTTPMiddleware``: that wraps and buffers responses, which
breaks the unbuffered SSE stream of ``/v1/answer``.

Order, outermost first: :class:`RequestContextMiddleware`, :class:`CorsMiddleware`,
:class:`BodyLimitMiddleware`, then the app.
"""

from __future__ import annotations

import re
import time
import uuid

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aisearch.api.problems import build_problem
from aisearch.logconfig import get_logger
from aisearch.metrics import Metrics

log = get_logger("aisearch.request")

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_QUIET_PATHS = frozenset({"/health", "/ready", "/metrics", "/v1/health"})


def _route_template(scope: Scope) -> str:
    """The matched route as a template (``/v1/documents/{id}``), so metric labels stay bounded.
    Built from the request path and its path parameters; ``unmatched`` for 404s."""
    if scope.get("route") is None:
        return "unmatched"
    template: str = scope["path"]
    for name, value in (scope.get("path_params") or {}).items():
        text = str(value)
        index = template.rfind(text)
        if text and index >= 0:
            template = f"{template[:index]}{{{name}}}{template[index + len(text) :]}"
    return template


class RequestContextMiddleware:
    """Request id (echoed or generated), request log line and RED metrics.

    The log line has method, path (no query string), status, duration and the
    tenant id when known. Never keys, query text or addresses."""

    def __init__(self, app: ASGIApp, metrics: Metrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id", "")
        request_id = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex[:16]
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        started = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).setdefault("X-Request-Id", request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            seconds = time.perf_counter() - started
            route = _route_template(scope)
            method = scope["method"]
            self.metrics.observe(method, route, status, seconds)
            emit = log.debug if scope["path"] in _QUIET_PATHS else log.info
            emit(
                "request",
                method=method,
                path=scope["path"],
                status=status,
                duration_ms=round(seconds * 1000),
                tenant_id=state.get("tenant_id"),
            )
            structlog.contextvars.clear_contextvars()


class BodyLimitMiddleware:
    """413 when the request body is over the limit: from ``Content-Length`` when the client sends
    one, and from the bytes actually read when it does not (chunked uploads). The streaming check
    raises while the route reads the body, so nothing is parsed, let alone written, past the
    limit; the error handler turns it into the same problem+json."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _too_large(self) -> str:
        return f"The request body is over {self.max_bytes // (1024 * 1024)} MiB."

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            length = Headers(scope=scope).get("content-length", "")
            if length.isdigit() and int(length) > self.max_bytes:
                response = build_problem(
                    Request(scope),
                    status=413,
                    slug="payload-too-large",
                    title="Payload too large",
                    detail=self._too_large(),
                    headers={"Connection": "close"},
                )
                await response(scope, receive, send)
                return
            received = 0

            async def counting_receive() -> Message:
                nonlocal received
                message = await receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > self.max_bytes:
                        raise HTTPException(413, detail=self._too_large())
                return message

            await self.app(scope, counting_receive, send)
            return
        await self.app(scope, receive, send)


class CorsMiddleware:
    """CORS for the plugin-less widget, which calls the core straight from a browser with the
    public key (``X-Search-Key``).

    * A preflight to ``/v1/search`` or ``/v1/answer`` is answered here, before authentication
      (a preflight carries no key). It grants nothing by itself.
    * A response to a request that carries ``X-Search-Key`` echoes the request's ``Origin``, so the
      widget can read errors too. There are no cookies and no credentialed mode: the key is the
      credential, and the registered-domain check on it is enforced in ``aisearch.auth``.
    * Plugin proxy traffic (server to server, bearer key) gets no CORS headers (ADR-0003).
    """

    PREFLIGHT_PATHS = frozenset({"/v1/search", "/v1/answer"})

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if not origin:
            await self.app(scope, receive, send)
            return

        if (
            scope["method"] == "OPTIONS"
            and scope["path"] in self.PREFLIGHT_PATHS
            and "access-control-request-method" in headers
        ):
            response = Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": "POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, X-Search-Key, X-Request-Id",
                    "Access-Control-Max-Age": "600",
                    "Vary": "Origin",
                },
            )
            await response(scope, receive, send)
            return

        if "x-search-key" not in headers:
            await self.app(scope, receive, send)
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out["Access-Control-Allow-Origin"] = origin
                out["Access-Control-Expose-Headers"] = "X-Request-Id, Retry-After"
                out.append("Vary", "Origin")
            await send(message)

        await self.app(scope, receive, send_with_cors)
