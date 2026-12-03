"""The sitemap crawler: a :class:`~aisearch.interfaces.SourceConnector` for sites without a plugin.

Discovery: ``robots.txt`` (its ``Sitemap:`` lines, or ``/sitemap.xml`` if there are none), then
sitemap indexes and urlsets (``.xml.gz`` too). For an incremental run (``since``) a sitemap or
URL whose ``lastmod`` is not after ``since`` is not fetched, and pages are requested with
``If-Modified-Since``.

Scope and manners: only the allowed hosts (the base URL's host unless configured), ``robots.txt``
honoured for pages (``Disallow`` for this crawler, else for ``*``), ``noindex`` honoured (meta tag
and ``X-Robots-Tag``), a delay between requests per host, bounded concurrency, timeouts, a
page cap, retries with backoff, and no personal details in the user agent.

The connector only reads. Sending the documents to the core, with a generation, is
:mod:`aisearch.connectors.push`.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import TYPE_CHECKING, Any

import httpx
from defusedxml import ElementTree as SafeET  # sitemaps come from untrusted sites
from defusedxml.common import DefusedXmlException

from aisearch.connectors.fetch import (
    HTML_TYPES,
    FetchConfig,
    Fetcher,
    FetchSkipped,
    Response,
    gunzip,
)
from aisearch.connectors.robots import x_robots_blocks
from aisearch.errors import ConfigError
from aisearch.extract.dates import latest_possible, parse_timestamp
from aisearch.extract.html import ExtractConfig, PageSkipped, TypeRule, extract_document
from aisearch.extract.urls import host_of, normalize_url
from aisearch.interfaces import SourceConnector
from aisearch.logconfig import get_logger
from aisearch.models import SUPPORTED_LOCALES, DependencyStatus, Document, SiteRef

if TYPE_CHECKING:
    from aisearch.config import Settings

log = get_logger(__name__)

MAX_SITEMAP_BYTES = 50 * 1024 * 1024  # the sitemaps.org limit, uncompressed
_MAX_SITEMAP_DEPTH = 3
_FETCH_OPTIONS = ("concurrency", "delay_seconds", "timeout_seconds")  # of FetchConfig
_DONE = object()


@dataclass(frozen=True, slots=True)
class CrawlConfig:
    base_url: str
    # Hosts that may be fetched; the base URL's host is always included.
    allowed_hosts: frozenset[str] = frozenset()
    sitemap_urls: tuple[str, ...] = ()  # explicit; else robots.txt, else /sitemap.xml
    locales: tuple[str, ...] = SUPPORTED_LOCALES
    default_locale: str | None = None
    default_type: str = "page"
    type_rules: tuple[TypeRule, ...] = ()
    max_pages: int = 5000
    max_sitemaps: int = 100
    fetch: FetchConfig = field(
        default_factory=FetchConfig
    )  # how to talk to the site; the defaults live there

    @classmethod
    def from_settings(cls, settings: Settings, **options: Any) -> CrawlConfig:
        """The ``CRAWLER_*`` settings, with ``options`` on top (the CLI's options; ``None`` means
        not given). What neither sets keeps the default of this class and of
        :class:`~aisearch.connectors.fetch.FetchConfig`. The one place a config is built from
        settings."""
        hosts = frozenset(
            h.strip().lower() for h in settings.crawler_allowed_hosts.split(",") if h.strip()
        )
        values = {
            "base_url": settings.crawler_base_url,
            "allowed_hosts": hosts or None,
            "max_pages": settings.crawler_max_pages,
            "concurrency": settings.crawler_concurrency,
            "delay_seconds": settings.crawler_delay_seconds,
        }
        values.update({k: v for k, v in options.items() if v is not None})
        values = {k: v for k, v in values.items() if v is not None}
        if "base_url" not in values:
            raise ConfigError("The sitemap connector needs CRAWLER_BASE_URL.")
        fetch = FetchConfig(**{k: values.pop(k) for k in _FETCH_OPTIONS if k in values})
        return cls(fetch=fetch, **values)

    def hosts(self) -> frozenset[str]:
        return self.allowed_hosts | {host_of(self.base_url)}

    def fetch_config(self) -> FetchConfig:
        return replace(self.fetch, allowed_hosts=self.hosts())

    def extract_config(self) -> ExtractConfig:
        return ExtractConfig(
            locales=self.locales,
            default_locale=self.default_locale,
            default_type=self.default_type,
            type_rules=self.type_rules,
            allowed_hosts=self.hosts(),
        )


@dataclass(frozen=True, slots=True)
class SitemapEntry:
    loc: str
    lastmod: str | None = None


@dataclass(slots=True)
class RunReport:
    """What the last ``iter_documents`` run did. ``incomplete`` lists the reasons a full crawl's
    result must not be used to delete anything (a sitemap that could not be read, a page cap
    hit, pages that failed with a server or network error)."""

    counts: Counter[str] = field(default_factory=Counter)
    incomplete: list[str] = field(default_factory=list)
    transient_failures: int = 0
    attempted: int = 0


def parse_sitemap(data: bytes) -> tuple[str, list[SitemapEntry]]:
    """``('index', child sitemaps)`` or ``('urlset', pages)`` from sitemap XML (any namespace).

    Raises ``ValueError`` for anything else, including XML with entity or DTD tricks.
    """
    try:
        root = SafeET.fromstring(data)
    except (SafeET.ParseError, DefusedXmlException) as exc:
        raise ValueError("not a sitemap") from exc
    kind = _local(root.tag)
    if kind not in ("sitemapindex", "urlset"):
        raise ValueError("not a sitemap")
    entries = []
    for item in root:
        fields = {_local(child.tag): (child.text or "").strip() for child in item}
        if fields.get("loc"):
            entries.append(SitemapEntry(fields["loc"], fields.get("lastmod") or None))
    return ("index" if kind == "sitemapindex" else "urlset"), entries


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


class SitemapConnector(SourceConnector):
    name = "sitemap"

    def __init__(self, config: CrawlConfig, *, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self.fetcher = Fetcher(config.fetch_config(), client)
        self.report = RunReport()

    @classmethod
    def from_settings(cls, settings: Settings) -> SitemapConnector:
        return cls(CrawlConfig.from_settings(settings))

    async def aclose(self) -> None:
        await self.fetcher.aclose()

    async def health(self) -> DependencyStatus:
        started = time.monotonic()
        try:
            response = await self.fetcher.get(
                self.config.base_url, check_robots=False, allow_http_errors=True, max_bytes=4096
            )
        except (FetchSkipped, httpx.HTTPError):
            return DependencyStatus(status="down")
        latency = int((time.monotonic() - started) * 1000)
        return DependencyStatus(
            status="up" if response.status < 500 else "down", latency_ms=latency
        )

    def iter_documents(
        self, site: SiteRef, *, since: datetime | None = None
    ) -> AsyncIterator[Document]:
        return self._iterate(site, since)

    # --- Discovery ---

    async def _discover(self, since: datetime | None) -> list[SitemapEntry]:
        report = self.report
        seeds = await self._seed_sitemaps()
        queue: deque[tuple[str, int]] = deque((url, 0) for url in seeds)
        visited: set[str] = set()
        pages: dict[str, SitemapEntry] = {}
        while queue:
            url, depth = queue.popleft()
            if url in visited:
                continue
            if len(visited) >= self.config.max_sitemaps:
                report.incomplete.append("sitemap_limit")
                break
            visited.add(url)
            parsed = await self._read_sitemap(url)
            if parsed is None:
                report.incomplete.append(f"sitemap_unreadable:{url}")
                continue
            kind, entries = parsed
            for entry in entries:
                target = normalize_url(entry.loc, base=url)
                if target is None or not self.fetcher.host_allowed(target):
                    report.counts["skipped_off_host"] += 1
                    continue
                changed = latest_possible(entry.lastmod)
                if since is not None and changed is not None and changed <= since:
                    report.counts["skipped_unchanged"] += 1
                    continue
                if kind == "index":
                    if depth + 1 > _MAX_SITEMAP_DEPTH:
                        report.incomplete.append("sitemap_depth")
                    else:
                        queue.append((target, depth + 1))
                elif target not in pages:
                    pages[target] = SitemapEntry(target, entry.lastmod)
        return await self._filter_robots(list(pages.values()))

    async def _seed_sitemaps(self) -> list[str]:
        if self.config.sitemap_urls:
            return list(self.config.sitemap_urls)
        base = normalize_url(self.config.base_url) or self.config.base_url
        rules = await self.fetcher.robots_for(base)
        seeds = [u for u in (normalize_url(s, base=base) for s in rules.sitemaps) if u]
        return seeds or [normalize_url("/sitemap.xml", base=base) or base]

    async def _read_sitemap(self, url: str) -> tuple[str, list[SitemapEntry]] | None:
        try:
            response = await self.fetcher.get(url, check_robots=False, max_bytes=MAX_SITEMAP_BYTES)
            data = response.body
            if data[:2] == b"\x1f\x8b":
                data = gunzip(data, MAX_SITEMAP_BYTES)
            return parse_sitemap(data)
        except FetchSkipped as skipped:
            log.warning("sitemap_skipped", url=url, reason=skipped.reason)
        except ValueError:
            log.warning("sitemap_skipped", url=url, reason="not_a_sitemap")
        return None

    async def _filter_robots(self, entries: list[SitemapEntry]) -> list[SitemapEntry]:
        allowed = []
        for entry in entries:
            if await self.fetcher.can_fetch(entry.loc):
                allowed.append(entry)
            else:
                self.report.counts["skipped_robots"] += 1
        if len(allowed) > self.config.max_pages:
            self.report.incomplete.append("max_pages")
            log.warning("max_pages_reached", found=len(allowed), limit=self.config.max_pages)
            allowed = allowed[: self.config.max_pages]
        return allowed

    # --- Pages ---

    async def _iterate(self, site: SiteRef, since: datetime | None) -> AsyncIterator[Document]:
        self.report = report = RunReport()
        entries = await self._discover(since)
        report.counts["discovered"] = len(entries)
        log.info("crawl_started", site=site.slug, pages=len(entries), incremental=since is not None)
        pending = deque(entries)
        out: asyncio.Queue[object] = asyncio.Queue(maxsize=self.config.fetch.concurrency * 2)
        extract_config = self._extract_config_for(site)

        async def worker() -> None:
            while pending:
                entry = pending.popleft()
                try:
                    document = await self._page(entry, since, extract_config)
                except Exception:  # one bad page never stops the crawl
                    log.exception("page_failed", url=entry.loc)
                    report.counts["errors"] += 1
                    continue
                if document is not None:
                    await out.put(document)

        async def finish(tasks: list[asyncio.Task[None]]) -> None:
            await asyncio.gather(*tasks)
            await out.put(_DONE)

        workers = [asyncio.create_task(worker()) for _ in range(self.config.fetch.concurrency)]
        closer = asyncio.create_task(finish(workers))
        seen: set[str] = set()
        try:
            while (item := await out.get()) is not _DONE:
                assert isinstance(item, Document)
                if item.id in seen:  # two URLs with one canonical URL
                    report.counts["skipped_duplicate"] += 1
                    continue
                seen.add(item.id)
                report.counts["documents"] += 1
                yield item
        finally:
            for task in (*workers, closer):
                task.cancel()
            await asyncio.gather(*workers, closer, return_exceptions=True)
            log.info("crawl_finished", site=site.slug, **dict(sorted(report.counts.items())))

    def _extract_config_for(self, site: SiteRef) -> ExtractConfig:
        """The site's own locales (when it declares them) narrow the configured ones."""
        config = self.config.extract_config()
        if site.locales:
            return replace(config, locales=tuple(c for c in config.locales if c in site.locales))
        return config

    async def _page(
        self, entry: SitemapEntry, since: datetime | None, extract_config: ExtractConfig
    ) -> Document | None:
        report = self.report
        headers = {}
        if since is not None:
            headers["If-Modified-Since"] = format_datetime(since.astimezone(UTC), usegmt=True)
        report.attempted += 1
        try:
            response = await self.fetcher.get(entry.loc, accept=HTML_TYPES, headers=headers)
        except FetchSkipped as skipped:
            report.counts[f"skipped_{skipped.reason}"] += 1
            if skipped.transient:
                report.transient_failures += 1
                log.warning("page_unavailable", url=entry.loc, reason=skipped.reason)
            return None
        if response.status == 304:
            report.counts["skipped_unchanged"] += 1
            return None
        if x_robots_blocks(response.headers.get_list("x-robots-tag"), self.fetcher.agent_name):
            report.counts["skipped_noindex"] += 1
            return None
        last_modified = parse_timestamp(response.headers.get("last-modified"))
        try:
            return extract_document(
                _decode(response),
                url=response.url,
                config=extract_config,
                lastmod=parse_timestamp(entry.lastmod),
                last_modified=last_modified,
                content_language=response.headers.get("content-language"),
            )
        except PageSkipped as skipped:
            report.counts[f"skipped_{skipped.reason}"] += 1
        except ValueError:  # the document failed the contract's own validation
            report.counts["skipped_invalid"] += 1
            log.warning("page_invalid", url=response.url)
        return None


def _decode(response: Response) -> str:
    """Body text: the header's charset, else a ``<meta charset>`` in the first KiB, else UTF-8."""
    charset = None
    match = re.search(r"charset=([\w-]+)", response.headers.get("content-type", ""), re.IGNORECASE)
    if match:
        charset = match.group(1)
    else:
        sniff = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", response.body[:2048], re.IGNORECASE)
        if sniff:
            charset = sniff.group(1).decode("ascii")
    try:
        return response.body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return response.body.decode("utf-8", errors="replace")
