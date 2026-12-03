"""The metrics added for observability: no-result rate, dependency health, bounded labels."""

from __future__ import annotations

import re

import httpx
from fastapi import FastAPI

from tests.conftest import DOCUMENT, SEARCH_BODY, FakeIndex, TenantKeys, bearer, services_of


def sample(text: str, name: str, **labels: str) -> float:
    """The value of one series in a text exposition, 0.0 when it does not exist."""
    for line in text.splitlines():
        match = re.match(rf"^{name}(\{{(.*)\}})? (\S+)$", line)
        if not match:
            continue
        found = dict(re.findall(r'(\w+)="([^"]*)"', match.group(2) or ""))
        if all(found.get(k) == v for k, v in labels.items()):
            return float(match.group(3))
    return 0.0


async def test_hit_and_zero_hit_searches_are_counted_by_locale(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    headers = bearer(tenant.secret)
    await client.put(f"/v1/documents/{DOCUMENT['id']}", json=DOCUMENT, headers=headers)
    posts = [
        SEARCH_BODY,  # fr: finds the document
        SEARCH_BODY | {"filters": {"type": ["post"]}},  # fr: filtered to nothing
        SEARCH_BODY | {"locale": "en"},  # en: no documents
    ]
    for body in posts:
        assert (await client.post("/v1/search", json=body, headers=headers)).status_code == 200

    text = (await client.get("/metrics")).text
    queries = "aisearch_search_queries_total"
    assert sample(text, queries, endpoint="search", locale="fr", outcome="results") == 1
    assert sample(text, queries, endpoint="search", locale="fr", outcome="no_result") == 1
    assert sample(text, queries, endpoint="search", locale="en", outcome="no_result") == 1
    assert not [ln for ln in text.splitlines() if queries in ln and "tenant=" in ln]


async def test_a_zero_hit_answer_request_is_counted(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    response = await client.post("/v1/answer", json=SEARCH_BODY, headers=bearer(tenant.secret))
    assert response.status_code == 200
    text = (await client.get("/metrics")).text
    assert (
        sample(text, "aisearch_search_queries_total", endpoint="answer", outcome="no_result") == 1
    )


async def test_dependency_gauge_follows_the_index_and_is_fresh_at_every_scrape(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    text = (await client.get("/metrics")).text
    for dependency in ("index", "llm", "tenant_store"):
        assert sample(text, "aisearch_dependency_up", dependency=dependency) == 1

    index = services_of(app).index
    assert isinstance(index, FakeIndex)
    index.up = False
    text = (await client.get("/metrics")).text  # no /health call in between
    assert sample(text, "aisearch_dependency_up", dependency="index") == 0
    assert sample(text, "aisearch_dependency_up", dependency="llm") == 1


async def test_a_route_label_is_the_template_even_when_a_parameter_repeats_part_of_it(
    client: httpx.AsyncClient, tenant: TenantKeys
) -> None:
    # The generation "complete" appears twice in the path: a label rebuilt by searching the path
    # for the parameter value would put the placeholder in the wrong place.
    await client.post("/v1/reindex/complete:complete", headers=bearer(tenant.secret))
    await client.get("/health")
    text = (await client.get("/metrics")).text
    assert 'route="/v1/reindex/{generation}:complete"' in text
    assert "complete:complete" not in text
    # The prefix of /v1 is part of the label, so /v1/health and /health stay apart.
    assert 'route="/health"' in text
