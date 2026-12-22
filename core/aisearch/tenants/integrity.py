"""Read-only integrity checks of the tenant store and the site indexes (``tenant check``).

The service validates what it writes; these checks look for what got in another way (a hand
edit, a restore, a change of configuration) and report it. Nothing is repaired.

The JSON and date columns are read as stored and parsed here, so that a value the ORM could not
load is a finding rather than a crash.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, get_args

from sqlalchemy import Text, select, type_coerce
from sqlalchemy.orm import Session

from aisearch.db import UTCDateTime, utcnow
from aisearch.errors import NotFoundError, UnavailableError
from aisearch.interfaces import Inspectable
from aisearch.models import SUPPORTED_LOCALES, SiteRef
from aisearch.tenants.domains import normalize_domain
from aisearch.tenants.keys import KeyKind, is_key_hash
from aisearch.tenants.models import ApiKey, Tenant
from aisearch.tenants.service import valid_slug

Severity = Literal["error", "warning"]

# A slug outside this set could change the meaning of a request path ("*", "/", "?"), and no
# index can have been created for most of them: such a site's index is not queried.
_QUERYABLE_SLUG = re.compile(r"[a-z0-9._-]+")
_SCAN_BATCH = 500
_SCAN_FIELDS = ("doc_id", "url", "locale")
_EXAMPLES = 3
_SITE_DATES = ("created_at", "updated_at")
_KEY_DATES = ("created_at", "revoked_at", "expires_at")


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    code: str
    site: str | None  # the slug; None when the finding belongs to no site
    detail: str


@dataclass(frozen=True, slots=True)
class StoredSite:
    """A tenant row as :func:`load_sites` reads it."""

    id: str
    slug: str
    enabled: bool
    domains: object  # as stored: a list of strings unless someone edited the row
    locales: object
    created_at: object  # as stored: see _moment
    updated_at: object


def _json(stored: object) -> object:
    """The value of a JSON column read as text. Text that is not JSON is returned as it is (so
    never as a list); anything but text (NULL, a number) is already the value."""
    if not isinstance(stored, str | bytes):
        return stored
    try:
        return json.loads(stored)
    except ValueError:
        return stored


def load_sites(session: Session, ref: str | None = None) -> list[StoredSite]:
    """One site (id or slug) or all of them, by slug. Raises :class:`NotFoundError` for an
    unknown ``ref``."""
    query = select(
        Tenant.id,
        Tenant.slug,
        Tenant.enabled,
        type_coerce(Tenant.allowed_domains, Text),
        type_coerce(Tenant.locales, Text),
        *(type_coerce(getattr(Tenant, name), Text) for name in _SITE_DATES),
    ).order_by(Tenant.slug)
    if ref is not None:
        query = query.where((Tenant.id == ref) | (Tenant.slug == ref))
    sites = [
        StoredSite(tenant_id, str(slug), enabled, _json(domains), _json(locales), *dates)
        for tenant_id, slug, enabled, domains, locales, *dates in session.execute(query)
    ]
    if ref is not None and not sites:
        raise NotFoundError(f"No site {ref!r}.")
    return sites


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def site_refs(sites: Sequence[StoredSite], index_prefix: str) -> list[SiteRef]:
    """The sites as :func:`check_indexes` takes them. Of a damaged domain or locale list only
    the strings are kept (:func:`check_store` reports the damage)."""
    return [
        SiteRef.from_tenant(
            # Never added to a session: only what names the site's alias and its rules.
            Tenant(
                id=site.id,
                slug=site.slug,
                locales=_strings(site.locales),
                allowed_domains=_strings(site.domains),
            ),
            index_prefix,
        )
        for site in sites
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


def _moment(stored: object) -> datetime | None:
    """A date column read without its type: text on SQLite, a ``datetime`` from the MariaDB driver
    (or text when it is no date, as ``0000-00-00``). Raises ``ValueError`` if unreadable."""
    if stored is None:
        return None
    if isinstance(stored, str):
        stored = datetime.fromisoformat(stored)
    if not isinstance(stored, datetime):
        raise ValueError("not a date")
    return UTCDateTime().process_result_value(stored, None)


def _moments(row: object, names: Sequence[str]) -> tuple[dict[str, datetime | None], list[str]]:
    """The date columns ``names`` of a row, and the names of those that cannot be read."""
    moments: dict[str, datetime | None] = {}
    unreadable: list[str] = []
    for name in names:
        try:
            moments[name] = _moment(getattr(row, name))
        except (ValueError, OverflowError):  # OverflowError: its UTC time is out of range
            unreadable.append(name)
    return moments, unreadable


def _check_site(site: StoredSite) -> list[Finding]:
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
    _, unreadable = _moments(site, _SITE_DATES)
    problems += [("date-invalid", f"{name} is not a readable date") for name in unreadable]
    return [Finding("error", code, site.slug, detail) for code, detail in problems]


def check_store(
    session: Session, stored: Sequence[StoredSite], *, orphans: bool = True
) -> list[Finding]:
    """Findings in the rows of the ``stored`` sites and of their keys. ``orphans`` also reports
    the keys of no site: only for when ``stored`` is every site. A key hash is never part of a
    finding, nor is a bad ``kind`` (it could hold a misplaced hash)."""
    sites = {site.id: site for site in stored}
    findings = [finding for site in stored for finding in _check_site(site)]

    keys = select(
        ApiKey.id,
        ApiKey.tenant_id,
        ApiKey.kind,
        ApiKey.key_hash,
        *(type_coerce(getattr(ApiKey, name), Text).label(name) for name in _KEY_DATES),
    )
    if not orphans:
        keys = keys.where(ApiKey.tenant_id.in_(sites))
    now = utcnow()
    with_secret: set[str] = set()
    for key in session.execute(keys.order_by(ApiKey.tenant_id, ApiKey.id)):
        site = sites.get(key.tenant_id)
        slug = site.slug if site else None
        if site is None:
            detail = f"key {key.id} belongs to tenant {key.tenant_id!r}, which does not exist"
            findings.append(Finding("error", "key-orphan", None, detail))
        if key.kind not in get_args(KeyKind):
            detail = f"key {key.id}: the kind is neither 'secret' nor 'public'"
            findings.append(Finding("error", "key-malformed", slug, detail))
        if not is_key_hash(key.key_hash):
            detail = f"key {key.id}: the stored hash is not 64 lowercase hex characters"
            findings.append(Finding("error", "key-malformed", slug, detail))
        moments, unreadable = _moments(key, _KEY_DATES)
        for name in unreadable:
            detail = f"key {key.id}: {name} is not a readable date"
            findings.append(Finding("error", "key-malformed", slug, detail))
        # A key with an unreadable date cannot be loaded, so it does not work either.
        if key.kind == "secret" and not unreadable and ApiKey(**moments).is_active(now):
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


async def _scan(
    backend: Inspectable, site: SiteRef, index: str, hosts: _Tally, locales: _Tally
) -> None:
    """Tally the chunks of ``index`` that the ingestion rules would now refuse."""
    scan = backend.scan_chunks(index, batch_size=_SCAN_BATCH, fields=_SCAN_FIELDS)
    async for rows in scan:
        for _, stored in rows:
            document_id = str(stored.get("doc_id"))
            url = stored.get("url")
            if not site.accepts_url(url if isinstance(url, str) else None):
                hosts.add(document_id)
            if not site.accepts_locale(stored.get("locale")):
                locales.add(document_id)


async def _check_alias(
    backend: Inspectable, site: SiteRef, model_version: str, *, chunks: bool
) -> tuple[list[Finding], list[str]]:
    """The findings of one site's index, and the indexes the site is served from."""
    alias = site.index_alias

    def error(code: str, detail: str) -> Finding:
        return Finding("error", code, site.slug, detail)

    async def unreadable(index: str) -> Finding:
        await backend.ping()  # no answer at all: raises, and the whole check stops
        return error("index-unreadable", f"{index} could not be read (the log has the error)")

    try:
        indexes = await backend.alias_indexes(site)
        if not indexes:
            if await backend.index_exists(alias):
                detail = f"{alias} is an index, not an alias: the site is served from it"
                return [error("alias-is-index", detail)], [alias]
            detail = f"no alias {alias} (normal before the first ingestion)"
            return [Finding("warning", "alias-missing", site.slug, detail)], []
    except UnavailableError:
        return [await unreadable(alias)], []

    findings: list[Finding] = []
    if len(indexes) > 1:
        detail = f"{alias} points at several indexes: {', '.join(indexes)}"
        findings.append(error("alias-multi", detail))
    hosts, locales = _Tally(), _Tally()
    for index in indexes:  # one by one: a sort across indexes could skip tied chunks
        try:
            recorded = await backend.index_model_version(index)
            if not backend.is_chunk_index(site, index, recorded):
                detail = f"{alias} points at {index}, which is not named as an index of this site"
                findings.append(error("alias-foreign", detail))
            if recorded != model_version:
                detail = f"{index} records model {recorded!r}, the configured is {model_version!r}"
                findings.append(error("index-model", detail))
            # Without a model it is not a chunk index: a scan would fail.
            if chunks and recorded is not None:
                await _scan(backend, site, index, hosts, locales)
        except UnavailableError:
            findings.append(await unreadable(index))
    findings += [
        error(code, f"{tally.chunks} chunk(s) {what}, e.g. in {', '.join(tally.documents)}")
        for code, what, tally in (
            ("chunk-host", "with a URL outside the site's domains", hosts),
            ("chunk-locale", "in a locale the site does not have", locales),
        )
        if tally.chunks
    ]
    return findings, indexes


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
    of no site: only meaningful when ``sites`` is every site. ``chunks`` reads every chunk.

    An index that cannot be read is a finding; a service that does not answer raises
    :class:`UnavailableError`."""
    findings: list[Finding] = []
    in_use: set[str] = set()
    for site in sites:
        if not _QUERYABLE_SLUG.fullmatch(site.slug):
            continue
        found, served = await _check_alias(backend, site, model_version, chunks=chunks)
        findings += found
        in_use.update(served)
    if orphans:
        try:
            unowned = await backend.unowned_indexes(prefix, sites)
        except UnavailableError:
            await backend.ping()  # as above: only a service that answers makes it a finding
            detail = f"the {prefix}-* indexes could not be listed (the log has the error)"
            findings.append(Finding("error", "index-unreadable", None, detail))
            unowned = []
        findings += [
            Finding("warning", "index-orphan", None, f"{index} belongs to no site")
            for index in unowned
            if index not in in_use
        ]
    return findings
