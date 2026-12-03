"""A stub LLM provider for wiring and tests: no network, no model.

It "organises" by putting every passage's document in one group, in retrieval order, and
"summarises" with a fixed sentence that cites the top passage. Predictable on purpose.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from aisearch.config import Settings
from aisearch.interfaces import LLMProvider
from aisearch.models import (
    AnswerCitationEvent,
    AnswerEvent,
    AnswerGroupEvent,
    AnswerInput,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
    DependencyStatus,
)


class StubLLMProvider(LLMProvider):
    name = "stub"
    model = "stub-1"

    @classmethod
    def from_settings(cls, settings: Settings) -> StubLLMProvider:
        return cls()

    async def stream_answer(self, request: AnswerInput) -> AsyncIterator[AnswerEvent]:
        if not request.passages:
            return
        seen: dict[str, str] = {}
        for passage in request.passages:
            seen.setdefault(passage.document_id, passage.title)
        titles = list(seen.values())
        yield AnswerGroupEvent(position=1, title=titles[0], hit_ids=list(seen))
        top = request.passages[0]
        yield AnswerSummaryDeltaEvent(text="Stub summary of the top result [1].")
        yield AnswerCitationEvent(marker=1, id=top.document_id, url=top.url, title=top.title)
        yield AnswerUsageEvent(tokens_in=0, tokens_out=0)

    async def health(self) -> DependencyStatus:
        return DependencyStatus(status="up", latency_ms=0)
