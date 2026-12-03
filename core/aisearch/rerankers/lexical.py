"""Interim reranker: lexical overlap. **A stand-in for bge-reranker-v2-m3** (ADR-0002).

It rereads each candidate against the query with plain term matching: the share of the query's
content words found in the passage (a title match counts extra), plus a bonus when two
neighbouring query words appear next to each other. Accent-folded, with a crude plural strip.
It cannot judge meaning, only echo the words of the query, so it can help a passage that repeats
the visitor's terms over one that is merely close in the hashed vector space, and nothing more.
Scores are non-negative and comparable within one result only. Ties keep the incoming (fused) order.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import replace

from aisearch.interfaces import Reranker
from aisearch.models import Passage
from aisearch.text import content_tokens, tokenize

_TITLE_BONUS = 0.5
_PHRASE_WEIGHT = 0.2
_ORDER_WEIGHT = 0.05  # tie-break toward the incoming order, too small to outweigh a term


def _stem(token: str) -> str:
    return token[:-1] if len(token) > 3 and token[-1] in "sx" else token


class LexicalReranker(Reranker):
    """``RERANKER=lexical``."""

    name = "lexical"
    model_version = "lexical-v1"

    async def rerank(self, query: str, passages: Sequence[Passage], *, top_k: int) -> list[Passage]:
        terms = [_stem(t) for t in content_tokens(query)]
        if not terms:
            return [replace(p, source="reranked") for p in list(passages)[:top_k]]
        unique = list(dict.fromkeys(terms))
        pairs = list(itertools.pairwise(terms))
        scored: list[tuple[float, int, Passage]] = []
        for position, passage in enumerate(passages):
            body = [_stem(t) for t in tokenize(passage.text)]
            title = {_stem(t) for t in tokenize(passage.title)}
            body_set = set(body)
            matched = sum(1.0 for t in unique if t in body_set)
            matched += sum(_TITLE_BONUS for t in unique if t in title)
            coverage = matched / (len(unique) * (1.0 + _TITLE_BONUS))
            adjacent = set(itertools.pairwise(body))
            phrase = sum(1 for pair in pairs if pair in adjacent) / len(pairs) if pairs else 0.0
            score = coverage + _PHRASE_WEIGHT * phrase + _ORDER_WEIGHT / (1 + position)
            scored.append((score, position, passage))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [replace(p, score=score, source="reranked") for score, _, p in scored[:top_k]]
