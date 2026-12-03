"""Read path: search and answer. Secret site key (from the plugin proxy) or public key.

``/v1/search`` is implemented (see :mod:`aisearch.searching`). ``/v1/answer`` is the LLM work
item's (see ``aisearch.api.sse`` for the stream framing) and still answers 501 here.
"""

from __future__ import annotations

from fastapi import APIRouter

from aisearch.api.deps import AnswerPrincipal, SearchPrincipal, ServicesDep
from aisearch.api.schemas import AnswerRequest, Problem, SearchRequest, SearchResponse
from aisearch.errors import NotImplementedYetError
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


@router.post(
    "/answer",
    operation_id="answer",
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "An SSE stream."},
        **_errors,
    },
    summary="Organised results and a cited summary, streamed",
)
async def answer(body: AnswerRequest, principal: AnswerPrincipal) -> None:
    raise NotImplementedYetError("answer")
