"""Fakes and helpers for the answer tests: the Anthropic client is faked (never the layers above
it), the retrieval function is injected, and SSE bodies are parsed back into events."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
from fastapi import FastAPI

from aisearch import registry
from aisearch.api.v1.answer import get_retrieve
from aisearch.config import Settings
from aisearch.interfaces import LLMProvider
from aisearch.llm.claude import ClaudeProvider
from aisearch.models import (
    AnswerEvent,
    AnswerInput,
    DependencyStatus,
    Passage,
    RetrievalQuery,
    SiteRef,
)
from aisearch.services import Services

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def passage(
    n: int,
    *,
    document: str | None = None,
    text: str | None = None,
    title: str | None = None,
    score: float = 1.0,
) -> Passage:
    doc = document or f"{n}:fr"
    return Passage(
        chunk_id=f"{doc}#{n}",
        document_id=doc,
        ordinal=n,
        text=text or f"Texte du passage {n}.",
        url=f"https://www.example.com/fr/page-{doc.split(':')[0]}",
        title=title or f"Page {doc}",
        locale="fr",
        type="page",
        score=score,
        source="reranked",
    )


# Passage 1 and 2 are two chunks of the same page, passage 3 is another page.
PASSAGES = [passage(1, document="123:fr"), passage(2, document="123:fr"), passage(3)]

MODEL_OUTPUT = (
    "@@groups\n"
    "1 | Changer un billet | 1,2\n"
    "2 | Remboursement | 3\n"
    "@@summary\n"
    "Vous pouvez changer votre billet [1] jusqu'a 24 heures avant le depart [2]. "
    "Le remboursement est decrit ailleurs [3]. Voir aussi [99].\n"
)


def chunked(text: str, size: int = 7) -> list[str]:
    """Awkward chunk boundaries on purpose: markers and marker lines get split."""
    return [text[i : i + size] for i in range(0, len(text), size)]


def final_message(
    stop_reason: str = "end_turn",
    *,
    input_tokens: int = 1000,
    output_tokens: int = 200,
    cache_read: int = 0,
    cache_write: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category="cyber") if stop_reason == "refusal" else None,
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
        ),
        _request_id="req_fake",
    )


class FakeStream:
    def __init__(
        self,
        chunks: Sequence[str],
        final: SimpleNamespace,
        *,
        error: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self._chunks, self._final, self._error, self._delay = chunks, final, error, delay
        self.closed = False

    async def __aenter__(self) -> FakeStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.closed = True

    @property
    def text_stream(self) -> AsyncIterator[str]:
        async def generate() -> AsyncIterator[str]:
            for chunk in self._chunks:
                if self._delay:
                    await asyncio.sleep(self._delay)
                yield chunk
            if self._error:
                raise self._error

        return generate()

    async def get_final_message(self) -> SimpleNamespace:
        return self._final


class FakeAnthropic:
    """Stands in for ``anthropic.AsyncAnthropic``: records the arguments of every call."""

    def __init__(
        self,
        stream: Callable[[], FakeStream] | None = None,
        *,
        raises: Exception | None = None,
        api_key: str | None = "sk-ant-fake",
    ) -> None:
        self.api_key = api_key
        self.auth_token = None
        self.credentials = None
        self.calls: list[dict[str, Any]] = []
        self._stream, self._raises = stream, raises
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._open))

    def _open(self, **kwargs: Any) -> FakeStream:
        self.calls.append(kwargs)
        if self._raises:
            raise self._raises
        assert self._stream is not None
        return self._stream()

    async def close(self) -> None:
        return None


def good_stream(**kwargs: Any) -> Callable[[], FakeStream]:
    return lambda: FakeStream(chunked(MODEL_OUTPUT), final_message(**kwargs))


class ScriptedLLM(LLMProvider):
    """A provider that yields given events, optionally slowly or failing."""

    name = "scripted"
    model = "scripted-1"
    prompt_version = "test-1"

    def __init__(
        self,
        events: Sequence[AnswerEvent] = (),
        *,
        delay: float = 0.0,
        raises: Exception | None = None,
        available: bool = True,
    ) -> None:
        self.events, self.delay, self.raises, self._available = events, delay, raises, available
        self.requests: list[AnswerInput] = []

    def available(self) -> bool:
        return self._available

    async def stream_answer(self, request: AnswerInput) -> AsyncIterator[AnswerEvent]:
        self.requests.append(request)
        for event in self.events:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield event
        if self.raises:
            raise self.raises

    async def health(self) -> DependencyStatus:
        return DependencyStatus(status="up", latency_ms=0)


@dataclass
class FakeRetrieval:
    passages: list[Passage] = field(default_factory=lambda: list(PASSAGES))
    error: Exception | None = None
    calls: list[RetrievalQuery] = field(default_factory=list)

    async def __call__(
        self, services: Services, site: SiteRef, query: RetrievalQuery
    ) -> list[Passage]:
        self.calls.append(query)
        if self.error:
            raise self.error
        return self.passages


def install(app: FastAPI, retrieval: FakeRetrieval | None = None) -> FakeRetrieval:
    retrieval = retrieval or FakeRetrieval()
    app.dependency_overrides[get_retrieve] = lambda: retrieval
    return retrieval


def register_llm(provider: Callable[[Settings], LLMProvider]) -> None:
    registry.register("llm_provider", "fake", provider)


def parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    """``(event name, data)`` pairs. Comment lines (keepalives) are skipped, per the contract."""
    events = []
    for block in body.split("\n\n"):
        lines = [line for line in block.split("\n") if line and not line.startswith(":")]
        if not lines:
            continue
        assert lines[0].startswith("event: ") and lines[1].startswith("data: "), block
        assert len(lines) == 2  # one single-line JSON data per event
        events.append((lines[0][7:], json.loads(lines[1][6:])))
    return events


def names(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [name for name, _ in events]


def last(events: list[tuple[str, dict[str, Any]]], name: str) -> dict[str, Any]:
    return next(data for event, data in reversed(events) if event == name)


async def answer(
    client: httpx.AsyncClient, key: str, **body: Any
) -> tuple[httpx.Response, list[tuple[str, dict[str, Any]]]]:
    payload = {"query": "changer mon billet", "locale": "fr", "limit": 10} | body
    response = await client.post(
        "/v1/answer", json=payload, headers={"Authorization": f"Bearer {key}"}
    )
    events = parse_sse(response.text) if response.status_code == 200 else []
    return response, events


def claude(settings: Settings, fake: FakeAnthropic) -> ClaudeProvider:
    return ClaudeProvider(settings, client=fake)  # type: ignore[arg-type]
