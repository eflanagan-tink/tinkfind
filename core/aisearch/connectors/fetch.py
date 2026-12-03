"""Polite HTTP fetching for the crawler.

One place decides how the crawler talks to a site: allowed hosts only, robots.txt, a delay
between requests to the same host, a cap on requests in flight, a total deadline per request,
bounded body sizes, retries with backoff on 5xx, 429 and network errors, and manual redirect
following so every hop is checked against the allowed hosts and robots.txt.
"""

from __future__ import annotations

import asyncio
import random
import time
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from aisearch.connectors.robots import AGENT_NAME, RobotsRules
from aisearch.extract.urls import host_of, normalize_url
from aisearch.logconfig import get_logger

log = get_logger(__name__)

USER_AGENT = "TinkAISearchCrawler/0.1"
_RETRY_STATUSES = frozenset({429}) | frozenset(range(500, 600))
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_CRAWL_DELAY = 30.0
HTML_TYPES = ("text/html", "application/xhtml+xml")


class FetchSkipped(Exception):
    """A URL was not fetched or not usable. ``reason`` is a short word for the run summary."""

    def __init__(self, reason: str, *, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        # transient: the page may well exist (5xx, timeout, network); a full crawl that has
        # many of these must not delete what it failed to read.
        self.transient = transient


@dataclass(frozen=True, slots=True)
class FetchConfig:
    user_agent: str = USER_AGENT
    allowed_hosts: frozenset[str] = frozenset()
    concurrency: int = 4
    delay_seconds: float = 0.5
    timeout_seconds: float = 20.0
    max_retries: int = 3
    backoff_seconds: float = 1.0
    max_backoff_seconds: float = 30.0
    max_redirects: int = 5
    max_bytes: int = 5 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Response:
    url: str  # final URL, after redirects
    status: int
    headers: httpx.Headers
    body: bytes


class Fetcher:
    def __init__(self, config: FetchConfig, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            headers={"User-Agent": config.user_agent},
            timeout=httpx.Timeout(config.timeout_seconds),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=max(2, config.concurrency * 2)),
        )
        self._slots = asyncio.Semaphore(config.concurrency)
        self._pace_locks: dict[str, asyncio.Lock] = {}
        self._next_slot: dict[str, float] = {}
        self._robots: dict[str, RobotsRules] = {}
        self._crawl_delay: dict[str, float] = {}  # host -> Crawl-delay of its robots.txt
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self.agent_name = (
            AGENT_NAME if config.user_agent == USER_AGENT else _product(config.user_agent)
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    # --- Policy ---

    def host_allowed(self, url: str) -> bool:
        return host_of(url) in self.config.allowed_hosts

    async def robots_for(self, url: str) -> RobotsRules:
        """The rules of the URL's origin, fetched once. 4xx means no rules (RFC 9309); an
        unreachable file (5xx, network) means the origin is off limits for this run."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        lock = self._robots_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin not in self._robots:
                self._robots[origin] = await self._load_robots(origin)
            return self._robots[origin]

    async def _load_robots(self, origin: str) -> RobotsRules:
        try:
            response = await self.get(
                f"{origin}/robots.txt",
                accept=("text/plain", "text/html", "application/octet-stream"),
                check_robots=False,
                max_bytes=512 * 1024,
                allow_http_errors=True,
            )
        except FetchSkipped as skipped:
            log.warning("robots_unreachable", origin=origin, reason=skipped.reason)
            return RobotsRules.disallow_all()
        if response.status >= 500:
            log.warning("robots_unreachable", origin=origin, status=response.status)
            return RobotsRules.disallow_all()
        if response.status != 200:
            return RobotsRules.allow_all()
        rules = RobotsRules.parse(response.body.decode("utf-8", errors="replace"), self.agent_name)
        if rules.crawl_delay is not None:
            self._crawl_delay[host_of(origin)] = min(rules.crawl_delay, _MAX_CRAWL_DELAY)
        return rules

    async def can_fetch(self, url: str) -> bool:
        rules = await self.robots_for(url)
        parts = urlsplit(url)
        return rules.allowed(parts.path + (f"?{parts.query}" if parts.query else "") or "/")

    # --- Requests ---

    async def get(
        self,
        url: str,
        *,
        accept: Iterable[str] | None = None,
        headers: dict[str, str] | None = None,
        check_robots: bool = True,
        max_bytes: int | None = None,
        allow_http_errors: bool = False,
    ) -> Response:
        """GET ``url`` following redirects inside the allowed hosts.

        Returns the response for 2xx and 304, and for any status when ``allow_http_errors``.
        Raises :class:`FetchSkipped` for a robots block, a redirect off the allowed hosts or
        too many redirects, a wrong content type (``accept``), an oversized body, a 4xx/5xx
        answer, and network failures once retries are used up.
        """
        limit = max_bytes or self.config.max_bytes
        current = url
        for _ in range(self.config.max_redirects + 1):
            if not self.host_allowed(current):
                raise FetchSkipped("off_host")
            if check_robots and not await self.can_fetch(current):
                raise FetchSkipped("robots")
            response, location = await self._request(current, accept, headers, limit)
            if location is None:
                if response.status >= 400 and not allow_http_errors:
                    raise FetchSkipped(
                        f"http_{response.status}", transient=response.status in _RETRY_STATUSES
                    )
                return response
            target = normalize_url(location, base=current)
            if target is None:
                raise FetchSkipped("bad_redirect")
            current = target
        raise FetchSkipped("too_many_redirects")

    async def _request(
        self,
        url: str,
        accept: Iterable[str] | None,
        headers: dict[str, str] | None,
        limit: int,
    ) -> tuple[Response, str | None]:
        """One URL with retries. Returns the response and the redirect target, if any."""
        for attempt in range(self.config.max_retries + 1):
            retry_after: float | None = None
            try:
                response, location = await self._once(url, accept, headers, limit)
            except FetchSkipped:
                raise
            except (httpx.HTTPError, TimeoutError) as exc:
                if attempt >= self.config.max_retries:
                    raise FetchSkipped(type(exc).__name__.lower(), transient=True) from exc
            else:
                if response.status not in _RETRY_STATUSES or attempt >= self.config.max_retries:
                    return response, location
                retry_after = _retry_after(response.headers)
            await asyncio.sleep(self._backoff(attempt, retry_after))
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        delay = self.config.backoff_seconds * (2**attempt)
        if retry_after is not None:
            delay = max(delay, retry_after)
        delay = min(delay, self.config.max_backoff_seconds)
        return delay + random.uniform(0, delay * 0.1)  # noqa: S311 - jitter, not security

    async def _once(
        self,
        url: str,
        accept: Iterable[str] | None,
        headers: dict[str, str] | None,
        limit: int,
    ) -> tuple[Response, str | None]:
        async with self._slots:
            await self._pace(host_of(url))
            async with asyncio.timeout(self.config.timeout_seconds):
                async with self.client.stream("GET", url, headers=headers) as streamed:
                    status = streamed.status_code
                    if status in _REDIRECTS and streamed.headers.get("location"):
                        return Response(url, status, streamed.headers, b""), streamed.headers[
                            "location"
                        ]
                    if status < 400 and status != 304 and accept is not None:
                        kind = (
                            streamed.headers.get("content-type", "").split(";")[0].strip().lower()
                        )
                        if kind and not any(kind == a or kind.startswith(a) for a in accept):
                            raise FetchSkipped("non_html" if "html" in " ".join(accept) else "type")
                    chunks: list[bytes] = []
                    size = 0
                    if status < 400 and status != 304:
                        async for chunk in streamed.aiter_bytes():
                            size += len(chunk)
                            if size > limit:
                                raise FetchSkipped("too_large")
                            chunks.append(chunk)
                    return Response(url, status, streamed.headers, b"".join(chunks)), None

    async def _pace(self, host: str) -> None:
        """Space request starts to one host by the delay (or the site's Crawl-delay)."""
        delay = max(self.config.delay_seconds, self._crawl_delay.get(host, 0.0))
        if delay <= 0:
            return
        lock = self._pace_locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            wait = self._next_slot.get(host, now) - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_slot[host] = max(now, self._next_slot.get(host, now)) + delay


def _product(user_agent: str) -> str:
    return user_agent.split("/", 1)[0].strip().lower()


def _retry_after(headers: httpx.Headers) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def gunzip(data: bytes, limit: int) -> bytes:
    """Decompress gzip ``data`` (sitemap ``.xml.gz``) to at most ``limit`` bytes."""
    inflater = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)
    try:
        out = inflater.decompress(data, limit + 1)
    except zlib.error as exc:
        raise FetchSkipped("bad_gzip") from exc
    if len(out) > limit:
        raise FetchSkipped("too_large")
    return out
