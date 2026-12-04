"""Select implementations of the interfaces by name from configuration.

One table per kind, ``name -> factory(settings)``, mostly the class's ``from_settings``. A new
implementation is plugged in by importing it here and adding one line to its table; the app never
changes. An unknown name fails at startup with the list of available ones.

Config switches: ``INDEX_BACKEND``, ``EMBEDDER``, ``RERANKER``, ``LLM_PROVIDER``,
``RATE_LIMITER``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from aisearch.backends.elasticsearch import ElasticsearchIndexBackend
from aisearch.config import Settings, require_local_provider
from aisearch.embedders.bge_m3 import BgeM3Embedder, model_version_from_settings
from aisearch.embedders.hashing import HashingEmbedder
from aisearch.errors import ConfigError
from aisearch.interfaces import Embedder, IndexBackend, LLMProvider, RateLimiter, Reranker
from aisearch.llm.claude import ClaudeProvider
from aisearch.llm.claude_code import ClaudeCodeProvider
from aisearch.llm.stub import StubLLMProvider
from aisearch.ratelimit.memory import InMemoryRateLimiter
from aisearch.rerankers.lexical import LexicalReranker

type Factory[T] = Callable[[Settings], T]

INDEX_BACKENDS: dict[str, Factory[IndexBackend]] = {
    "elasticsearch": ElasticsearchIndexBackend.from_settings,
}
EMBEDDERS: dict[str, Factory[Embedder]] = {
    # hashing: deterministic, no model download; for tests and local runs
    "hashing": HashingEmbedder.from_settings,
    # bge-m3: the real model on CPU, dense only; needs the `ml` extra (a clear error without it)
    "bge-m3": BgeM3Embedder.from_settings,
}
# The model_version an embedder will have, read from settings without building it (building
# bge-m3 needs the ml extra). A name missing here is built to ask it (see embedder_model_version).
EMBEDDER_VERSIONS: dict[str, Factory[str]] = {
    "hashing": lambda _settings: HashingEmbedder.model_version,
    "bge-m3": model_version_from_settings,
}
RERANKERS: dict[str, Factory[Reranker | None]] = {
    "none": lambda _settings: None,  # no reranker: the core keeps the fused order
    # lexical: term-overlap stand-in for the cross-encoder (ADR-0002 interim stand-ins)
    "lexical": LexicalReranker.from_settings,
}
LLM_PROVIDERS: dict[str, Factory[LLMProvider]] = {
    "stub": StubLLMProvider.from_settings,
    "claude": ClaudeProvider.from_settings,
    "claude-code": ClaudeCodeProvider.from_settings,  # local_only: APP_ENV=local
}
RATE_LIMITERS: dict[str, Factory[RateLimiter]] = {
    "memory": InMemoryRateLimiter.from_settings,
}


def _create[T](kind: str, table: Mapping[str, Factory[T]], name: str, settings: Settings) -> T:
    factory = table.get(name)
    if factory is None:
        raise ConfigError(f"Unknown {kind} {name!r}. Available: {', '.join(sorted(table))}.")
    return factory(settings)


def create_index_backend(settings: Settings) -> IndexBackend:
    return _create("index_backend", INDEX_BACKENDS, settings.index_backend, settings)


def create_embedder(settings: Settings) -> Embedder:
    return _create("embedder", EMBEDDERS, settings.embedder, settings)


def embedder_model_version(settings: Settings) -> str:
    """``model_version`` of the configured embedder, without loading a model."""
    version = EMBEDDER_VERSIONS.get(settings.embedder)
    return version(settings) if version else create_embedder(settings).model_version


def create_reranker(settings: Settings) -> Reranker | None:
    return _create("reranker", RERANKERS, settings.reranker, settings)


def check_llm_provider_allowed(settings: Settings) -> None:
    """Refuse a ``local_only`` provider (read from its class) outside ``APP_ENV=local``. An
    unknown name is left to :func:`create_llm_provider`, which lists the available ones."""
    factory = LLM_PROVIDERS.get(settings.llm_provider)
    provider_class = getattr(factory, "__self__", None)  # a bound ``from_settings``
    if getattr(provider_class, "local_only", False):
        require_local_provider(settings)


def create_llm_provider(settings: Settings) -> LLMProvider:
    check_llm_provider_allowed(settings)
    return _create("llm_provider", LLM_PROVIDERS, settings.llm_provider, settings)


def create_rate_limiter(settings: Settings) -> RateLimiter:
    return _create("rate_limiter", RATE_LIMITERS, settings.rate_limiter, settings)
