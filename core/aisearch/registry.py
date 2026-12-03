"""Select implementations of the interfaces by name from configuration.

Each kind has a table ``name -> "module:Class"``. The module is imported only when that name
is selected, so a follow-up implementation is plugged in by adding its module and one line
here (or by calling :func:`register` from its own module); the app never changes.

Built from settings with the class's ``from_settings(settings)``. A name that is configured
but whose module does not exist yet fails at startup with a clear message.

Config switches: ``INDEX_BACKEND``, ``EMBEDDER``, ``RERANKER``, ``LLM_PROVIDER``,
``RATE_LIMITER``, ``SOURCE_CONNECTOR``.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from typing import TYPE_CHECKING, Any, Literal

from aisearch.errors import ConfigError

if TYPE_CHECKING:
    from aisearch.config import Settings
    from aisearch.interfaces import (
        Embedder,
        IndexBackend,
        LLMProvider,
        RateLimiter,
        Reranker,
        SourceConnector,
    )

Kind = Literal[
    "index_backend", "embedder", "reranker", "llm_provider", "rate_limiter", "source_connector"
]

# name -> "package.module:ClassName" (lazy) or a factory(settings). Add lines here.
_IMPLEMENTATIONS: dict[Kind, dict[str, str | Callable[[Settings], Any]]] = {
    "index_backend": {
        "elasticsearch": "aisearch.backends.elasticsearch:ElasticsearchIndexBackend",
    },
    "embedder": {
        # hashing: deterministic, no model download; for tests and local runs
        "hashing": "aisearch.embedders.hashing:HashingEmbedder",
        "bge-m3": "aisearch.embedders.bge_m3:BgeM3Embedder",
    },
    "reranker": {
        "none": lambda _settings: None,  # no reranker: the core keeps the fused order
        # lexical: term-overlap stand-in for the cross-encoder (ADR-0002 interim stand-ins)
        "lexical": "aisearch.rerankers.lexical:LexicalReranker",
        "bge-reranker": "aisearch.rerankers.bge:BgeReranker",
    },
    "llm_provider": {
        "stub": "aisearch.llm.stub:StubLLMProvider",
        "claude": "aisearch.llm.claude:ClaudeProvider",
    },
    "rate_limiter": {
        "memory": "aisearch.ratelimit.memory:InMemoryRateLimiter",
    },
    "source_connector": {
        "sitemap": "aisearch.connectors.sitemap:SitemapConnector",
    },
}


def register(kind: Kind, name: str, implementation: str | Callable[[Settings], Any]) -> None:
    """Make ``name`` selectable for ``kind``. ``implementation`` is ``"module:Class"`` (built
    with ``Class.from_settings``) or a ``factory(settings)``. Overwrites an existing name."""
    _IMPLEMENTATIONS[kind][name] = implementation


def available(kind: Kind) -> list[str]:
    return sorted(_IMPLEMENTATIONS[kind])


def _create(kind: Kind, name: str, settings: Settings) -> Any:
    table = _IMPLEMENTATIONS[kind]
    if name not in table:
        raise ConfigError(f"Unknown {kind} {name!r}. Available: {', '.join(sorted(table))}.")
    target = table[name]
    if callable(target):
        return target(settings)
    module_name, _, class_name = target.partition(":")
    try:
        cls = getattr(import_module(module_name), class_name)
    except ModuleNotFoundError as exc:
        if exc.name and module_name.startswith(exc.name):
            raise ConfigError(
                f"{kind} {name!r} is configured but not implemented yet ({module_name} is missing)."
            ) from exc
        raise
    return cls.from_settings(settings)


def create_index_backend(settings: Settings) -> IndexBackend:
    return _create("index_backend", settings.index_backend, settings)


def create_embedder(settings: Settings) -> Embedder:
    return _create("embedder", settings.embedder, settings)


def create_reranker(settings: Settings) -> Reranker | None:
    return _create("reranker", settings.reranker, settings)


def create_llm_provider(settings: Settings) -> LLMProvider:
    return _create("llm_provider", settings.llm_provider, settings)


def create_rate_limiter(settings: Settings) -> RateLimiter:
    return _create("rate_limiter", settings.rate_limiter, settings)


def create_source_connector(settings: Settings) -> SourceConnector:
    return _create("source_connector", settings.source_connector, settings)
