"""The platform contract, outside ``/v1`` (docs/hosting.md section 8): ``/health``, ``/ready`` and
``/metrics``. Not part of the tenant-facing API, so not in the OpenAPI schema.

``/metrics`` carries aggregates only: no visitors or queries, and a site's slug only on the token
and cost series (docs/hosting.md section 8.3). Keep it off the public virtual server, as the other
unversioned endpoints.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from aisearch import __version__
from aisearch.api.deps import ServicesDep
from aisearch.health import check_health, tenant_store_status
from aisearch.metrics import CONTENT_TYPE

router = APIRouter(include_in_schema=False)


@router.get("/health")
async def health(services: ServicesDep) -> JSONResponse:
    """Liveness including every dependency: index, LLM and the tenant store."""
    timeout = services.settings.health_timeout_seconds
    overall, store = await asyncio.gather(
        check_health(services), tenant_store_status(services, timeout)
    )
    body = overall.model_dump(mode="json", exclude_none=True)
    body["dependencies"]["tenant_store"] = store.model_dump(mode="json", exclude_none=True)
    if store.status == "down":
        body["status"] = "down"
    return JSONResponse(
        body,
        status_code=503 if body["status"] == "down" else 200,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/ready")
async def ready(services: ServicesDep) -> JSONResponse:
    """Can this node take traffic? Needs the index and the tenant store; the LLM is optional."""
    timeout = services.settings.health_timeout_seconds
    overall, store = await asyncio.gather(
        check_health(services), tenant_store_status(services, timeout)
    )
    ok = overall.dependencies.index.status == "up" and store.status == "up"
    return JSONResponse(
        {"ready": ok, "version": __version__},
        status_code=200 if ok else 503,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/metrics")
async def metrics(services: ServicesDep) -> Response:
    # Probing sets aisearch_dependency_up, so the gauge is as fresh as the scrape (the probes are
    # cheap and bounded by the health timeout; the LLM probe makes no call).
    await asyncio.gather(
        check_health(services),
        tenant_store_status(services, services.settings.health_timeout_seconds),
    )
    return Response(services.metrics.render(), media_type=CONTENT_TYPE)
