"""Read-only integrity checks of the tenant store and the site indexes (``tenant check``).

The service validates what it writes; these checks look for what got in another way (a hand
edit, a restore, a change of configuration) and report it. Nothing is repaired.

The JSON columns are read as text and parsed here, so that a value the ORM could not load is a
finding rather than a crash.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, get_args

from sqlalchemy import Text, select, type_coerce
from sqlalchemy.orm import Session

from aisearch.backends.elasticsearch import SCHEMA_VERSION
from aisearch.db import utcnow
from aisearch.errors import NotFoundError
from aisearch.interfaces import Inspectable
from aisearch.models import SUPPORTED_LOCALES, SiteRef
from aisearch.tenants.domains import host_allowed, normalize_domain, origin_host
from aisearch.tenants.keys import KeyKind
from aisearch.tenants.models import ApiKey, Tenant
from aisearch.tenants.service import valid_slug

Severity = Literal["error", "warning"]

_KEY_HASH = re.compile(r"[0-9a-f]{64}")
# A slug outside this set could change the meaning of a request path ("*", "/", "?"), and no
# index can have been created for most of them: such a site's index is not queried.
_QUERYABLE_SLUG = re.compile(r"[a-z0-9._-]+")
_SCAN_BATCH = 500
_EXAMPLES = 3


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    code: str
    site: str | None  # the slug; None when the finding belongs to no site
    detail: str


@dataclass(frozen=True, slots=True)
class _StoredSite:
    id: str
    slug: str
    enabled: bool
    domains: object  # as stored: a list of strings unless someone edited the row
    locales: object


def _json(stored: object) -> object:
    """The value of a JSON column read as text. Text that is not JSON is returned as it is (so
    never as a list); anything but text (NULL, a number) is already the value."""
    if not isinstance(stored, str | bytes):
        return stored
    try:
        return json.loads(stored)
    except ValueError:
        return stored


def _stored_sites(session: Session, ref: str | None) -> list[_StoredSite]:
    query = select(
        Tenant.id,
        Tenant.slug,
        Tenant.enabled,
        type_coerce(Tenant.allowed_domains, Text),
        type_coerce(Tenant.locales, Text),
    ).order_by(Tenant.slug)
    if ref is not None:
        query = query.where((Tenant.id == ref) | (Tenant.slug == ref))
    sites = [
        _StoredSite(tenant_id, str(slug), enabled, _json(domains), _json(locales))
        for tenant_id, slug, enabled, domains, locales in session.execute(query)
    ]
    if ref is not None and not sites:
        raise NotFoundError(f"No site {ref!r}.")
    return sites


def _strings(value: object) -> tuple[str, ...]:
    return tuple(v for v in value if isinstance(v, str)) if isinstance(value, list) else ()


def site_refs(session: Session, index_prefix: str, ref: str | None = None) -> list[SiteRef]:
    """The sites as :func:`check_indexes` takes them. Of a damaged domain or locale list only
    the strings are kept (:func:`check_store` reports the damage)."""
    return [
        SiteRef(
            site.id,
            site.slug,
            f"{index_prefix}-{site.slug}",
            _strings(site.locales),
            _strings(site.domains),
        )
        for site in _stored_sites(session, ref)
    ]


# --- the tenant store ---


def _domain_problem(value: object) -> str | None:
    if not isinstance(value, str):
        return f"{value!r} is not a string"
    try:
        normalized = normalize_domain(value)
    except ValueError:
        return f"{value!r} is not a valid domain name"
    return None if normalized == value else f"{value!r} should be stored as {normalized!r}"


def _check_site(site: _StoredSite) -> list[Finding]:
    problems: list[tuple[str, str]] = []
    if not valid_slug(site.slug):
        problems.append(("slug-invalid", f"{site.slug!r} is not a valid slug"))
    if isinstance(site.domains, list):
        problems += [("domain-invalid", p) for v in site.domains if (p := _domain_problem(v))]
    else:
        problems.append(("domain-invalid", f"the domains are not a list: {site.domains!r}"))
    if not isinstance(site.locales, list):
        problems.append(("locale-invalid", f"the locales are not a list: {site.locales!r}"))
    elif not site.locales:
        problems.append(("locale-invalid", "the site has no locale"))
    else:
        problems += [
            ("locale-invalid", f"{v!r} is not a supported locale")
            for v in site.locales
            if v not in SUPPORTED_LOCALES
        ]
    return [Finding("error", code, site.slug, detail) for code, detail in problems]


def check_store(session: Session, ref: str | None = None) -> list[Finding]:
    """Findings in the tenant and key tables, of one site (id or slug) or of all of them, the
    keys without a site included. Raises :class:`NotFoundError` for an unknown ``ref``. A key
    hash is never part of a finding, nor is a bad ``kind`` (it could hold a misplaced hash)."""
    sites = {site.id: site for site in _stored_sites(session, ref)}
    findings = [finding for site in sites.values() for finding in _check_site(site)]

    keys = select(ApiKey)
    if ref is not None:
        keys = keys.where(ApiKey.tenant_id.in_(sites))
    now = utcnow()
    with_secret: set[str] = set()
    for key in session.scalars(keys.order_by(ApiKey.tenant_id, ApiKey.id)):
        site = sites.get(key.tenant_id)
        slug = site.slug if site else None
        if site is None:
            detail = f"key {key.id} belongs to tenant {key.tenant_id!r}, which does not exist"
            findings.append(Finding("error", "key-orphan", None, detail))
        if key.kind not in get_args(KeyKind):
            detail = f"key {key.id}: the kind is neither 'secret' nor 'public'"
            findings.append(Finding("error", "key-malformed", slug, detail))
        if not (isinstance(key.key_hash, str) and _KEY_HASH.fullmatch(key.key_hash)):
            detail = f"key {key.id}: the stored hash is not 64 lowercase hex characters"
            findings.append(Finding("error", "key-malformed", slug, detail))
        if key.kind == "secret" and key.is_active(now):
            with_secret.add(key.tenant_id)

    findings += [
        Finding("warning", "no-active-secret", site.slug, "enabled, with no active secret key")
        for site in sites.values()
        if site.enabled and site.id not in with_secret
    ]
    return findings


# --- the indexes ---


@dataclass(slots=True)
class _Tally:
    """Bad chunks of one kind: how many, and the first few documents they belong to."""

    chunks: int = 0
    documents: list[str] = field(default_factory=list)

    def add(self, document_id: str) -> None:
        self.chunks += 1
        if len(self.documents) < _EXAMPLES and document_id not in self.documents:
            self.documents.append(document_id)


async def _check_chunks(
    backend: Inspectable, site: SiteRef, indexes: Sequence[str]
) -> list[Finding]:
    """Chunks the ingestion rules would now refuse (:func:`aisearch.ingestion.service.prepare`:
    a site without domains or locales does not restrict them)."""
    hosts, locales = _Tally(), _Tally()
    for index in indexes:  # one by one: a sort across indexes could skip tied chunks
        async for rows in backend.scan_chunks(index, batch_size=_SCAN_BATCH):
            for _, stored in rows:
                document_id = str(stored.get("doc_id"))
                if site.allowed_domains:
                    url = stored.get("url")
                    host = origin_host(url) if isinstance(url, str) else None
                    if not host_allowed(host, site.allowed_domains):
                        hosts.add(document_id)
                if site.locales and stored.get("locale") not in site.locales:
                    locales.add(document_id)
    return [
        Finding(
            "error",
            code,
            site.slug,
            f"{tally.chunks} chunk(s) {what}, e.g. in {', '.join(tally.documents)}",
        )
        for code, what, tally in (
            ("chunk-host", "with a URL outside the site's domains", hosts),
            ("chunk-locale", "in a locale the site does not have", locales),
        )
        if tally.chunks
    ]


def _named_for(index: str, alias: str) -> bool:
    """Whether the name alone makes ``index`` the site's: its generations, or one of its chunk
    indexes (any model, so those kept for a rollback too). Not a prefix match on the alias:
    ``foo`` must not claim the indexes of ``foo-bar``."""
    return index == f"{alias}-generations" or index.startswith(f"{alias}-v{SCHEMA_VERSION}-")


async def check_indexes(
    backend: Inspectable,
    sites: Sequence[SiteRef],
    prefix: str,
    model_version: str,
    *,
    chunks: bool = False,
    orphans: bool = True,
) -> list[Finding]:
    """Findings in the indexes of ``sites``. ``orphans`` also reports the ``<prefix>-*`` indexes
    of no site: only meaningful when ``sites`` is every site. ``chunks`` reads every chunk."""
    findings: list[Finding] = []
    behind_alias: set[str] = set()
    for site in sites:
        if not _QUERYABLE_SLUG.fullmatch(site.slug):
            continue
        indexes = await backend.alias_indexes(site)
        behind_alias.update(indexes)
        if not indexes:
            detail = f"no alias {site.index_alias} (normal before the first ingestion)"
            findings.append(Finding("warning", "alias-missing", site.slug, detail))
        elif len(indexes) > 1:
            detail = f"{site.index_alias} points at several indexes: {', '.join(indexes)}"
            findings.append(Finding("error", "alias-multi", site.slug, detail))
        for index in indexes:
            recorded = await backend.index_model_version(index)
            if recorded != model_version:
                detail = f"{index} records model {recorded!r}, the configured is {model_version!r}"
                findings.append(Finding("error", "index-model", site.slug, detail))
        if chunks:
            findings += await _check_chunks(backend, site, indexes)
    if orphans:
        findings += [
            Finding("warning", "index-orphan", None, f"{index} belongs to no site")
            for index in await backend.list_indexes(f"{prefix}-*")
            if index not in behind_alias
            and not any(_named_for(index, site.index_alias) for site in sites)
        ]
    return findings
