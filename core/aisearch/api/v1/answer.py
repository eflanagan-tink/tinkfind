"""``POST /v1/answer``: organised results and a cited summary, as a Server-Sent Events stream.

A thin handler: authentication, scope and limits come from ``AnswerPrincipal`` (before the body is
validated), the work is in :mod:`aisearch.answering`, the framing in :mod:`aisearch.api.sse`.
Failures before the first byte are problem+json responses; after it, the ``error`` event.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from aisearch.answering import Retrieve, prepare_answer, stream_answer_events
from aisearch.api.deps import AnswerPrincipal, ServicesDep
from aisearch.api.schemas import AnswerRequest, Problem
from aisearch.api.sse import SSE_HEADERS, SSE_MEDIA_TYPE, format_event, with_keepalive
from aisearch.errors import NotImplementedYetError
from aisearch.models import Passage

router = APIRouter(tags=["Search"])

_errors = {code: {"model": Problem} for code in (400, 401, 403, 422, 429, 503)}


async def _retrieval_missing(*_: object) -> list[Passage]:
    raise NotImplementedYetError("answer (retrieval is not available yet)")


def get_retrieve() -> Retrieve:
    """The retrieval function: ``aisearch.retrieval.retrieve`` (hybrid search, fusion, rerank).
    Until that module exists the endpoint answers 501, after the request has validated. Tests
    override this dependency."""
    try:
        from aisearch.retrieval import retrieve
    except ModuleNotFoundError as exc:
        if exc.name != "aisearch.retrieval":
            raise
        return _retrieval_missing
    return retrieve


@router.post(
    "/answer",
    operation_id="answer",
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "An SSE stream."},
        **_errors,
    },
    summary="Organised results and a cited summary, streamed",
)
async def answer(
    body: AnswerRequest,
    principal: AnswerPrincipal,
    services: ServicesDep,
    request: Request,
    retrieve: Annotated[Retrieve, Depends(get_retrieve)],
) -> StreamingResponse:
    principal.require_locale(body.locale)
    prepared = await prepare_answer(
        services,
        principal,
        body,
        retrieve,
        request_id=getattr(request.state, "request_id", None),
    )
    frames = (format_event(name, payload) async for name, payload in stream_answer_events(prepared))
    return StreamingResponse(with_keepalive(frames), media_type=SSE_MEDIA_TYPE, headers=SSE_HEADERS)
