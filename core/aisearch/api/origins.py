"""Which browser origins may read the core's responses? One policy, used by CORS on the public-key
routes (:class:`~aisearch.api.middleware.CorsMiddleware`) and by the widget files
(:mod:`aisearch.api.widget`).

An origin is allowed when its host is a registered domain of an **enabled** site. There is no
key to say which site is meant (a preflight and a script load carry none), so the domains of all
sites count. CORS is a courtesy to the sites, not the access control: the key and its domain
check in :mod:`aisearch.auth` are. There are no cookies and no credentialed mode.

The domains are read from the tenant store at most once per ``ttl`` seconds, by one caller at a
time (the others wait for that read), so a burst of cross-origin requests costs one query. A site
added, disabled or changed shows up in CORS within that time. If the store cannot be read the
last known domains stay in force and the read is retried after a few seconds.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from sqlalchemy.orm import Session, sessionmaker

from aisearch.db import session_scope
from aisearch.logconfig import get_logger
from aisearch.tenants.domains import host_allowed, origin_host
from aisearch.tenants.service import TenantService

log = get_logger(__name__)

ORIGINS_TTL_SECONDS = 60.0
_RETRY_AFTER_FAILURE_SECONDS = 5.0


class OriginPolicy:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        ttl: float = ORIGINS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._ttl = ttl
        self._clock = clock
        self._domains: frozenset[str] = frozenset()
        self._fresh_until = float("-inf")
        self._lock = asyncio.Lock()

    def _load(self) -> frozenset[str]:
        with session_scope(self._session_factory) as session:
            return TenantService(session).enabled_domains()

    async def _current(self) -> frozenset[str]:
        if self._clock() < self._fresh_until:
            return self._domains
        async with self._lock:  # single flight: whoever waited finds the domains fresh
            if self._clock() < self._fresh_until:
                return self._domains
            try:
                self._domains = await asyncio.to_thread(self._load)
                self._fresh_until = self._clock() + self._ttl
            except Exception as exc:  # keep answering from the last known domains
                log.warning("origin_domains_load_failed", error_type=type(exc).__name__)
                self._fresh_until = self._clock() + _RETRY_AFTER_FAILURE_SECONDS
            return self._domains

    async def allows(self, origin: str | None) -> bool:
        """Is ``origin`` (an ``Origin`` header value) one of the registered domains?"""
        host = origin_host(origin)
        return host is not None and host_allowed(host, await self._current())
