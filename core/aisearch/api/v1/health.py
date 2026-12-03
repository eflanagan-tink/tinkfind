"""``GET /v1/health``: liveness and dependency status for monitoring. No authentication, no
tenant data."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from aisearch.api.deps import ServicesDep
from aisearch.api.schemas import Health
from aisearch.health import check_health

router = APIRouter(tags=["Operations"])


@router.get(
    "/health",
    operation_id="getHealth",
    response_model=Health,
    responses={503: {"model": Health, "description": "The core cannot serve searches."}},
    summary="Liveness and dependency status",
)
async def get_health(services: ServicesDep) -> JSONResponse:
    health = await check_health(services)
    return JSONResponse(
        health.model_dump(mode="json", exclude_none=True),
        status_code=503 if health.status == "down" else 200,
        headers={"Cache-Control": "no-store"},
    )
