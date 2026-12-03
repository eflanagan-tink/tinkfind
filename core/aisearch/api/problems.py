"""RFC 9457 Problem Details: one shape for every error, and the handlers that produce it."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from aisearch.errors import PROBLEM_URN_PREFIX, AppError
from aisearch.logconfig import get_logger

log = get_logger(__name__)

PROBLEM_MEDIA_TYPE = "application/problem+json"

# Starlette-level HTTP errors (unknown route, wrong method, ...) mapped onto the contract's slugs.
_STATUS_PROBLEMS: dict[int, tuple[str, str]] = {
    400: ("bad-request", "Bad request"),
    401: ("unauthorized", "Unauthorized"),
    403: ("forbidden", "Forbidden"),
    404: ("not-found", "Not found"),
    405: ("method-not-allowed", "Method not allowed"),
    413: ("payload-too-large", "Payload too large"),
    422: ("validation-error", "Validation error"),
    429: ("rate-limited", "Too many requests"),
    503: ("unavailable", "Service unavailable"),
}


def request_path(request: Request) -> str:
    """The path as the client sent it (``:`` still percent-encoded), without the query string,
    which may carry personal data."""
    raw = request.scope.get("raw_path")
    return raw.decode("latin-1") if raw else request.url.path


def build_problem(
    request: Request,
    *,
    status: int,
    slug: str,
    title: str,
    detail: str | None = None,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    body: dict[str, Any] = {"type": f"{PROBLEM_URN_PREFIX}{slug}", "title": title, "status": status}
    if detail:
        body["detail"] = detail
    body["instance"] = request_path(request)
    if request_id:
        body["request_id"] = request_id
    if extra:
        body.update(extra)
    response_headers = dict(headers or {})
    if request_id:
        response_headers.setdefault("X-Request-Id", request_id)
    return JSONResponse(
        body, status_code=status, media_type=PROBLEM_MEDIA_TYPE, headers=response_headers
    )


def _pointer(location: tuple[Any, ...]) -> str:
    """JSON Pointer for a pydantic error location. Body fields point into the body
    (``/filters/type/0``); other sources are prefixed with where they came from
    (``/query/limit``, ``/header/x-end-user-ip``)."""
    parts = [str(p) for p in location]
    if parts and parts[0] == "body":
        parts = parts[1:]
    return "/" + "/".join(p.replace("~", "~0").replace("/", "~1") for p in parts)


def _clean(message: str) -> str:
    return message.removeprefix("Value error, ")


async def handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    if exc.status >= 500:
        log.error("app_error", error_type=type(exc).__name__, status=exc.status)
    return build_problem(
        request,
        status=exc.status,
        slug=exc.slug,
        title=exc.title,
        detail=exc.detail,
        headers=exc.headers,
        extra=exc.extra,
    )


async def handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = exc.errors()
    # Never echo `input`: it can be the visitor's query text.
    if any(e.get("type") == "json_invalid" for e in errors):
        return build_problem(
            request,
            status=400,
            slug="bad-request",
            title="Bad request",
            detail="The request body is not valid JSON.",
        )
    return build_problem(
        request,
        status=422,
        slug="validation-error",
        title="Validation error",
        detail="One or more fields are invalid.",
        extra={
            "errors": [
                {"pointer": _pointer(tuple(e["loc"])), "detail": _clean(str(e["msg"]))}
                for e in errors
            ]
        },
    )


async def handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    slug, title = _STATUS_PROBLEMS.get(exc.status_code, ("error", "Error"))
    detail = exc.detail if isinstance(exc.detail, str) and exc.detail != title else None
    return build_problem(
        request,
        status=exc.status_code,
        slug=slug,
        title=title,
        detail=detail,
        headers=dict(exc.headers or {}),
    )


async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_exception", error_type=type(exc).__name__, exc_info=exc)
    return build_problem(
        request,
        status=500,
        slug="internal-error",
        title="Internal error",
        detail="The request could not be completed.",
    )


def register_problem_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, handle_app_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_exception)
    app.add_exception_handler(Exception, handle_unexpected)
