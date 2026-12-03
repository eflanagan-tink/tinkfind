"""The metric functions, pure and small enough to check by hand (``eval/README.md``, Metrics).

Relevance is graded: a document with grade 2 or 3 is *relevant* (``RELEVANT_GRADE``). Grade 1 is
"related, does not answer": it never counts for recall or MRR, but a citation of it is acceptable.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from aisearch.extract.urls import normalize_url

RELEVANT_GRADE = 2  # README: "at least one document with grade 2 or 3"
CITABLE_GRADE = 1  # a cited document must be among the expected ones with grade >= 1

# Degraded reasons for which the core never called the LLM (see answering.py). Any other reason
# means the LLM ran and its output was lost, so tokens may have been spent.
LLM_NOT_CALLED = frozenset(
    {"llm_unavailable", "answers_disabled", "budget_exceeded", "redaction_error"}
)


@dataclass(frozen=True)
class DocRef:
    """A document as the core returns it: its id (``{entity}:{locale}``) and its URL."""

    id: str
    url: str


def normalize_doc(ref: str) -> str:
    """Key for comparing a document reference: URLs are normalised like the crawler's
    (:func:`~aisearch.extract.urls.normalize_url`: case of scheme and host, fragment, default port,
    tracking parameters) and also lose a trailing slash; ids are compared as written."""
    url = normalize_url(ref)
    if url is None:
        return ref
    parts = urlsplit(url)
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def keys_of(doc: DocRef) -> set[str]:
    return {normalize_doc(doc.id), normalize_doc(doc.url)}


def expected_keys(expected: dict[str, int]) -> dict[str, int]:
    """The expected map (doc to grade) with normalised keys."""
    grades: dict[str, int] = {}
    for doc, grade in expected.items():
        key = normalize_doc(doc)
        grades[key] = max(grade, grades.get(key, 0))
    return grades


def grade_of(doc: DocRef, expected: dict[str, int]) -> int:
    """Grade of a returned document: 0 when not listed. ``expected`` has normalised keys."""
    return max((expected.get(key, 0) for key in keys_of(doc)), default=0)


def first_relevant_rank(ranked: Sequence[DocRef], expected: dict[str, int], k: int) -> int | None:
    """1-based rank of the first relevant document within the top ``k``, or None."""
    for rank, doc in enumerate(ranked[:k], start=1):
        if grade_of(doc, expected) >= RELEVANT_GRADE:
            return rank
    return None


def recall_hit(ranked: Sequence[DocRef], expected: dict[str, int], k: int = 5) -> bool:
    """README recall@k for one row: the top ``k`` holds a document of grade 2 or 3."""
    return first_relevant_rank(ranked, expected, k) is not None


def reciprocal_rank(ranked: Sequence[DocRef], expected: dict[str, int], k: int = 10) -> float:
    """1 / rank of the first relevant document in the top ``k``, 0 if none."""
    rank = first_relevant_rank(ranked, expected, k)
    return 0.0 if rank is None else 1.0 / rank


def graded_recall(ranked: Sequence[DocRef], expected: dict[str, int], k: int = 5) -> float | None:
    """Sum of the grades of the expected documents found in the top ``k`` divided by the sum of
    all expected grades. None when the grades sum to zero."""
    total = sum(expected.values())
    if total == 0:
        return None
    seen: set[str] = set()
    for doc in ranked[:k]:
        seen |= keys_of(doc)
    return sum(grade for key, grade in expected.items() if key in seen) / total


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (``q`` in 0..100): the value at rank ceil(q/100 * n) of the sorted
    values. None for no values. The simplest definition, so a result can be checked by hand."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


@dataclass(frozen=True)
class CitationScore:
    total: int  # distinct documents cited
    accurate: int  # in the retrieved set and among the expected documents with grade >= 1
    outside_retrieved: tuple[str, ...]  # hard failure: cited, but not in the retrieved set


def score_citations(
    cited: Sequence[DocRef], retrieved: Sequence[DocRef], expected: dict[str, int]
) -> CitationScore:
    """Automatic part of README citation accuracy for one answer. (a) in the retrieved set and,
    as the stand-in for (b), a document the labellers graded 1 or more for this query."""
    retrieved_keys: set[str] = set()
    for doc in retrieved:
        retrieved_keys |= keys_of(doc)
    distinct = list({doc.id: doc for doc in cited}.values())
    accurate = 0
    outside: list[str] = []
    for doc in distinct:
        if not keys_of(doc) & retrieved_keys:
            outside.append(doc.url)
        elif grade_of(doc, expected) >= CITABLE_GRADE:
            accurate += 1
    return CitationScore(len(distinct), accurate, tuple(outside))


def classify_answer(*, degraded: bool, reason: str | None, citations: int) -> str:
    """What a finished answer stream amounts to, for the refusal and over-refusal metrics.

    * ``llm_not_run``: degraded because the LLM was never called (unavailable, off, over budget).
      Nothing can be said about the model.
    * ``fallback``: degraded after the LLM ran (timeout, rejected output): plain results shown.
    * ``declined``: not degraded and no citation. Covers the model's "no answer" sentence and a
      query with no hits (the core never calls the LLM without sources). The core turns an
      uncited summary into ``output_rejected``, so no unsupported text can reach this class.
    * ``answered``: not degraded, with at least one citation.
    """
    if degraded:
        return "llm_not_run" if reason in LLM_NOT_CALLED else "fallback"
    return "answered" if citations else "declined"


def ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None
