"""Read path: search and answer. Secret site key (from the plugin proxy) or public key.

FOUNDATION STAGE: authentication (including the public key's origin check), rate limiting and
request validation are live; handlers answer 501. ``/v1/search`` is implemented by the
ingestion and search work item, ``/v1/answer`` by the LLM work item (see ``aisearch.api.sse``
for the stream framing).
"""

from __future__ import annotations

from fastapi import APIRouter

from aisearch.api.deps import AnswerPrincipal, SearchPrincipal
from aisearch.api.schemas import AnswerRequest, Problem, SearchRequest, SearchResponse
from aisearch.errors import NotImplementedYetError

router = APIRouter(tags=["Search"])

_errors = {code: {"model": Problem} for code in (400, 401, 403, 422, 429, 503)}


@router.post(
    "/search",
    operation_id="search",
    response_model=SearchResponse,
    responses=_errors,
    summary="Ranked results (hybrid keyword and vector)",
)
async def search(body: SearchRequest, principal: SearchPrincipal) -> SearchResponse:
    raise NotImplementedYetError("search")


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
