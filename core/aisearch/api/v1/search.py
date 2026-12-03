"""``/v1/search``: secret site key (from the plugin proxy) or public key.

Implemented in :mod:`aisearch.searching`. ``/v1/answer`` lives in :mod:`aisearch.api.v1.answer`.
"""

from __future__ import annotations

from fastapi import APIRouter

from aisearch.api.deps import SearchPrincipal, ServicesDep
from aisearch.api.schemas import Problem, SearchRequest, SearchResponse
from aisearch.searching import search as run_search

router = APIRouter(tags=["Search"])

_errors = {code: {"model": Problem} for code in (400, 401, 403, 422, 429, 503)}


@router.post(
    "/search",
    operation_id="search",
    response_model=SearchResponse,
    responses=_errors,
    summary="Ranked results (hybrid keyword and vector)",
)
async def search(
    body: SearchRequest, principal: SearchPrincipal, services: ServicesDep
) -> SearchResponse:
    principal.require_locale(body.locale)
    return await run_search(services, principal.site, body)
