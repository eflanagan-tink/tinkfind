"""Live test against the real Anthropic API (paid, a few cents). Skipped unless ANTHROPIC_API_KEY
is set. Run on purpose: ``ANTHROPIC_API_KEY=... pytest -m live``. Only public sample text."""

from __future__ import annotations

import os

import pytest

from aisearch.config import Settings
from aisearch.llm.claude import ClaudeProvider
from aisearch.models import (
    AnswerCitationEvent,
    AnswerDeclinedEvent,
    AnswerEvent,
    AnswerGroupEvent,
    AnswerInput,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
)
from tests.answer_helpers import passage

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY not set"),
]

PASSAGES = (
    passage(
        1,
        document="100:fr",
        title="Changer un billet",
        text="Vous pouvez changer votre billet en ligne jusqu'à 24 heures avant le départ. "
        "Des frais de 20 $ s'appliquent aux billets Économique.",
    ),
    passage(
        2,
        document="200:fr",
        title="Bagages",
        text="Chaque passager peut voyager avec deux bagages de 23 kg et un bagage à main.",
    ),
)


async def collect(query: str) -> list[AnswerEvent]:
    provider = ClaudeProvider.from_settings(Settings(_env_file=None))
    try:
        return [
            event
            async for event in provider.stream_answer(
                AnswerInput(query=query, locale="fr", passages=PASSAGES)
            )
        ]
    finally:
        await provider.aclose()


async def test_a_supported_question_gets_groups_a_cited_summary_and_usage() -> None:
    events = await collect("Puis-je changer mon billet?")

    assert any(isinstance(e, AnswerGroupEvent) for e in events)
    summary = "".join(e.text for e in events if isinstance(e, AnswerSummaryDeltaEvent))
    assert summary and "[1]" in summary
    citations = [e for e in events if isinstance(e, AnswerCitationEvent)]
    assert citations and {c.id for c in citations} <= {"100:fr", "200:fr"}
    usage = events[-1]
    assert isinstance(usage, AnswerUsageEvent) and usage.tokens_in > 0 and usage.tokens_out > 0


async def test_a_question_the_passages_cannot_answer_is_declined() -> None:
    events = await collect("Quelle est la capitale de l'Australie?")
    assert any(isinstance(e, AnswerDeclinedEvent) for e in events)
    assert not any(isinstance(e, AnswerSummaryDeltaEvent) for e in events)
