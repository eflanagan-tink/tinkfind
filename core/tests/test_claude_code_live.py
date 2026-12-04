"""Live test against the real Claude Code CLI (the owner's plan, a few short calls). Skipped unless
``AISEARCH_LIVE_CLAUDE_CODE=1``. Run on purpose:
``AISEARCH_LIVE_CLAUDE_CODE=1 pytest -m live_cli -s`` (``-s`` shows the measured latency). Only
public sample text."""

from __future__ import annotations

import os
import time

import pytest

from aisearch.config import Settings
from aisearch.llm.claude_code import ClaudeCodeProvider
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
    pytest.mark.live_cli,
    pytest.mark.skipif(
        os.environ.get("AISEARCH_LIVE_CLAUDE_CODE") != "1",
        reason="AISEARCH_LIVE_CLAUDE_CODE is not 1",
    ),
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
    provider = ClaudeCodeProvider.from_settings(Settings(_env_file=None, app_env="local"))
    started = time.perf_counter()
    first: float | None = None
    events: list[AnswerEvent] = []
    async for event in provider.stream_answer(
        AnswerInput(query=query, locale="fr", passages=PASSAGES)
    ):
        if first is None and not isinstance(event, AnswerUsageEvent):
            first = time.perf_counter() - started
        events.append(event)
    total = time.perf_counter() - started
    print(f"\n[claude-code live] first event {first:.2f}s, total {total:.2f}s")
    return events


async def test_health_runs_the_real_cli_without_a_model_call() -> None:
    provider = ClaudeCodeProvider.from_settings(Settings(_env_file=None, app_env="local"))
    status = await provider.health()
    assert status.status == "up" and provider.available()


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
