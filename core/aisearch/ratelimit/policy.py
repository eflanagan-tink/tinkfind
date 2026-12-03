"""Which limits apply to which endpoint (docs/governance.md section 4)."""

from __future__ import annotations

from typing import Literal

from aisearch.auth import Principal
from aisearch.config import Settings
from aisearch.errors import RateLimitedError
from aisearch.interfaces import RateLimitCheck, RateLimiter, RateLimitRule
from aisearch.ratelimit.identity import VisitorHasher

Endpoint = Literal["search", "answer", "bulk"]
MINUTE, DAY = 60, 86_400


class RateLimitPolicy:
    """Builds the checks for one request and enforces them through a :class:`RateLimiter`.

    Per site (tenant) on every endpoint; per visitor on search and answer. Ingestion has a
    site limit only, so a full reindex cannot starve queries.
    """

    def __init__(self, limiter: RateLimiter, hasher: VisitorHasher, settings: Settings) -> None:
        self._limiter = limiter
        self._hasher = hasher
        s = settings
        self._tenant_rules: dict[Endpoint, list[RateLimitRule]] = {
            "search": [
                RateLimitRule(
                    "tenant_search_per_minute", s.rate_limit_tenant_search_per_minute, MINUTE
                )
            ],
            "answer": [
                RateLimitRule(
                    "tenant_answer_per_minute", s.rate_limit_tenant_answer_per_minute, MINUTE
                )
            ],
            "bulk": [
                RateLimitRule("tenant_bulk_per_minute", s.rate_limit_tenant_bulk_per_minute, MINUTE)
            ],
        }
        self._visitor_rules: dict[Endpoint, list[RateLimitRule]] = {
            "search": [
                RateLimitRule(
                    "visitor_search_per_minute", s.rate_limit_visitor_search_per_minute, MINUTE
                )
            ],
            "answer": [
                RateLimitRule(
                    "visitor_answer_per_minute", s.rate_limit_visitor_answer_per_minute, MINUTE
                ),
                RateLimitRule("visitor_answer_per_day", s.rate_limit_visitor_answer_per_day, DAY),
            ],
            "bulk": [],
        }

    async def enforce(self, endpoint: Endpoint, principal: Principal, visitor_ip: str) -> None:
        """Raise :class:`RateLimitedError` (429 with ``Retry-After``) when a limit is hit."""
        checks = [
            RateLimitCheck(f"t:{principal.tenant_id}:{endpoint}", rule)
            for rule in self._tenant_rules[endpoint]
        ]
        visitor_rules = self._visitor_rules[endpoint]
        if visitor_rules:
            visitor = self._hasher.visitor_key(principal.tenant_id, visitor_ip)
            checks += [RateLimitCheck(f"{visitor}:{endpoint}", rule) for rule in visitor_rules]
        decision = await self._limiter.hit(checks)
        if not decision.allowed:
            who = "Visitor" if (decision.rule or "").startswith("visitor") else "Site"
            raise RateLimitedError(f"{who} rate limit exceeded.", decision.retry_after_seconds)
