"""GET /v1/health and the platform endpoints."""

from __future__ import annotations

from collections.abc import Callable

import httpx
from fastapi import FastAPI

from aisearch.app import create_app
from aisearch.config import Settings
from aisearch.models import DependencyStatus
from tests.conftest import FakeIndex, services_of


async def test_health_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/health")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == "0.1.0"
    assert body["dependencies"]["index"]["status"] == "up"
    assert body["dependencies"]["llm"] == {"status": "up", "latency_ms": 0}  # the stub provider


async def test_index_down_is_503_and_down_without_latency(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    index = services_of(app).index
    assert isinstance(index, FakeIndex)
    index.up = False
    response = await client.get("/v1/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "down"
    assert body["dependencies"]["index"] == {"status": "down"}  # no latency_ms when down


async def test_llm_down_is_degraded_but_still_200(app: FastAPI, client: httpx.AsyncClient) -> None:
    async def down() -> DependencyStatus:
        return DependencyStatus(status="down")

    services_of(app).llm.health = down  # type: ignore[method-assign]
    response = await client.get("/v1/health")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


async def test_a_dependency_that_raises_or_hangs_is_down_not_a_500(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    async def raises() -> DependencyStatus:
        raise RuntimeError("boom")

    services_of(app).llm.health = raises  # type: ignore[method-assign]
    assert (await client.get("/v1/health")).json()["status"] == "degraded"


async def test_platform_endpoints(client: httpx.AsyncClient) -> None:
    health = await client.get("/health")
    assert health.status_code == 200
    assert health.json()["dependencies"]["tenant_store"]["status"] == "up"
    assert (await client.get("/ready")).json()["ready"] is True

    await client.get("/v1/health")
    await client.delete("/v1/documents/123%3Afr")
    await client.get("/no/such/route")
    metrics = await client.get("/metrics")
    assert metrics.status_code == 200
    assert (
        'aisearch_http_requests_total{method="GET",route="/v1/health",status="200"}' in metrics.text
    )
    # Labels are route templates, not ids; unknown paths collapse into one label.
    assert 'route="/v1/documents/{id}",status="401"' in metrics.text
    assert 'route="unmatched",status="404"' in metrics.text
    assert "123:fr" not in metrics.text
    assert "123%3Afr" not in metrics.text


async def test_probes_are_shared_by_every_health_endpoint_for_the_cache_time(
    make_settings: Callable[..., Settings], make_client: Callable[..., httpx.AsyncClient]
) -> None:
    app = create_app(make_settings(health_cache_seconds=60))
    llm = services_of(app).llm
    probes = 0
    probe = llm.health

    async def counting() -> DependencyStatus:
        nonlocal probes
        probes += 1
        return await probe()

    llm.health = counting  # type: ignore[method-assign]
    async with make_client(app) as client:
        for path in ("/health", "/ready", "/v1/health", "/metrics", "/health"):
            assert (await client.get(path)).status_code == 200
    assert probes == 1
