"""Hybrid retrieval: BM25 and kNN queried separately, fused with RRF, optionally reranked.

This is the one retrieval entry point. ``/v1/search`` uses it (through :mod:`aisearch.searching`)
and so does ``/v1/answer``. Elasticsearch runs on the Basic licence (ADR-0002), so there is no
native RRF: the backend returns two ranked candidate lists and the fusion happens here.

    passages = await retrieve(services, site, RetrievalQuery(text, locale, limit=20))

**Contract (stable, callers depend on it)**

``retrieve(services, site, query) -> list[Passage]``

* ``site``: the calling site, e.g. ``principal.site``. Only its own index is read.
* ``query.text``, ``query.locale`` (always filtered on), ``query.types`` (any of, empty means
  all) and ``query.taxonomy`` (every vocabulary, any of its terms): the filters of the API.
* ``query.limit``: how many **passages** (chunks) to return at most. Not documents: one document
  can contribute several passages, and a caller that wants N documents asks for more and
  collapses with :func:`aisearch.searching.collapse_to_hits`.
* Returns passages best first, ``source="fused"`` (``score`` is the RRF score) or
  ``source="reranked"`` when a reranker is configured (``RERANKER`` is not ``none``). Scores are
  only comparable within one result. Empty when nothing matches or the site has no index yet.
* With a reranker, at most :data:`RERANK_POOL` passages come back (the rest of the fused list is
  not reranked, so it is dropped rather than mixed in with scores of another scale).
* Raises ``UnavailableError`` (503) when the index is unreachable. If only one of the two legs
  fails (for example kNN), the other leg's results are returned and a warning is logged.
* Query text is never logged (governance.md section 6).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import replace

from aisearch.interfaces import IndexSpec
from aisearch.logconfig import get_logger
from aisearch.models import Passage, RetrievalQuery, SiteRef
from aisearch.services import Services

log = get_logger(__name__)

RRF_K = 60
RERANK_POOL = 100
MIN_CANDIDATES = 50
MAX_CANDIDATES = 500


def fuse_rrf(rankings: Sequence[Sequence[Passage]], *, k: int = RRF_K) -> list[Passage]:
    """Reciprocal rank fusion: a passage's score is the sum over the lists it appears in of
    ``1 / (k + rank)``, ranks starting at 1. Best first; ties go to the passage that ranked
    higher in any list, then to the chunk id, so the order is deterministic."""
    scores: dict[str, float] = {}
    best_rank: dict[str, int] = {}
    first: dict[str, Passage] = {}
    for ranking in rankings:
        for rank, passage in enumerate(ranking, start=1):
            scores[passage.chunk_id] = scores.get(passage.chunk_id, 0.0) + 1.0 / (k + rank)
            best_rank[passage.chunk_id] = min(best_rank.get(passage.chunk_id, rank), rank)
            first.setdefault(passage.chunk_id, passage)
    order = sorted(scores, key=lambda cid: (-scores[cid], best_rank[cid], cid))
    return [replace(first[cid], score=scores[cid], source="fused") for cid in order]


async def retrieve(services: Services, site: SiteRef, query: RetrievalQuery) -> list[Passage]:
    """Hybrid retrieval for one query. The contract is in the module docstring."""
    index = services.index
    embedder = services.embedder
    await index.ensure_index(site, IndexSpec(embedder.dimensions, embedder.model_version))

    candidates = min(max(query.limit * 2, MIN_CANDIDATES), MAX_CANDIDATES)
    leg_query = replace(query, limit=candidates)

    async def keyword() -> list[Passage]:
        return await index.bm25_search(site, leg_query)

    has_words = re.search(r"\w", query.text) is not None

    async def vector() -> list[Passage]:
        if not has_words:  # nothing to embed: only BM25 can say "no match"
            return []

        async def embed() -> list[float]:
            return (await embedder.embed([query.text], kind="query"))[0]

        embedded = await services.query_vectors.get(embedder.model_version, query.text, embed)
        return await index.knn_search(site, embedded, leg_query)

    legs = await asyncio.gather(keyword(), vector(), return_exceptions=True)
    rankings: list[list[Passage]] = []
    failures: list[BaseException] = []
    for name, leg in zip(("bm25", "knn"), legs, strict=True):
        if isinstance(leg, BaseException):
            log.warning("retrieval_leg_failed", leg=name, error_type=type(leg).__name__)
            failures.append(leg)
        else:
            rankings.append(leg)
    legs_run = len(legs) if has_words else 1  # a skipped kNN leg is not a successful one
    if len(failures) >= legs_run:
        raise failures[0]

    fused = fuse_rrf(rankings)
    reranker = services.reranker
    if reranker is not None and fused:
        pool = fused[:RERANK_POOL]
        try:
            return await reranker.rerank(query.text, pool, top_k=min(query.limit, len(pool)))
        except Exception as exc:
            log.warning("rerank_failed", error_type=type(exc).__name__)
    return fused[: query.limit]
