"""Pure ASGI middleware. Not ``BaseHTTPMiddleware``: that wraps and buffers responses, which
breaks the unbuffered SSE stream of ``/v1/answer``.

Order, outermost first: :class:`RequestContextMiddleware`, :class:`CorsMiddleware`,
:class:`BodyLimitMiddleware`, then the app.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Iterable

import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aisearch.api.deps import PUBLIC_KEY_PATHS
from aisearch.api.origins import OriginPolicy
from aisearch.api.problems import build_problem
from aisearch.logconfig import get_logger
from aisearch.metrics import Metrics

log = get_logger("aisearch.request")

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_QUIET_PATHS = frozenset({"/health", "/ready", "/metrics", "/v1/health"})


def _route_template(scope: Scope) -> str:
    """The matched route as a template (``/v1/documents/{id}``), so metric labels stay bounded.
    It is the route's own path format, whatever the parameter values are, behind the prefix of the
    router the route was included with (``/v1``), which the route itself does not know: that is
    what is left of the request path once the route's part is taken off its end. ``unmatched``
    for 404s."""
    route = scope.get("route")
    template = getattr(route, "path_format", None)
    if not template:
        return "unmatched"
    path: str = scope["path"]
    try:
        own = template.format(**(scope.get("path_params") or {}))
    except (KeyError, IndexError, ValueError):
        return str(template)
    prefix = path[: len(path) - len(own)] if path.endswith(own) else ""
    return f"{prefix}{template}"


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


def _size(count: int) -> str:
    mib, rest = divmod(count, 1024 * 1024)
    return f"{mib} MiB" if mib and not rest else f"{count / 1024:g} KiB"


class BodyLimitMiddleware:
    """413 when the request body is over the limit: from ``Content-Length`` when the client sends
    one, and from the bytes actually read when it does not (chunked uploads). The streaming check
    raises while the route reads the body, so nothing is parsed, let alone written, past the
    limit; the error handler turns it into the same problem+json.

    The limit is ``max_bytes`` on ``large_routes``, the ``(method, path template)`` of the routes
    that carry documents, and ``small_max_bytes`` on every other route."""

    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        small_max_bytes: int,
        large_routes: Iterable[tuple[str, str]],
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.small_max_bytes = small_max_bytes
        self.large_routes = [(method, compile_path(path)[0]) for method, path in large_routes]

    def _limit_for(self, scope: Scope) -> int:
        method, path = scope["method"], scope["path"]
        if any(method == m and pattern.match(path) for m, pattern in self.large_routes):
            return self.max_bytes
        return self.small_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit_for(scope)
        too_large = f"The request body is over {_size(limit)}."
        length = Headers(scope=scope).get("content-length", "")
        if length.isdigit() and int(length) > limit:
            response = build_problem(
                Request(scope),
                status=413,
                slug="payload-too-large",
                title="Payload too large",
                detail=too_large,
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
                if received > limit:
                    raise HTTPException(413, detail=too_large)
            return message

        await self.app(scope, counting_receive, send)


class CorsMiddleware:
    """CORS for the plugin-less widget, which calls the core straight from a browser with the
    public key (``X-Search-Key``). Only origins the :class:`~aisearch.api.origins.OriginPolicy`
    allows (a registered domain of an enabled site) get CORS headers.

    * A preflight to a public-key path (``PUBLIC_KEY_PATHS``) is answered here, before
      authentication (a preflight carries no key). From an allowed origin it carries the allow
      headers; from any other it is a bare 204, which the browser treats as a refusal.
    * A response to a request that carries ``X-Search-Key`` from an allowed origin echoes that
      ``Origin``, so the widget can read errors too. There are no cookies and no credentialed
      mode: the key is the credential, and the registered-domain check on it is enforced in
      ``aisearch.auth``.
    * Plugin proxy traffic (server to server, bearer key) gets no CORS headers (ADR-0003).
    """

    def __init__(self, app: ASGIApp, origins: OriginPolicy) -> None:
        self.app = app
        self.origins = origins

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
            and scope["path"] in PUBLIC_KEY_PATHS
            and "access-control-request-method" in headers
        ):
            answer = {"Vary": "Origin"}
            if await self.origins.allows(origin):
                answer |= {
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": "POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, X-Search-Key, X-Request-Id",
                    "Access-Control-Max-Age": "600",
                }
            await Response(status_code=204, headers=answer)(scope, receive, send)
            return

        if "x-search-key" not in headers or not await self.origins.allows(origin):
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
