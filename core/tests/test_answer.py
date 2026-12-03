"""``POST /v1/answer`` through the real ASGI app: event order and shapes (openapi.yaml), validation
of provider output, and every degraded-mode trigger. The LLM is a scripted provider or the real
ClaudeProvider over a faked Anthropic client; retrieval is injected."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import anthropic
import httpx
import pytest
from fastapi import FastAPI

from aisearch.api.sse import KEEPALIVE, with_keepalive
from aisearch.interfaces import LLMProvider, LLMUnavailableError
from aisearch.llm.budget import TokenBudget
from aisearch.models import (
    AnswerCitationEvent,
    AnswerDeclinedEvent,
    AnswerDoneEvent,
    AnswerGroupEvent,
    AnswerResultsEvent,
    AnswerSummaryDeltaEvent,
    AnswerUsageEvent,
)
from tests.answer_helpers import (
    PASSAGES,
    REQUEST,
    FakeAnthropic,
    FakeRetrieval,
    FakeStream,
    ScriptedLLM,
    answer,
    claude,
    final_message,
    good_stream,
    install,
    last,
    names,
)
from tests.conftest import TenantKeys, bearer, services_of

HIT_IDS = ["123:fr", "3:fr"]  # PASSAGES holds two chunks of 123:fr and one of 3:fr

GOOD_EVENTS = [
    AnswerGroupEvent(position=7, title="Billets", hit_ids=["3:fr", "123:fr"]),
    AnswerSummaryDeltaEvent(text="Changez-le en ligne [1]."),
    AnswerCitationEvent(marker=1, id="123:fr", url=PASSAGES[0].url, title="Page 123:fr"),
    AnswerUsageEvent(tokens_in=1000, tokens_out=200),
]


def use(app: FastAPI, llm: LLMProvider, **settings: object) -> FakeRetrieval:
    services = services_of(app)
    services.llm = llm
    for key, value in settings.items():
        setattr(services.settings, key, value)
    services.llm_budget = TokenBudget(services.settings.llm_daily_token_budget_per_site)
    return install(app)


# --- the happy path ---------------------------------------------------------------------


async def test_events_follow_the_contract_in_order(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    use(
        app,
        ScriptedLLM(
            [
                AnswerGroupEvent(
                    position=7, title="Billets", hit_ids=["3:fr", "bogus:fr", "123:fr"]
                ),
                AnswerSummaryDeltaEvent(text="Changez-le en ligne [1]."),
                AnswerCitationEvent(marker=1, id="123:fr", url="https://evil.example", title="x"),
                AnswerCitationEvent(marker=2, id="not-in-results:fr", url="https://a.b", title="y"),
                AnswerUsageEvent(tokens_in=10, tokens_out=5),
            ]
        ),
    )
    response, events = await answer(client, tenant.secret)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert "no-cache" in response.headers["cache-control"]
    assert names(events) == ["results", "group", "summary.delta", "citation", "done"]

    results = AnswerResultsEvent.model_validate(events[0][1])
    assert results.degraded is False and [h.id for h in results.hits] == HIT_IDS
    assert [h.score for h in results.hits] == [1.0, 1.0]  # rescaled to the contract's 0..1
    assert results.hits[0].snippet == "Texte du passage 1."  # the best chunk supplies the snippet

    group = AnswerGroupEvent.model_validate(events[1][1])
    assert (group.position, group.hit_ids) == (1, ["3:fr", "123:fr"])  # renumbered, unknown id gone
    AnswerSummaryDeltaEvent.model_validate(events[2][1])
    citation = AnswerCitationEvent.model_validate(events[3][1])
    # url and title come from the hit that was returned, not from the provider; the citation
    # to a document outside the results was dropped.
    assert (citation.id, citation.url, citation.title) == (
        "123:fr",
        PASSAGES[0].url,
        "Page 123:fr",
    )
    assert events[4][1] == {"degraded": False, "reason": None}
    AnswerDoneEvent.model_validate(events[4][1])


async def test_full_path_with_claude_redacts_the_query_and_records_tokens_and_cost(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    services = services_of(app)
    fake = FakeAnthropic(good_stream(input_tokens=300, cache_read=900, cache_write=100))
    retrieval = use(app, claude(services.settings, fake))

    query = "changer billet X7K9QP écrire à marie@example.com"
    _, events = await answer(client, tenant.secret, query=query)

    assert names(events)[0] == "results" and names(events)[-1] == "done"
    assert last(events, "done") == {"degraded": False, "reason": None}
    assert [e[1]["marker"] for e in events if e[0] == "citation"] == [1, 2]
    assert retrieval.calls[0].text == query  # retrieval stays on Tink hosting: original text
    prompt = fake.calls[0]["messages"][0]["content"]
    assert "[REFERENCE]" in prompt and "[EMAIL]" in prompt
    assert "X7K9QP" not in prompt and "marie" not in prompt

    # 300 fresh + 900 cache reads + 100 cache writes in, 200 out: Opus 5.5 prices per million.
    metrics = services.metrics.render().decode()
    assert 'aisearch_llm_tokens_total{kind="input",tenant="demo"} 300.0' in metrics
    assert 'aisearch_llm_tokens_total{kind="cache_read",tenant="demo"} 900.0' in metrics
    assert 'aisearch_llm_tokens_total{kind="output",tenant="demo"} 200.0' in metrics
    expected = (300 * 4 + 200 * 20 + 900 * 0.20 + 100 * 5.0) / 1_000_000
    line = next(
        m for m in metrics.splitlines() if m.startswith("aisearch_llm_cost_usd_total{tenant=")
    )
    assert float(line.rsplit(" ", 1)[1]) == pytest.approx(expected)
    assert 'aisearch_answers_total{degraded_reason="none"} 1.0' in metrics


async def test_the_site_model_override_reaches_the_provider(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    llm = ScriptedLLM(GOOD_EVENTS)
    use(app, llm, llm_site_models={"demo": "claude-sonnet-5-5"})
    await answer(client, tenant.secret)
    assert llm.requests[0].model == "claude-sonnet-5-5"


async def test_declining_is_a_fixed_localised_sentence_and_not_degraded(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    use(app, ScriptedLLM([AnswerDeclinedEvent(), AnswerUsageEvent(tokens_in=5, tokens_out=5)]))
    _, events = await answer(client, tenant.secret)
    assert names(events) == ["results", "summary.delta", "done"]
    assert "ne contiennent pas de réponse" in events[1][1]["text"]
    assert events[2][1] == {"degraded": False, "reason": None}


async def test_no_retrieved_passages_means_no_llm_call(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    llm = ScriptedLLM(GOOD_EVENTS)
    install(app, FakeRetrieval(passages=[]))
    services_of(app).llm = llm
    _, events = await answer(client, tenant.secret)
    assert events == [
        ("results", {"degraded": False, "hits": []}),
        ("done", {"degraded": False, "reason": None}),
    ]
    assert llm.requests == []  # the LLM never answers without sources


# --- degraded mode: every trigger -> plain results and the right reason ----------------


def _claude_failing(app: FastAPI, failure: Exception) -> LLMProvider:
    return claude(services_of(app).settings, FakeAnthropic(raises=failure))


def _claude_refusing(app: FastAPI) -> LLMProvider:
    return claude(
        services_of(app).settings, FakeAnthropic(lambda: FakeStream([], final_message("refusal")))
    )


DEGRADED_CASES: dict[str, tuple[Callable[[FastAPI], LLMProvider], dict[str, object], str, bool]] = {
    # name: (provider, settings, reason, results.degraded known up front)
    "unconfigured": (lambda app: ScriptedLLM(available=False), {}, "llm_unavailable", True),
    "claude without credentials": (
        lambda app: claude(services_of(app).settings, FakeAnthropic(good_stream(), api_key=None)),
        {},
        "llm_unavailable",
        True,
    ),
    "provider error": (
        lambda app: ScriptedLLM(raises=LLMUnavailableError("boom")),
        {},
        "llm_unavailable",
        False,
    ),
    "sdk connection error": (
        lambda app: _claude_failing(app, anthropic.APIConnectionError(request=REQUEST)),
        {},
        "llm_unavailable",
        False,
    ),
    "sdk timeout": (
        lambda app: _claude_failing(app, anthropic.APITimeoutError(request=REQUEST)),
        {},
        "llm_timeout",
        False,
    ),
    "first token too slow": (
        lambda app: ScriptedLLM(GOOD_EVENTS, delay=0.5),
        {"llm_first_token_timeout_seconds": 0.05},
        "llm_timeout",
        False,
    ),
    "refusal": (_claude_refusing, {}, "output_rejected", False),
    "answers switched off": (
        lambda app: ScriptedLLM(GOOD_EVENTS),
        {"answers_enabled": False},
        "answers_disabled",
        True,
    ),
}


@pytest.mark.parametrize("case", DEGRADED_CASES)
async def test_each_degraded_trigger_gives_plain_results_and_its_reason(
    case: str, app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    make_llm, overrides, reason, known_upfront = DEGRADED_CASES[case]
    use(app, make_llm(app), **overrides)
    response, events = await answer(client, tenant.secret)

    assert response.status_code == 200  # never an HTTP error for an LLM problem
    assert names(events) == ["results", "done"]  # no group, summary.delta or citation
    results = AnswerResultsEvent.model_validate(events[0][1])
    assert [h.id for h in results.hits] == HIT_IDS  # the plain results are all there
    assert results.degraded is known_upfront
    assert events[1][1] == {"degraded": True, "reason": reason}
    assert f'degraded_reason="{reason}"' in services_of(app).metrics.render().decode()


async def test_total_timeout_after_a_partial_summary_tells_the_client_to_discard_it(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    slow = [AnswerSummaryDeltaEvent(text=f"mot {n} ") for n in range(50)]
    use(
        app,
        ScriptedLLM(slow, delay=0.02),
        llm_first_token_timeout_seconds=1.0,
        llm_total_timeout_seconds=0.15,
    )
    _, events = await answer(client, tenant.secret)
    assert names(events)[0] == "results" and 0 < names(events).count("summary.delta") < 50
    assert events[-1] == ("done", {"degraded": True, "reason": "llm_timeout"})


async def test_over_budget_the_next_answer_is_plain_results(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    llm = ScriptedLLM(GOOD_EVENTS)
    use(app, llm, llm_daily_token_budget_per_site=1000)
    _, first = await answer(client, tenant.secret)  # uses 1,200 tokens
    assert last(first, "done")["degraded"] is False

    response, second = await answer(client, tenant.secret)
    assert response.status_code == 200 and names(second) == ["results", "done"]
    assert second[0][1]["degraded"] is True
    assert second[1][1] == {"degraded": True, "reason": "budget_exceeded"}
    assert len(llm.requests) == 1  # not called the second time


async def test_a_failing_redaction_fails_closed_without_calling_the_llm(
    app: FastAPI,
    client: httpx.AsyncClient,
    tenant: TenantKeys,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_: str) -> str:
        raise RuntimeError("redaction exploded")

    monkeypatch.setattr("aisearch.answering.redact_query", broken)
    llm = ScriptedLLM(GOOD_EVENTS)
    use(app, llm)
    _, events = await answer(client, tenant.secret)
    assert events[-1] == ("done", {"degraded": True, "reason": "redaction_error"})
    assert events[0][1]["degraded"] is True and llm.requests == []


async def test_a_summary_without_a_single_valid_citation_is_rejected(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    use(
        app,
        ScriptedLLM(
            [
                AnswerSummaryDeltaEvent(text="Un fait sans source."),
                AnswerCitationEvent(marker=1, id="elsewhere:fr", url="https://a.b", title="z"),
            ]
        ),
    )
    _, events = await answer(client, tenant.secret)
    assert "citation" not in names(events)  # the unknown one was dropped...
    assert events[-1] == (
        "done",
        {"degraded": True, "reason": "output_rejected"},
    )  # ...so: no summary


# --- errors --------------------------------------------------------------------------------


async def test_a_retrieval_failure_is_an_http_error_not_a_stream(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    use(app, ScriptedLLM(GOOD_EVENTS))
    install(app, FakeRetrieval(error=ConnectionError("elasticsearch is down")))
    response = await client.post(
        "/v1/answer", json={"query": "billet", "locale": "fr"}, headers=bearer(tenant.secret)
    )
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/problem+json")
    assert "elasticsearch" not in response.text  # no internals


async def test_a_bug_after_the_stream_started_is_an_error_event_instead_of_done(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    use(app, ScriptedLLM(GOOD_EVENTS[:2], raises=ValueError("a bug")))
    response, events = await answer(client, tenant.secret)
    assert response.status_code == 200
    assert names(events) == ["results", "group", "summary.delta", "error"]  # error replaces done
    problem = events[-1][1]
    assert problem["type"] == "urn:tink:ai-search:problem:internal-error"
    assert problem["status"] == 500 and problem["request_id"] == response.headers["x-request-id"]
    assert "a bug" not in response.text


async def test_answer_still_refuses_what_the_contract_refuses(
    app: FastAPI, client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    use(app, ScriptedLLM(GOOD_EVENTS))
    response = await client.post(
        "/v1/answer",
        json={"query": "q", "locale": "fr", "cursor": "abc"},
        headers=bearer(tenant.secret),
    )
    assert response.status_code == 422


# --- keepalive ---------------------------------------------------------------------------------


async def test_an_idle_stream_gets_keepalive_comments_and_closes_its_source() -> None:
    closed = asyncio.Event()

    async def slow_frames():
        try:
            await asyncio.sleep(0.12)
            yield "event: done\ndata: {}\n\n"
            await asyncio.sleep(10)
            yield "never"
        finally:
            closed.set()

    seen = []
    stream = with_keepalive(slow_frames(), interval=0.04)
    async for frame in stream:
        seen.append(frame)
        if frame != KEEPALIVE:
            break
    await stream.aclose()
    assert seen[0] == KEEPALIVE and seen.count(KEEPALIVE) >= 2
    assert seen[-1].startswith("event: done")
    assert closed.is_set()  # a client that leaves stops the producer
