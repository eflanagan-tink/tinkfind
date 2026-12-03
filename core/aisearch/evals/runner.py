"""Run the eval rows against a core and keep the raw outcomes. Scoring is in :mod:`report`."""

from __future__ import annotations

from dataclasses import dataclass, field

from aisearch.evals.client import AnswerOutcome, CoreClient, SearchOutcome
from aisearch.evals.metrics import LLM_NOT_CALLED
from aisearch.evals.schema import Query

SEARCH_DEPTH = 10  # MRR@10 needs the top 10; recall@5 uses the first five of them


@dataclass
class RowResult:
    """One query in one repeat."""

    query: Query
    search: SearchOutcome
    answer: AnswerOutcome | None = None
    answer_cost_usd: float | None = None  # this answer's share of the core's cost counter


@dataclass
class Run:
    """All repeats of one eval run."""

    repeats: list[list[RowResult]] = field(default_factory=list)
    health: dict[str, object] | None = None
    cost_scraped: bool = False  # /metrics could be read for every answer


async def run_eval(
    client: CoreClient, queries: list[Query], *, answers: bool, repeats: int = 1
) -> Run:
    """Sequential on purpose: latency is measured per request, and the per-answer cost is read as
    the change of the core's cost counter around each answer, which only holds with no other
    traffic. Search first, then answer, for each row."""
    run = Run(health=await client.health())
    cost_ok = answers
    for _ in range(repeats):
        rows: list[RowResult] = []
        previous = await client.cost_total() if answers else None
        cost_ok = cost_ok and previous is not None
        for index, query in enumerate(queries):
            search = await client.search(query.query, query.locale, index, SEARCH_DEPTH)
            row = RowResult(query, search)
            if answers:
                row.answer = await client.answer(query.query, query.locale, index, SEARCH_DEPTH)
                if cost_ok:
                    current = await client.cost_total()
                    if current is None or previous is None:
                        cost_ok = False
                    else:
                        row.answer_cost_usd = max(0.0, current - previous)
                        previous = current
            rows.append(row)
        run.repeats.append(rows)
    run.cost_scraped = cost_ok
    return run


def llm_called(row: RowResult) -> bool:
    """The core had sources and called the LLM (so tokens were spent), whatever came out."""
    answer = row.answer
    if answer is None or not answer.ok or not answer.hits:
        return False
    return not (answer.degraded and answer.reason in LLM_NOT_CALLED)
