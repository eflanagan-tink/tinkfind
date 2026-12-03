"""Admin API: tenants and their keys. HTTP Basic, one account. NOT part of the public v1 contract
(left out of the OpenAPI schema); the CLI (``python -m aisearch.cli``) does the same locally.

The account is ``ADMIN_USERNAME`` / ``ADMIN_PASSWORD``. In ``APP_ENV=local`` they default to
``admin`` / ``admin``; in any other environment the app does not start unless a different password
is set (``aisearch.config.check_startup``). Key plaintexts are returned once, at creation or
rotation, and cannot be read back: listings show metadata only.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from aisearch.api.deps import ServicesDep
from aisearch.db import session_scope, utcnow
from aisearch.errors import UnauthorizedError
from aisearch.models import SUPPORTED_LOCALES
from aisearch.services import Services
from aisearch.tenants.keys import KeyKind
from aisearch.tenants.models import ApiKey, Tenant
from aisearch.tenants.service import IssuedKey, TenantService

_basic = HTTPBasic(auto_error=False, realm="aisearch-admin")


def _same(a: str, b: str) -> bool:
    """Constant-time comparison that does not leak the length."""
    return hmac.compare_digest(
        hashlib.sha256(a.encode()).digest(), hashlib.sha256(b.encode()).digest()
    )


def require_admin(
    services: ServicesDep,
    credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic)] = None,
) -> str:
    settings = services.settings
    expected_password = settings.admin_password_value()
    ok = credentials is not None and bool(expected_password)
    if credentials is not None:
        user_ok = _same(credentials.username, settings.admin_username)
        password_ok = _same(credentials.password, expected_password)
        ok = ok and user_ok and password_ok
    if not ok:
        raise UnauthorizedError(
            "Admin credentials are missing or invalid.",
            headers={"WWW-Authenticate": 'Basic realm="aisearch-admin"'},
        )
    return settings.admin_username


router = APIRouter(prefix="/admin", include_in_schema=False, dependencies=[Depends(require_admin)])


# --- Bodies ---


class TenantCreate(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    slug: str | None = None
    allowed_domains: list[str] = Field(default_factory=list)
    locales: list[str] = Field(default_factory=lambda: list(SUPPORTED_LOCALES))
    issue_public_key: bool = False


class TenantUpdate(BaseModel):
    name: str | None = None
    allowed_domains: list[str] | None = None
    locales: list[str] | None = None
    enabled: bool | None = None


class KeyCreate(BaseModel):
    kind: Literal["secret", "public"]
    label: str | None = Field(default=None, max_length=100)


class KeyRotate(BaseModel):
    kind: Literal["secret", "public"]
    grace_seconds: int = Field(default=0, ge=0, le=7 * 86400)
    label: str | None = Field(default=None, max_length=100)


class KeyOut(BaseModel):
    id: str
    kind: KeyKind
    label: str | None
    created_at: datetime
    revoked_at: datetime | None
    expires_at: datetime | None
    active: bool


class TenantOut(BaseModel):
    id: str
    slug: str
    name: str
    index_alias: str
    allowed_domains: list[str]
    locales: list[str]
    enabled: bool
    created_at: datetime
    keys: list[KeyOut]


class IssuedKeyOut(BaseModel):
    key_id: str
    kind: KeyKind
    key: str = Field(description="The key in clear. Shown this once; store it now.")


class TenantCreated(BaseModel):
    tenant: TenantOut
    secret_key: IssuedKeyOut
    public_key: IssuedKeyOut | None = None


def _key_out(key: ApiKey) -> KeyOut:
    return KeyOut(
        id=key.id,
        kind=key.kind,  # type: ignore[arg-type]
        label=key.label,
        created_at=key.created_at,
        revoked_at=key.revoked_at,
        expires_at=key.expires_at,
        active=key.is_active(utcnow()),
    )


def _tenant_out(tenant: Tenant, services: Services) -> TenantOut:
    return TenantOut(
        id=tenant.id,
        slug=tenant.slug,
        name=tenant.name,
        index_alias=f"{services.settings.index_prefix}-{tenant.slug}",
        allowed_domains=list(tenant.allowed_domains),
        locales=list(tenant.locales),
        enabled=tenant.enabled,
        created_at=tenant.created_at,
        keys=[_key_out(k) for k in tenant.keys],
    )


def _issued_out(issued: IssuedKey) -> IssuedKeyOut:
    return IssuedKeyOut(key_id=issued.key_id, kind=issued.kind, key=issued.plaintext)


# --- Routes (sync: they run in the thread pool, each in its own committed transaction) ----


@router.post("/tenants", status_code=201)
def create_tenant(body: TenantCreate, services: ServicesDep) -> TenantCreated:
    with session_scope(services.session_factory) as session:
        service = TenantService(session)
        tenant = service.create_tenant(
            body.name,
            slug=body.slug,
            allowed_domains=body.allowed_domains,
            locales=body.locales,
        )
        secret = service.issue_key(tenant.id, "secret")
        public = service.issue_key(tenant.id, "public") if body.issue_public_key else None
        return TenantCreated(
            tenant=_tenant_out(tenant, services),
            secret_key=_issued_out(secret),
            public_key=_issued_out(public) if public else None,
        )


@router.get("/tenants")
def list_tenants(services: ServicesDep) -> list[TenantOut]:
    with session_scope(services.session_factory) as session:
        return [_tenant_out(t, services) for t in TenantService(session).list_tenants()]


@router.get("/tenants/{ref}")
def get_tenant(ref: str, services: ServicesDep) -> TenantOut:
    with session_scope(services.session_factory) as session:
        return _tenant_out(TenantService(session).get_tenant(ref), services)


@router.patch("/tenants/{ref}")
def update_tenant(ref: str, body: TenantUpdate, services: ServicesDep) -> TenantOut:
    with session_scope(services.session_factory) as session:
        tenant = TenantService(session).update_tenant(
            ref,
            name=body.name,
            allowed_domains=body.allowed_domains,
            locales=body.locales,
            enabled=body.enabled,
        )
        return _tenant_out(tenant, services)


@router.post("/tenants/{ref}/keys", status_code=201)
def issue_key(ref: str, body: KeyCreate, services: ServicesDep) -> IssuedKeyOut:
    with session_scope(services.session_factory) as session:
        return _issued_out(TenantService(session).issue_key(ref, body.kind, label=body.label))


@router.post("/tenants/{ref}/keys/rotate", status_code=201)
def rotate_key(ref: str, body: KeyRotate, services: ServicesDep) -> IssuedKeyOut:
    with session_scope(services.session_factory) as session:
        issued = TenantService(session).rotate_key(
            ref, body.kind, grace_seconds=body.grace_seconds, label=body.label
        )
        return _issued_out(issued)


@router.delete("/tenants/{ref}/keys/{key_id}", status_code=204)
def revoke_key(ref: str, key_id: str, services: ServicesDep) -> Response:
    with session_scope(services.session_factory) as session:
        TenantService(session).revoke_key(ref, key_id)
    return Response(status_code=204)
