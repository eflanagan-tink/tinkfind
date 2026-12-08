"""Who is calling, and what may they do? (docs/api/openapi.yaml, "Authentication".)

* **Secret site key**, ``Authorization: Bearer aisk_...``: any endpoint of its own site.
* **Public key**, ``X-Search-Key: aipk_...``: ``/v1/search`` and ``/v1/answer`` only, and only
  from a browser whose ``Origin`` (or ``Referer`` when there is no ``Origin``) is one of the
  site's registered domains.

Status codes: a missing, unknown, revoked or misplaced key is 401 (a public key as a bearer
token and a secret key in ``X-Search-Key`` are both misplaced). A valid public key on another
endpoint, or from another origin, is 403. A domain restriction is not authentication: a
non-browser client can send any Origin. That is why public-key sites are search-only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session

from aisearch.errors import ForbiddenError, UnauthorizedError, ValidationProblem
from aisearch.models import SiteRef
from aisearch.tenants.domains import host_allowed, origin_host
from aisearch.tenants.keys import KeyKind, parse_key
from aisearch.tenants.service import TenantService

Scope = Literal["secret", "public"]


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated site and how it authenticated. Built once per request."""

    tenant_id: str
    slug: str
    index_alias: str
    locales: tuple[str, ...]
    key_id: str
    scope: Scope
    allowed_domains: tuple[str, ...] = ()

    @property
    def is_secret(self) -> bool:
        return self.scope == "secret"

    @property
    def site(self) -> SiteRef:
        """The site as the index, ingestion and retrieval interfaces address it."""
        return SiteRef(
            self.tenant_id, self.slug, self.index_alias, self.locales, self.allowed_domains
        )

    def require_locale(self, locale: str, pointer: str = "/locale") -> None:
        """422 if the site is not configured for ``locale``."""
        if self.locales and locale not in self.locales:
            raise ValidationProblem(
                [{"pointer": pointer, "detail": f"This site accepts: {', '.join(self.locales)}."}]
            )


def _reject_misplaced(kind: KeyKind, expected: KeyKind, where: str) -> None:
    if kind != expected:
        raise UnauthorizedError(f"A {kind} key cannot be presented in {where}.")


def authenticate(
    session: Session,
    *,
    bearer_token: str | None,
    search_key: str | None,
    origin: str | None,
    referer: str | None,
    index_prefix: str,
    allow_public: bool,
) -> Principal:
    """Resolve the request's credentials. ``allow_public`` is True only on search and answer.

    ``bearer_token`` is the token of an ``Authorization: Bearer`` header. If both credentials
    are sent, the bearer token is the one judged."""
    service = TenantService(session)

    if bearer_token:
        parsed = parse_key(bearer_token)
        if parsed is None:
            raise UnauthorizedError()
        _reject_misplaced(parsed.kind, "secret", "the Authorization header")
        scope: Scope = "secret"
    elif search_key:
        parsed = parse_key(search_key)
        if parsed is None:
            raise UnauthorizedError()
        _reject_misplaced(parsed.kind, "public", "X-Search-Key")
        scope = "public"
    else:
        raise UnauthorizedError()

    resolved = service.resolve_key(parsed)
    if resolved is None:
        raise UnauthorizedError()
    tenant = resolved.tenant

    if scope == "public":
        if not allow_public:
            raise ForbiddenError("The public key cannot be used on this endpoint.")
        host = origin_host(origin) if origin is not None else origin_host(referer)
        if not host_allowed(host, list(tenant.allowed_domains)):
            raise ForbiddenError("This origin is not one of the site's registered domains.")
    if not tenant.enabled:
        raise ForbiddenError("This site is disabled.")

    return Principal(
        tenant_id=tenant.id,
        slug=tenant.slug,
        index_alias=f"{index_prefix}-{tenant.slug}",
        locales=tuple(tenant.locales),
        key_id=resolved.api_key.id,
        scope=scope,
        allowed_domains=tuple(tenant.allowed_domains),
    )
