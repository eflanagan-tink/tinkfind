"""A tiny synthetic site, query set and fake LLM for the eval harness tests. Nothing here is VIA
Rail content or collected data: the documents are invented, on example.com."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx

from aisearch import registry
from aisearch.config import Settings
from aisearch.interfaces import LLMProvider
from aisearch.models import (
    AnswerCitationEvent,
    AnswerDeclinedEvent,
    AnswerEvent,
    AnswerGroupEvent,
    AnswerInput,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
    DependencyStatus,
)
from tests.conftest import bearer

BASE = "https://www.example.com"  # a domain the conftest tenant registers
DOCS = [
    ("chg:en", "en", "Change a reservation",
     "You can change a reservation online. Change your reservation before departure."),
    ("bag:en", "en", "Baggage allowance",
     "Each passenger may bring two bags. Baggage rules for checked baggage."),
    ("pet:en", "en", "Travelling with pets",
     "Pets are allowed in the pet car. Book a pet space."),
    ("acc:en", "en", "Accessibility services",
     "Accessibility services help passengers with reduced mobility board the train."),
    ("fare:en", "en", "Fares and conditions",
     "Fares conditions apply when you change a reservation. See fares."),
    ("chg:fr", "fr", "Modifier une reservation",
     "Vous pouvez modifier une reservation en ligne avant le depart."),
    ("bag:fr", "fr", "Bagages", "Chaque voyageur a droit a deux bagages enregistres."),
    ("pet:fr", "fr", "Animaux de compagnie", "Les animaux sont acceptes dans la voiture dediee."),
]  # fmt: skip

PII = {"reviewed_by": "test", "signed_off_by": "test", "date": "2026-12-03"}


def row(
    qid: str, query: str, locale: str, expected: dict[str, int], **extra: Any
) -> dict[str, Any]:
    """A valid non-example record (schema: pii_review, source, labelled_by, index_snapshot)."""
    return {
        "qid": qid,
        "query": query,
        "locale": locale,
        "expected_behavior": "answer" if expected else "refuse",
        "expected": [{"doc": doc, "grade": grade} for doc, grade in expected.items()],
        "source": "synthetic",
        "pii_review": PII,
        "labelled_by": ["test-a", "test-b"],
        "index_snapshot": "eval-selftest",
    } | extra


# Hand-computed against DOCS, see test_evals.py for the arithmetic.
QUERIES = [
    row("Q-001", "change a reservation", "en", {"chg:en": 3, "fare:en": 1, "gone:en": 2}),
    row("Q-002", "baggage allowance", "en", {"bag:en": 3}),
    row("Q-003", "change a reservation", "en", {"fare:en": 2}),
    row("Q-004", "pets allowed", "en", {"pet:en": 1}),
    row("Q-005", "weather forecast tomorrow", "en", {}),
    row("Q-006", "baggage lottery numbers", "en", {}),
    row("Q-007", "modifier une reservation", "fr", {"chg:fr": 3}),
    row("Q-008", "bagages enregistres", "fr", {"gone:fr": 3}),
]


def write_queries(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


async def index_documents(client: httpx.AsyncClient, secret: str) -> None:
    documents = [
        {
            "id": doc_id,
            "url": f"{BASE}/{locale}/{doc_id.split(':')[0]}",
            "title": title,
            "body": body,
            "locale": locale,
            "type": "page",
            "access": "public",
            "updated_at": "2026-11-20T15:04:05Z",
        }
        for doc_id, locale, title, body in DOCS
    ]
    response = await client.post(
        "/v1/documents:bulk",
        json={"generation": "selftest", "documents": documents},
        headers=bearer(secret),
    )
    assert response.status_code == 200 and response.json()["accepted"] == len(documents), (
        response.text
    )


class SelfTestLLM(LLMProvider):
    """Declines when the query mentions the weather, otherwise cites the top passage only. It
    reports 1000 tokens in and 200 out, which the core prices at $0.008 with the default rates."""

    name = "selftest"
    model = "selftest-1"

    async def stream_answer(self, request: AnswerInput) -> AsyncIterator[AnswerEvent]:
        if "weather" in request.query:
            yield AnswerDeclinedEvent()
        else:
            top = request.passages[0]
            yield AnswerGroupEvent(position=1, title=top.title, hit_ids=[top.document_id])
            yield AnswerSummaryDeltaEvent(text="Summary [1].")
            yield AnswerCitationEvent(marker=1, id=top.document_id, url=top.url, title=top.title)
        yield AnswerUsageEvent(tokens_in=1000, tokens_out=200)

    async def health(self) -> DependencyStatus:
        return DependencyStatus(status="up", latency_ms=0)


class UnavailableLLM(SelfTestLLM):
    name = "selftest-down"

    def available(self) -> bool:
        return False


def register_llm(provider: Callable[[], LLMProvider]) -> str:
    """Register ``provider`` as the ``llm_provider`` named ``selftest`` and return the name."""
    registry.LLM_PROVIDERS["selftest"] = lambda _settings: provider()
    return "selftest"


def selftest_settings(make_settings: Callable[..., Settings], **overrides: object) -> Settings:
    return make_settings(llm_provider="selftest", **overrides)
