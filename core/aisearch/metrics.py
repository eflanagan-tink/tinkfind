"""Prometheus RED metrics (rate, errors, duration). Labels are bounded: method, route template
and status, never an id, a visitor or a query."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

CONTENT_TYPE = CONTENT_TYPE_LATEST


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "aisearch_http_requests_total",
            "HTTP requests",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "aisearch_http_request_duration_seconds",
            "HTTP request duration (for streams: until the stream ends)",
            ["method", "route"],
            buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30),
            registry=self.registry,
        )
        # Answers (docs/governance.md sections 5 and 10). Tenant is a bounded label here and only
        # on the token and cost series: the slug of a site, never a visitor or a query.
        self.answers = Counter(
            "aisearch_answers_total",
            "Answers by outcome; degraded_reason is none when the answer was not degraded",
            ["degraded_reason"],
            registry=self.registry,
        )
        self.llm_tokens = Counter(
            "aisearch_llm_tokens_total",
            "LLM tokens by site and kind (input, output, cache_read, cache_write)",
            ["tenant", "kind"],
            registry=self.registry,
        )
        self.llm_cost = Counter(
            "aisearch_llm_cost_usd_total",
            "Estimated LLM cost in USD by site (tokens times the configured rates)",
            ["tenant"],
            registry=self.registry,
        )
        self.first_token = Histogram(
            "aisearch_answer_first_token_seconds",
            "Time from the LLM call to its first group or summary event",
            buckets=(0.5, 1, 2, 3, 5, 8, 12, 20),
            registry=self.registry,
        )

    def record_answer(
        self,
        *,
        tenant: str,
        degraded_reason: str | None,
        tokens_in: int,
        tokens_out: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
        cost_usd: float,
        first_token_seconds: float | None,
    ) -> None:
        """One finished answer. ``tokens_in`` includes the cache parts; they are exported
        separately, with ``input`` being the uncached remainder, so the kinds add up to the bill."""
        self.answers.labels(degraded_reason or "none").inc()
        uncached = max(0, tokens_in - cache_read_tokens - cache_write_tokens)
        for kind, amount in (
            ("input", uncached),
            ("output", tokens_out),
            ("cache_read", cache_read_tokens),
            ("cache_write", cache_write_tokens),
        ):
            if amount:
                self.llm_tokens.labels(tenant, kind).inc(amount)
        if cost_usd:
            self.llm_cost.labels(tenant).inc(cost_usd)
        if first_token_seconds is not None:
            self.first_token.observe(first_token_seconds)

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        self.requests.labels(method, route, str(status)).inc()
        self.duration.labels(method, route).observe(seconds)

    def render(self) -> bytes:
        return generate_latest(self.registry)
