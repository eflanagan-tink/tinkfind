"""The wired components of a running app: built once from settings through the registry."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from functools import cached_property

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from aisearch import registry
from aisearch.config import Settings
from aisearch.db import make_engine, make_session_factory
from aisearch.embedcache import QueryVectorCache
from aisearch.health import HealthMonitor
from aisearch.interfaces import Embedder, IndexBackend, LLMProvider, RateLimiter, Reranker
from aisearch.llm.budget import TokenBudget
from aisearch.metrics import Metrics
from aisearch.ratelimit.identity import VisitorHasher
from aisearch.ratelimit.policy import RateLimitPolicy


@dataclass
class Services:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    index: IndexBackend
    llm: LLMProvider
    limiter: RateLimiter
    policy: RateLimitPolicy
    llm_budget: TokenBudget  # daily LLM tokens used per site (in memory, per process)
    query_vectors: QueryVectorCache = field(default_factory=QueryVectorCache)
    metrics: Metrics = field(default_factory=Metrics)

    @cached_property
    def health_monitor(self) -> HealthMonitor:
        """Dependency probes, shared by the health, readiness and metrics endpoints."""
        return HealthMonitor(self, ttl=self.settings.health_cache_seconds)

    @cached_property
    def embedder(self) -> Embedder:
        """Built on first use: ingestion and search need it, health and admin do not."""
        return registry.create_embedder(self.settings)

    @cached_property
    def reranker(self) -> Reranker | None:
        """``None`` when ``RERANKER=none``."""
        return registry.create_reranker(self.settings)

    async def aclose(self) -> None:
        for component in (self.index, self.llm, self.limiter):
            await component.aclose()
        for name in ("embedder", "reranker"):
            built = self.__dict__.get(name)
            if built is not None:
                await built.aclose()
        self.engine.dispose()


def build_services(settings: Settings) -> Services:
    engine = make_engine(settings.database_url)
    limiter = registry.create_rate_limiter(settings)
    salt = (
        settings.rate_limit_salt.get_secret_value().encode()
        if settings.rate_limit_salt
        else secrets.token_bytes(32)
    )
    return Services(
        settings=settings,
        engine=engine,
        session_factory=make_session_factory(engine),
        index=registry.create_index_backend(settings),
        llm=registry.create_llm_provider(settings),
        limiter=limiter,
        policy=RateLimitPolicy(limiter, VisitorHasher(salt), settings),
        llm_budget=TokenBudget(settings.llm_daily_token_budget_per_site),
    )
