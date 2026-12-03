"""Application errors. Every API error is an :class:`AppError` rendered as RFC 9457.

Routes and services raise these; one handler (``aisearch.api.problems``) turns
them into ``application/problem+json``. The ``slug`` becomes the problem type
``urn:tink:ai-search:problem:<slug>`` (see ``docs/api/openapi.yaml``).
"""

from __future__ import annotations

from typing import Any

PROBLEM_URN_PREFIX = "urn:tink:ai-search:problem:"


class ConfigError(RuntimeError):
    """The service is misconfigured. Raised at startup so the process refuses to run."""


class AppError(Exception):
    """Base class of every error the API reports as a Problem Details body."""

    status: int = 500
    slug: str = "internal-error"
    title: str = "Internal error"

    def __init__(
        self,
        detail: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or self.title)
        self.detail = detail
        self.headers = headers or {}
        self.extra = extra or {}

    @property
    def type_uri(self) -> str:
        return f"{PROBLEM_URN_PREFIX}{self.slug}"


class BadRequestError(AppError):
    status, slug, title = 400, "bad-request", "Bad request"


class UnauthorizedError(AppError):
    status, slug, title = 401, "unauthorized", "Unauthorized"

    def __init__(self, detail: str | None = None, **kwargs: Any) -> None:
        super().__init__(detail or "The API key is missing or invalid.", **kwargs)
        self.headers.setdefault("WWW-Authenticate", "Bearer")


class ForbiddenError(AppError):
    status, slug, title = 403, "forbidden", "Forbidden"


class NotFoundError(AppError):
    status, slug, title = 404, "not-found", "Not found"


class GenerationCompletedError(AppError):
    status, slug, title = 409, "generation-completed", "Generation already completed"


class PayloadTooLargeError(AppError):
    status, slug, title = 413, "payload-too-large", "Payload too large"


class ValidationProblem(AppError):
    """422 with field-level ``errors`` (``pointer`` is a JSON Pointer into the body)."""

    status, slug, title = 422, "validation-error", "Validation error"

    def __init__(self, errors: list[dict[str, str]], detail: str | None = None) -> None:
        super().__init__(detail or "One or more fields are invalid.", extra={"errors": errors})


class RateLimitedError(AppError):
    status, slug, title = 429, "rate-limited", "Too many requests"

    def __init__(self, detail: str, retry_after: int) -> None:
        super().__init__(detail, headers={"Retry-After": str(max(1, retry_after))})


class NotImplementedYetError(AppError):
    """Endpoint registered and authenticated, behaviour not built yet (foundation stage)."""

    status, slug, title = 501, "not-implemented", "Not implemented"

    def __init__(self, operation: str) -> None:
        super().__init__(f"{operation} is not implemented yet.")


class UnavailableError(AppError):
    status, slug, title = 503, "unavailable", "Service unavailable"


class IndexMismatchError(UnavailableError):
    """The site's index holds vectors of another embedding model or dimension than the one
    configured. Never mix models in one index: re-embed into a new index and switch the alias.
    Reported as a 503 (the client did nothing wrong); the operator reads the log."""
