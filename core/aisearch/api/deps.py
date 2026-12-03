"""FastAPI dependencies: the wired services and the authentication of each endpoint.

Use ``SecretPrincipal`` (or ``BulkPrincipal``) on write endpoints and ``SearchPrincipal`` or
``AnswerPrincipal`` on the read endpoints. They authenticate (401 or 403), then apply the rate
limits (429), and return the :class:`~aisearch.auth.Principal`, all before the request body is
validated. The read ones then check the body's ``locale`` against the site's (422).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from aisearch.api.schemas import AnswerRequest, SearchRequest
from aisearch.auth import Principal, authenticate
from aisearch.db import session_scope
from aisearch.ratelimit.identity import resolve_visitor_ip
from aisearch.ratelimit.policy import Endpoint
from aisearch.services import Services

# auto_error=False: our own 401 (problem+json) is raised in authenticate(). The two schemes
# are declared here so they appear in the generated OpenAPI.
_bearer = HTTPBearer(auto_error=False, scheme_name="siteKey", description="Secret site key.")
_search_key = APIKeyHeader(
    name="X-Search-Key",
    auto_error=False,
    scheme_name="publicKey",
    description="Search-only public key (plugin-less sites).",
)


def get_services(request: Request) -> Services:
    return request.app.state.services  # type: ignore[no-any-return]


ServicesDep = Annotated[Services, Depends(get_services)]


async def _principal(
    request: Request,
    services: Services,
    credentials: HTTPAuthorizationCredentials | None,
    search_key: str | None,
    *,
    allow_public: bool,
    endpoint: Endpoint | None,
) -> Principal:
    def resolve() -> Principal:
        # The session lives only for the lookup, so a long SSE stream never holds a connection.
        with session_scope(services.session_factory) as session:
            return authenticate(
                session,
                bearer_token=credentials.credentials if credentials else None,
                search_key=search_key,
                origin=request.headers.get("origin"),
                referer=request.headers.get("referer"),
                index_prefix=services.settings.index_prefix,
                allow_public=allow_public,
            )

    principal = await run_in_threadpool(resolve)
    request.state.tenant_id = principal.tenant_id  # for the request log line
    if endpoint is not None:
        visitor_ip = resolve_visitor_ip(
            principal.scope,
            request.headers.get("x-end-user-ip"),
            request.client.host if request.client else None,
        )
        await services.policy.enforce(endpoint, principal, visitor_ip)
    return principal


def _authenticated(*, allow_public: bool, endpoint: Endpoint | None) -> Callable[..., Any]:
    """A dependency that authenticates (401, 403) and applies the rate limits of ``endpoint``
    (429), before the request body is validated. The two key schemes are declared as
    parameters so they appear in the generated OpenAPI."""

    async def dependency(
        request: Request,
        services: ServicesDep,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)] = None,
        search_key: Annotated[str | None, Security(_search_key)] = None,
    ) -> Principal:
        return await _principal(
            request,
            services,
            credentials,
            search_key,
            allow_public=allow_public,
            endpoint=endpoint,
        )

    return dependency


# The paths a public key may call, and so the only ones CORS preflights are answered for.
PUBLIC_KEY_PATHS = frozenset({"/v1/search", "/v1/answer"})

# Secret site key only (writes, deletes, reindex): a valid public key gets 403. Bulk adds the
# per-site ingestion limit.
SecretPrincipal = Annotated[Principal, Depends(_authenticated(allow_public=False, endpoint=None))]
BulkPrincipal = Annotated[Principal, Depends(_authenticated(allow_public=False, endpoint="bulk"))]
# Secret key (from the plugin proxy) or public key (from an allowed origin), with the limits of
# the endpoint.
_search_auth = _authenticated(allow_public=True, endpoint="search")
_answer_auth = _authenticated(allow_public=True, endpoint="answer")


async def _search_principal(
    principal: Annotated[Principal, Depends(_search_auth)], body: SearchRequest
) -> Principal:
    principal.require_locale(body.locale)  # 422 when the site does not serve the locale
    return principal


async def _answer_principal(
    principal: Annotated[Principal, Depends(_answer_auth)], body: AnswerRequest
) -> Principal:
    principal.require_locale(body.locale)
    return principal


# The read endpoints also check the request's locale against the site's, here, so a handler
# cannot skip it. Authentication still runs before the body is validated.
SearchPrincipal = Annotated[Principal, Depends(_search_principal)]
AnswerPrincipal = Annotated[Principal, Depends(_answer_principal)]
