"""FastAPI dependencies: the wired services and the authentication of each endpoint.

Use ``Depends(secret_principal)`` on write endpoints and ``Depends(search_principal)`` or
``Depends(answer_principal)`` on the read endpoints. They authenticate (401 or 403), then apply
the rate limits (429), and return the :class:`~aisearch.auth.Principal`, all before the request
body is validated.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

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


async def secret_principal(
    request: Request,
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)] = None,
    search_key: Annotated[str | None, Security(_search_key)] = None,
) -> Principal:
    """Secret site key only (writes, deletes, reindex). A valid public key gets 403."""
    return await _principal(
        request, services, credentials, search_key, allow_public=False, endpoint=None
    )


async def bulk_principal(
    request: Request,
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)] = None,
    search_key: Annotated[str | None, Security(_search_key)] = None,
) -> Principal:
    """Secret site key only, plus the per-site ingestion limit."""
    return await _principal(
        request, services, credentials, search_key, allow_public=False, endpoint="bulk"
    )


async def search_principal(
    request: Request,
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)] = None,
    search_key: Annotated[str | None, Security(_search_key)] = None,
) -> Principal:
    """Secret key (from the plugin proxy) or public key (from an allowed origin); search limits."""
    return await _principal(
        request, services, credentials, search_key, allow_public=True, endpoint="search"
    )


async def answer_principal(
    request: Request,
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)] = None,
    search_key: Annotated[str | None, Security(_search_key)] = None,
) -> Principal:
    """Same as search, with the answer limits."""
    return await _principal(
        request, services, credentials, search_key, allow_public=True, endpoint="answer"
    )


SecretPrincipal = Annotated[Principal, Depends(secret_principal)]
BulkPrincipal = Annotated[Principal, Depends(bulk_principal)]
SearchPrincipal = Annotated[Principal, Depends(search_principal)]
AnswerPrincipal = Annotated[Principal, Depends(answer_principal)]
