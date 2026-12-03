"""The eval harness against the real local Elasticsearch (marked ``integration``, skipped when it
is not reachable). The synthetic site is indexed under a throwaway ``zz-test-<random>`` prefix and
deleted afterwards. Real BM25 and kNN rank near-ties differently from the in-memory index, so this
checks only what does not depend on them: documents that are the only match, and documents that
do not exist."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from aisearch.backends.elasticsearch import ElasticsearchIndexBackend
from aisearch.config import Settings
from aisearch.evals.client import CoreClient
from aisearch.evals.report import build_report
from aisearch.evals.runner import run_eval
from aisearch.evals.schema import Query
from aisearch.models import SiteRef
from tests import eval_helpers as h
from tests.conftest import TenantKeys, services_of

pytestmark = pytest.mark.integration


@pytest.fixture
async def es_settings() -> Settings:
    settings = Settings()  # ../.env: URL and credentials of the local Elasticsearch
    probe = ElasticsearchIndexBackend.from_settings(settings)
    try:
        if (await probe.health()).status != "up":
            pytest.skip("Elasticsearch is not reachable (docker compose up -d)")
    finally:
        await probe.aclose()
    return settings


@pytest.fixture
def prefix() -> str:
    return f"zz-test-{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
async def _remove_test_indexes(es_settings: Settings, prefix: str) -> AsyncIterator[None]:
    yield
    cleaner = ElasticsearchIndexBackend.from_settings(es_settings)
    try:
        listed = await cleaner._client.get(
            f"/_cat/indices/{prefix}-*", params={"format": "json", "h": "index"}
        )
        if listed.status_code == 200:
            for entry in listed.json():
                await cleaner._client.delete(f"/{entry['index']}")
    finally:
        await cleaner.aclose()


@pytest.fixture
def settings(
    make_settings: Callable[..., Settings], es_settings: Settings, prefix: str
) -> Settings:
    h.register_llm(h.SelfTestLLM)
    return h.selftest_settings(
        make_settings,
        index_backend="elasticsearch",
        index_prefix=prefix,
        elasticsearch_url=es_settings.elasticsearch_url,
        elasticsearch_username=es_settings.elasticsearch_username,
        elasticsearch_password=es_settings.elasticsearch_password,
    )


async def test_harness_against_the_real_index(
    app: object, client: httpx.AsyncClient, tenant: TenantKeys, prefix: str
) -> None:
    await h.index_documents(client, tenant.secret)
    site = SiteRef(tenant.tenant_id, "demo", f"{prefix}-demo", ("fr", "en"))
    await services_of(app).index.refresh(site)  # type: ignore[arg-type, attr-defined]

    wanted = {"Q-002", "Q-007", "Q-008"}  # the only match, the only match, a missing document
    queries = [Query.from_record(r) for r in h.QUERIES if r["qid"] in wanted]
    core = CoreClient(client, tenant.secret, end_user_ip=lambda i: f"198.51.100.{1 + i}")
    run = await run_eval(core, queries, answers=True)
    report = build_report(
        run,
        queries,
        core_url="http://test",
        queries_file="selftest",
        answers=True,
        include_examples=False,
        skipped_examples=0,
    )
    ranks = {r["qid"]: r["search"]["first_relevant_rank"] for r in report["rows"]}
    assert ranks == {"Q-002": 1, "Q-007": 1, "Q-008": None}
    en, fr = report["locales"]["en"]["metrics"], report["locales"]["fr"]["metrics"]
    assert (en["recall_at_5"]["value"], en["mrr_at_10"]["value"]) == (1.0, 1.0)
    assert (fr["recall_at_5"]["value"], fr["mrr_at_10"]["value"]) == (0.5, 0.5)
    assert en["cost_per_answer_usd"]["value"] == pytest.approx(0.008)
    assert report["hard_rules"] == {
        "citations_outside_retrieved": 0,
        "citations_outside_retrieved_detail": [],
        "request_errors": 0,
    }
