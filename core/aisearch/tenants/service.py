"""Tenant and key management. Used by the admin API and the CLI, and by request auth."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aisearch.db import utcnow
from aisearch.errors import AppError, NotFoundError, ValidationProblem
from aisearch.models import SUPPORTED_LOCALES
from aisearch.tenants.domains import normalize_domain
from aisearch.tenants.keys import (
    GeneratedKey,
    KeyKind,
    ParsedKey,
    generate_key,
    verify_secret,
)
from aisearch.tenants.models import ApiKey, Tenant

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")


class ConflictError(AppError):
    status, slug, title = 409, "conflict", "Conflict"


@dataclass(frozen=True, slots=True)
class IssuedKey:
    """A freshly created key. ``plaintext`` exists only here: hand it to the caller once."""

    key_id: str
    kind: KeyKind
    plaintext: str
    tenant_id: str


@dataclass(frozen=True, slots=True)
class ResolvedKey:
    api_key: ApiKey
    tenant: Tenant


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:41]
    return slug


def valid_slug(slug: str) -> bool:
    return _SLUG.fullmatch(slug) is not None


def _validation(pointer: str, detail: str) -> ValidationProblem:
    return ValidationProblem([{"pointer": pointer, "detail": detail}])


class TenantService:
    def __init__(self, session: Session) -> None:
        self.session = session

    # --- tenants ---------------------------------------------------------------

    def create_tenant(
        self,
        name: str,
        *,
        slug: str | None = None,
        allowed_domains: list[str] | None = None,
        locales: list[str] | None = None,
    ) -> Tenant:
        name = name.strip()
        if not name:
            raise _validation("/name", "Must not be empty.")
        slug = slug or slugify(name)
        if not valid_slug(slug):
            raise _validation("/slug", "Use 2 to 41 characters: a-z, 0-9 and '-'.")
        tenant = Tenant(
            id=f"ten_{secrets.token_hex(6)}",
            slug=slug,
            name=name,
            allowed_domains=self._domains(allowed_domains or []),
            locales=self._locales(locales or list(SUPPORTED_LOCALES)),
        )
        self.session.add(tenant)
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise ConflictError(f"A site with slug {slug!r} already exists.") from exc
        return tenant

    def list_tenants(self) -> list[Tenant]:
        return list(self.session.scalars(select(Tenant).order_by(Tenant.created_at, Tenant.id)))

    def enabled_domains(self) -> frozenset[str]:
        """The registered domains of every enabled site (entries as stored; ``*.`` for
        subdomains). Reads the one column, not the tenants."""
        rows = self.session.scalars(select(Tenant.allowed_domains).where(Tenant.enabled.is_(True)))
        return frozenset(domain for domains in rows for domain in domains)

    def get_tenant(self, ref: str) -> Tenant:
        """Look up by id (``ten_...``) or slug."""
        tenant = self.session.scalar(
            select(Tenant).where((Tenant.id == ref) | (Tenant.slug == ref))
        )
        if tenant is None:
            raise NotFoundError(f"No site {ref!r}.")
        return tenant

    def update_tenant(
        self,
        ref: str,
        *,
        name: str | None = None,
        allowed_domains: list[str] | None = None,
        locales: list[str] | None = None,
        enabled: bool | None = None,
    ) -> Tenant:
        tenant = self.get_tenant(ref)
        if name is not None:
            name = name.strip()
            if not name:
                raise _validation("/name", "Must not be empty.")
            tenant.name = name
        if allowed_domains is not None:
            tenant.allowed_domains = self._domains(allowed_domains)
        if locales is not None:
            tenant.locales = self._locales(locales)
        if enabled is not None:
            tenant.enabled = enabled
        self.session.flush()
        return tenant

    # --- keys ------------------------------------------------------------------

    def issue_key(self, ref: str, kind: KeyKind, *, label: str | None = None) -> IssuedKey:
        """Add a key. A site may hold several active keys (rotate is the usual way)."""
        tenant = self.get_tenant(ref)
        return self._add_key(tenant, generate_key(kind), label)

    def rotate_key(
        self, ref: str, kind: KeyKind, *, grace_seconds: int = 0, label: str | None = None
    ) -> IssuedKey:
        """Issue a new key of ``kind`` and retire the active ones. With ``grace_seconds`` the
        old keys keep working that long, so a plugin can be updated without downtime."""
        tenant = self.get_tenant(ref)
        now = utcnow()
        issued = self._add_key(tenant, generate_key(kind), label)
        for key in tenant.keys:
            if key.kind == kind and key.id != issued.key_id and key.is_active(now):
                if grace_seconds > 0:
                    # Never extend a key that is already due to expire sooner (an earlier grace).
                    retire_at = now + timedelta(seconds=grace_seconds)
                    if key.expires_at is None or key.expires_at > retire_at:
                        key.expires_at = retire_at
                else:
                    key.revoked_at = now
        self.session.flush()
        return issued

    def revoke_key(self, ref: str, key_id: str) -> ApiKey:
        tenant = self.get_tenant(ref)
        key = next((k for k in tenant.keys if k.id == key_id), None)
        if key is None:
            raise NotFoundError(f"No key {key_id!r} on site {tenant.slug!r}.")
        if key.revoked_at is None:
            key.revoked_at = utcnow()
            self.session.flush()
        return key

    def resolve_key(self, parsed: ParsedKey, *, now: datetime | None = None) -> ResolvedKey | None:
        """The active key and tenant for a presented key, or None. Checks the secret in
        constant time, the key's kind, revocation and expiry."""
        now = now or utcnow()
        key = self.session.get(ApiKey, parsed.key_id)
        ok = verify_secret(parsed.secret, key.key_hash if key else None)
        if key is None or not ok or key.kind != parsed.kind or not key.is_active(now):
            return None
        return ResolvedKey(api_key=key, tenant=key.tenant)

    # --- internals -------------------------------------------------------------

    def _add_key(self, tenant: Tenant, generated: GeneratedKey, label: str | None) -> IssuedKey:
        self.session.add(
            ApiKey(
                id=generated.key_id,
                tenant_id=tenant.id,
                kind=generated.kind,
                key_hash=generated.key_hash,
                label=label,
            )
        )
        self.session.flush()
        self.session.refresh(tenant)
        return IssuedKey(generated.key_id, generated.kind, generated.plaintext, tenant.id)

    @staticmethod
    def _domains(values: list[str]) -> list[str]:
        try:
            return sorted({normalize_domain(v) for v in values})
        except ValueError as exc:
            raise _validation("/allowed_domains", str(exc)) from exc

    @staticmethod
    def _locales(values: list[str]) -> list[str]:
        unknown = [v for v in values if v not in SUPPORTED_LOCALES]
        if unknown or not values:
            raise _validation(
                "/locales", f"Must be a non-empty list of: {', '.join(SUPPORTED_LOCALES)}."
            )
        return sorted(set(values))
