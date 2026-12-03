"""The platform contract, outside ``/v1`` (docs/hosting.md section 8): ``/health``, ``/ready`` and
``/metrics``. Not part of the tenant-facing API, so not in the OpenAPI schema.

``/metrics`` carries aggregates only: no visitors or queries, and a site's slug only on the token
and cost series (docs/hosting.md section 8.3). Keep it off the public virtual server, as the other
unversioned endpoints.
"""

from __future__ import annotations

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from aisearch import __version__
from aisearch.api.deps import ServicesDep
from aisearch.metrics import CONTENT_TYPE

router = APIRouter(include_in_schema=False)


@router.get("/health")
async def health(services: ServicesDep) -> JSONResponse:
    """Liveness including every dependency: index, LLM and the tenant store."""
    report = await services.health_monitor.report()
    body = report.health.model_dump(mode="json", exclude_none=True)
    body["dependencies"]["tenant_store"] = report.tenant_store.model_dump(
        mode="json", exclude_none=True
    )
    if report.tenant_store.status == "down":
        body["status"] = "down"
    return JSONResponse(
        body,
        status_code=503 if body["status"] == "down" else 200,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/ready")
async def ready(services: ServicesDep) -> JSONResponse:
    """Can this node take traffic? Needs the index and the tenant store; the LLM is optional."""
    report = await services.health_monitor.report()
    ok = report.health.dependencies.index.status == "up" and report.tenant_store.status == "up"
    return JSONResponse(
        {"ready": ok, "version": __version__},
        status_code=200 if ok else 503,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/metrics")
async def metrics(services: ServicesDep) -> Response:
    # Probing sets aisearch_dependency_up, so the gauge is as fresh as the shared probe result
    # (a few seconds at most; the probes are bounded by the health timeout and the LLM probe makes
    # no call).
    await services.health_monitor.report()
    return Response(services.metrics.render(), media_type=CONTENT_TYPE)
