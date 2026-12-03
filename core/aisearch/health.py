"""Dependency probes shared by ``/v1/health``, ``/health`` and ``/ready``."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Literal

from sqlalchemy import text

from aisearch import __version__
from aisearch.api.schemas import Health, HealthDependencies
from aisearch.logconfig import get_logger
from aisearch.models import DependencyStatus
from aisearch.services import Services

log = get_logger(__name__)


async def probe(
    name: str, check: Callable[[], Awaitable[DependencyStatus]], deadline_seconds: float
) -> DependencyStatus:
    """Run one health check with a deadline. A raising or slow dependency is ``down``."""
    try:
        async with asyncio.timeout(deadline_seconds):
            return await check()
    except Exception as exc:  # providers are told not to raise; do not trust that for liveness
        log.warning("health_probe_failed", dependency=name, error_type=type(exc).__name__)
        return DependencyStatus(status="down")


async def tenant_store_status(services: Services, deadline_seconds: float) -> DependencyStatus:
    def ping() -> None:
        with services.session_factory() as session:
            session.execute(text("SELECT 1"))

    started = time.perf_counter()
    try:
        async with asyncio.timeout(deadline_seconds):
            await asyncio.to_thread(ping)
    except Exception as exc:
        log.warning("health_probe_failed", dependency="tenant_store", error_type=type(exc).__name__)
        services.metrics.set_dependency("tenant_store", False)
        return DependencyStatus(status="down")
    services.metrics.set_dependency("tenant_store", True)
    return DependencyStatus(status="up", latency_ms=round((time.perf_counter() - started) * 1000))


async def check_health(services: Services) -> Health:
    """The ``/v1/health`` document: ``down`` when the index is down (search cannot work),
    ``degraded`` when only the LLM is down (answers fall back to plain results)."""
    timeout = services.settings.health_timeout_seconds
    index, llm = await asyncio.gather(
        probe("index", services.index.health, timeout),
        probe("llm", services.llm.health, timeout),
    )
    services.metrics.set_dependency("index", index.status == "up")
    services.metrics.set_dependency("llm", llm.status == "up")
    status: Literal["ok", "degraded", "down"] = "ok"
    if index.status == "down":
        status = "down"
    elif llm.status == "down":
        status = "degraded"
    return Health(
        status=status,
        version=__version__,
        dependencies=HealthDependencies(index=index, llm=llm),
    )
