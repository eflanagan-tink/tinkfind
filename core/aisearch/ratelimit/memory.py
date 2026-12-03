"""In-memory sliding-window rate limiter. One process only: counters are not shared, so with
several API workers or nodes the effective limit is multiplied. Production swaps in a shared
store (Redis, hosting.md section 4.2) behind the same interface."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable, Sequence

from aisearch.interfaces import RateLimitCheck, RateLimitDecision, RateLimiter

_SWEEP_EVERY = 1024  # hits between sweeps of expired keys


class InMemoryRateLimiter(RateLimiter):
    name = "memory"

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # (rule name, key) -> (window seconds, timestamps of hits inside the window)
        self._windows: dict[tuple[str, str], tuple[int, deque[float]]] = {}
        self._hits_since_sweep = 0

    async def hit(self, checks: Sequence[RateLimitCheck]) -> RateLimitDecision:
        # No await between the reads and the writes: atomic on the event loop.
        now = self._clock()
        self._maybe_sweep(now)
        slots: list[deque[float]] = []
        worst_retry = 0
        worst_rule: str | None = None
        remaining: int | None = None
        for check in checks:
            window = self._windows.setdefault(
                (check.rule.name, check.key), (check.rule.window_seconds, deque())
            )[1]
            cutoff = now - check.rule.window_seconds
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= check.rule.limit:
                retry = max(1, math.ceil(window[0] + check.rule.window_seconds - now))
                if retry > worst_retry:
                    worst_retry, worst_rule = retry, check.rule.name
            else:
                left = check.rule.limit - len(window) - 1
                remaining = left if remaining is None else min(remaining, left)
            slots.append(window)
        if worst_rule is not None:
            return RateLimitDecision(
                allowed=False, retry_after_seconds=worst_retry, rule=worst_rule
            )
        for window in slots:
            window.append(now)
        return RateLimitDecision(allowed=True, remaining=remaining)

    def _maybe_sweep(self, now: float) -> None:
        self._hits_since_sweep += 1
        if self._hits_since_sweep < _SWEEP_EVERY:
            return
        self._hits_since_sweep = 0
        expired = [
            key
            for key, (window, hits) in self._windows.items()
            if not hits or hits[-1] <= now - window
        ]
        for key in expired:
            del self._windows[key]
