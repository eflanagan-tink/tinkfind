"""``/v1/search``: retrieval, one hit per document, snippets, cursor pagination.

:func:`collapse_to_hits` and :func:`make_snippet` are shared with ``/v1/answer``, whose
``results`` event carries "the ranked hits, as in /v1/search".
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Sequence

from aisearch.api.schemas import SearchRequest, SearchResponse
from aisearch.errors import ValidationProblem
from aisearch.models import Hit, Passage, RetrievalQuery, SiteRef
from aisearch.retrieval import retrieve
from aisearch.services import Services
from aisearch.text import content_tokens, tokenize

MAX_HITS = 100  # ranking depth per query (openapi.yaml, proposal)
CHUNK_DEPTH = 150  # passages retrieved to fill up to MAX_HITS documents
CURSOR_TTL_SECONDS = 600  # openapi.yaml, proposal
SNIPPET_CHARS = 300
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def make_snippet(text: str, query: str, *, max_chars: int = SNIPPET_CHARS) -> str:
    """A plain-text excerpt of ``text`` of at most ``max_chars`` characters, starting at the
    sentence that shares the most words with ``query`` (the first one if none does)."""
    return _snippet(text, frozenset(content_tokens(query)), max_chars)


def _snippet(text: str, terms: frozenset[str], max_chars: int) -> str:
    """:func:`make_snippet` for query terms that are already folded."""
    flat = " ".join(text.split())
    if len(flat) <= max_chars:
        return flat
    sentences = _SENTENCE_END.split(flat)
    scores = [len(terms.intersection(tokenize(s))) for s in sentences]
    start = scores.index(max(scores))
    excerpt = ""
    for sentence in sentences[start:]:
        candidate = f"{excerpt} {sentence}".strip()
        if len(candidate) > max_chars:
            break
        excerpt = candidate
    if excerpt:
        return excerpt if excerpt == " ".join(sentences[start:]) else f"{excerpt} …"
    # One sentence longer than the budget: cut it at a word boundary, near the first query word.
    words = sentences[start].split()
    first = next((i for i, w in enumerate(words) if terms.intersection(tokenize(w))), 0)
    begin = max(0, first - 6)
    out: list[str] = []
    size = 0
    for word in words[begin:]:
        if size + len(word) + 1 > max_chars - 2:
            break
        out.append(word)
        size += len(word) + 1
    return ("… " if begin else "") + " ".join(out) + " …"


def rank_documents(passages: Sequence[Passage]) -> list[tuple[Passage, float]]:
    """One entry per document, in the order of its best-ranked passage: that passage and its
    score, which is the passage score divided by the best passage score of ``passages``, so the
    top document is 1.0 and the others fall between 0 and 1 (openapi.yaml: normalised to 0..1
    within one response)."""
    best: dict[str, Passage] = {}
    for passage in passages:  # best first: the first passage of a document is its best
        best.setdefault(passage.document_id, passage)
    top = max((p.score for p in best.values()), default=0.0)
    return [
        (p, round(min(max(p.score / top, 0.0), 1.0), 4) if top > 0 else 0.0) for p in best.values()
    ]


def build_hits(ranked: Sequence[tuple[Passage, float]], query: str) -> list[Hit]:
    """The hits of ranked documents; the best passage supplies the snippet. Snippets are the
    costly part, so callers slice ``ranked`` to the page they return first."""
    terms = frozenset(content_tokens(query))
    return [
        Hit(
            id=p.document_id,
            url=p.url,
            title=p.title,
            snippet=_snippet(p.text, terms, SNIPPET_CHARS),
            score=score,
            type=p.type,
            locale=p.locale,
        )
        for p, score in ranked
    ]


def collapse_to_hits(
    passages: Sequence[Passage], query: str, *, limit: int | None = None
) -> list[Hit]:
    """One hit per document (at most ``limit``), best first: :func:`rank_documents` then
    :func:`build_hits`."""
    return build_hits(rank_documents(passages)[:limit], query)


# --- cursor ---


def _fingerprint(site: SiteRef, request: SearchRequest) -> str:
    filters = request.filters.model_dump(exclude_none=True) if request.filters else {}
    canonical = json.dumps(
        [site.tenant_id, request.query, request.locale, filters], sort_keys=True, ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def encode_cursor(site: SiteRef, request: SearchRequest, offset: int, *, now: float) -> str:
    """Opaque and stateless: the next offset, a fingerprint of site, query, locale and filters
    (so a cursor cannot be replayed with another query), and the issue time. It holds nothing
    secret and nothing a client could not already ask for, so it is not signed."""
    payload = {"v": 1, "o": offset, "f": _fingerprint(site, request), "t": int(now)}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_cursor(cursor: str, site: SiteRef, request: SearchRequest, *, now: float) -> int:
    """The offset of the page a cursor points at. 422 on ``/cursor`` if it is malformed,
    expired, or was issued for another query, locale or filters."""

    def invalid(detail: str) -> ValidationProblem:
        return ValidationProblem([{"pointer": "/cursor", "detail": detail}])

    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        offset, fingerprint, issued = int(payload["o"]), str(payload["f"]), int(payload["t"])
    except (ValueError, KeyError, TypeError):
        raise invalid("The cursor is not valid.") from None
    if offset < 0:
        raise invalid("The cursor is not valid.")
    if now - issued > CURSOR_TTL_SECONDS:
        raise invalid("The cursor has expired; repeat the search from the first page.")
    if fingerprint != _fingerprint(site, request):
        raise invalid("The cursor belongs to another query, locale or filters.")
    return offset


async def search(
    services: Services, site: SiteRef, request: SearchRequest, *, now: float | None = None
) -> SearchResponse:
    """Ranked documents for ``request`` (the locale is already checked against the site)."""
    moment = time.time() if now is None else now
    offset = decode_cursor(request.cursor, site, request, now=moment) if request.cursor else 0
    filters = request.filters
    passages = await retrieve(
        services,
        site,
        RetrievalQuery(
            text=request.query,
            locale=request.locale,
            limit=CHUNK_DEPTH,
            types=tuple(filters.type) if filters and filters.type else (),
            taxonomy=dict(filters.taxonomy) if filters and filters.taxonomy else {},
        ),
    )
    # Ranking is recomputed per page (stateless cursor), always at full depth so the scores,
    # normalised against the best hit, stay the same from page to page.
    ranked = rank_documents(passages)[:MAX_HITS]
    if not request.cursor:  # a "show more" page is not a new query
        services.metrics.record_query("search", request.locale, len(ranked))
    end = offset + request.limit
    next_cursor = encode_cursor(site, request, end, now=moment) if end < len(ranked) else None
    return SearchResponse(
        hits=build_hits(ranked[offset:end], request.query), next_cursor=next_cursor
    )
