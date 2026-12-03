"""Hybrid retrieval: RRF fusion, the lexical reranker, degradation when one leg fails, snippets."""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from aisearch import registry
from aisearch.errors import UnavailableError
from aisearch.ingestion import IngestionService
from aisearch.models import Document, Passage, RetrievalQuery, SiteRef
from aisearch.rerankers.lexical import LexicalReranker
from aisearch.retrieval import fuse_rrf, retrieve
from aisearch.searching import collapse_to_hits, make_snippet
from tests.conftest import DOCUMENT, services_of
from tests.memory_index import MemoryIndex

SITE = SiteRef("t1", "demo", "aisearch-demo", ("fr", "en"))


def passage(chunk_id: str, *, text: str = "", title: str = "", score: float = 1.0) -> Passage:
    document_id, _, ordinal = chunk_id.partition("#")
    return Passage(
        chunk_id, document_id, int(ordinal or 0), text, "https://x.test", title, "fr", "page",
        score, "bm25",
    )  # fmt: skip


def test_rrf_orders_by_summed_reciprocal_rank() -> None:
    bm25 = [passage("a#0"), passage("b#0"), passage("c#0")]
    knn = [passage("c#0"), passage("a#0"), passage("d#0")]
    fused = fuse_rrf([bm25, knn], k=60)
    assert [p.chunk_id for p in fused] == ["a#0", "c#0", "b#0", "d#0"]
    assert fused[0].score == pytest.approx(1 / 61 + 1 / 62)
    assert fused[1].score == pytest.approx(1 / 63 + 1 / 61)
    assert {p.source for p in fused} == {"fused"}


def test_rrf_ties_are_deterministic() -> None:
    # x and y each appear once at rank 1, in different lists: equal score, id decides.
    assert [p.chunk_id for p in fuse_rrf([[passage("y#0")], [passage("x#0")]])] == ["x#0", "y#0"]
    assert fuse_rrf([]) == []


async def test_lexical_reranker_prefers_the_passage_that_repeats_the_query_words() -> None:
    vague = passage("v#0", text="Informations generales sur nos services.", title="Services")
    exact = passage("e#0", text="Comment changer votre billet en ligne.", title="Billets")
    ranked = await LexicalReranker().rerank("changer mon billet", [vague, exact], top_k=1)
    assert [p.chunk_id for p in ranked] == ["e#0"]
    assert ranked[0].source == "reranked"


async def seed(app: FastAPI) -> None:
    ingestion = IngestionService(services_of(app))
    for number, locale, title, body in [
        (1, "fr", "Changer un billet", "Vous pouvez changer votre billet avant le depart."),
        (2, "fr", "Bagages", "Chaque voyageur a droit a deux bagages."),
        (1, "en", "Change a ticket", "You can change your ticket before departure."),
    ]:
        document = Document.model_validate(
            DOCUMENT | {"id": f"{number}:{locale}", "locale": locale, "title": title, "body": body}
        )
        await ingestion.upsert_document(SITE, document)


async def test_retrieve_fuses_both_legs_within_the_locale(app: FastAPI) -> None:
    await seed(app)
    passages = await retrieve(services_of(app), SITE, RetrievalQuery("changer billet", "fr", 10))
    assert passages[0].document_id == "1:fr"
    assert {p.document_id for p in passages} <= {"1:fr", "2:fr"}  # never the English document
    assert {p.source for p in passages} == {"fused"}
    assert len(await retrieve(services_of(app), SITE, RetrievalQuery("billet", "fr", 1))) == 1


async def test_retrieve_survives_one_failing_leg_but_not_both(app: FastAPI) -> None:
    await seed(app)
    services = services_of(app)
    index = services.index
    assert isinstance(index, MemoryIndex)

    async def down(*_args: object, **_kwargs: object) -> list[Passage]:
        raise UnavailableError("down")

    query = RetrievalQuery("changer billet", "fr", 10)
    index.knn_search = down  # type: ignore[method-assign]
    assert (await retrieve(services, SITE, query))[0].document_id == "1:fr"  # BM25 only
    index.bm25_search = down  # type: ignore[method-assign]
    with pytest.raises(UnavailableError):
        await retrieve(services, SITE, query)


async def test_a_repeated_query_is_embedded_once_per_model_version(app: FastAPI) -> None:
    await seed(app)
    services = services_of(app)
    embedder = services.embedder
    embedded: list[str] = []
    embed = embedder.embed

    async def counting(texts, **kwargs):  # type: ignore[no-untyped-def]
        embedded.extend(texts)
        return await embed(texts, **kwargs)

    embedder.embed = counting  # type: ignore[method-assign]
    query = RetrievalQuery("changer billet", "fr", 10)
    first = await retrieve(services, SITE, query)
    again = await retrieve(services, SITE, query)
    assert embedded == ["changer billet"]  # the second retrieval reused the vector
    assert [p.chunk_id for p in again] == [p.chunk_id for p in first]

    embedder.model_version = "another-model"  # type: ignore[misc]
    await retrieve(services, SITE, query)
    assert embedded == ["changer billet", "changer billet"]


async def test_a_configured_reranker_reorders_and_marks_the_passages(app: FastAPI) -> None:
    await seed(app)
    services = services_of(app)
    services.__dict__["reranker"] = registry.create_reranker(
        services.settings.model_copy(update={"reranker": "lexical"})
    )
    passages = await retrieve(services, SITE, RetrievalQuery("changer billet", "fr", 10))
    assert passages[0].document_id == "1:fr"
    assert {p.source for p in passages} == {"reranked"}


def test_hits_are_one_per_document_best_chunk_first_with_normalised_scores() -> None:
    passages = [
        passage("a:fr#2", text="meilleur passage", score=0.04),
        passage("b:fr#0", text="autre page", score=0.03),
        passage("a:fr#0", text="moins bon passage", score=0.02),
    ]
    hits = collapse_to_hits(passages, "passage")
    assert [h.id for h in hits] == ["a:fr", "b:fr"]
    assert hits[0].snippet == "meilleur passage"
    assert hits[0].score == 1.0
    assert hits[1].score == pytest.approx(0.75)


def test_snippet_starts_at_the_sentence_that_matches_and_stays_short() -> None:
    text = (
        "Introduction generale sur le service. " * 6
        + "Le remboursement du billet est possible jusqu'a 24 heures. "
        + "Autres details sans rapport. " * 10
    )
    snippet = make_snippet(text, "remboursement billet")
    assert snippet.startswith("Le remboursement du billet")
    assert len(snippet) <= 305
    assert make_snippet("Court texte.", "texte") == "Court texte."
    assert len(make_snippet("mot " * 500, "mot")) <= 305  # one endless sentence
