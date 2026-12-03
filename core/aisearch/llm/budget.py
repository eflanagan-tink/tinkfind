"""Daily LLM token budget per site (``docs/governance.md`` sections 3 and 4).

In memory and per process, like the foundation's rate limiter: with several API nodes each node
counts its own traffic, so the effective budget is the limit times the node count until a shared
store (Redis) backs this. The limit itself (``LLM_DAILY_TOKEN_BUDGET_PER_SITE``, 0 = unlimited) is
a ``TBD`` of the governance table. The day is the UTC day.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from aisearch.db import utcnow


def _utc_today() -> date:
    return utcnow().date()


class TokenBudget:
    def __init__(self, daily_limit: int, today: Callable[[], date] = _utc_today) -> None:
        self.daily_limit = daily_limit
        self._today = today
        self._day = today()
        self._used: dict[str, int] = {}

    def _roll(self) -> None:
        today = self._today()
        if today != self._day:
            self._day, self._used = today, {}

    def exhausted(self, site: str) -> bool:
        """True once the site has used up today's budget. Never true when the limit is 0."""
        self._roll()
        return self.daily_limit > 0 and self._used.get(site, 0) >= self.daily_limit

    def add(self, site: str, tokens: int) -> None:
        self._roll()
        if tokens > 0:
            self._used[site] = self._used.get(site, 0) + tokens
