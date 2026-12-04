"""Moving a site to another embedding model (ADR-0002, "Model change").

The index backend never does this by itself: ``ensure_index`` only *verifies* that the index behind
a site's alias was built with the configured model, and refuses (``IndexMismatchError``, a 503)
when it was not. It creates ``<alias>-v1-<model_version>`` only for a site that has no index at
all. For a site that already has one, the move is two explicit steps, both run from the CLI
(``python -m aisearch.cli index --help``):

1. :func:`reembed_site`: create the new index beside the live one *without* the alias, then read
   every chunk of the live index, embed it again with the configured embedder and write it to the
   new index. The stored chunks hold the exact title and text that were embedded the first time,
   so nothing is crawled or re-sent, and the live site keeps answering from the old index.
2. :func:`switch_site`: point the alias at the new index in one atomic request. The old index
   stays, which is the way back (``switch_site`` to its model version); it is deleted by hand
   once the new one is verified (ADR-0002 proposes 14 days).

What this does not do: it copies the live index as it is when the scan runs. A document written
or deleted afterwards is not carried over, so pause writes between the last copy and the switch
(or run a full crawl after it: a full generation re-adds what was missed and deletes what is gone).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from aisearch.backends.elasticsearch import ElasticsearchIndexBackend, index_name
from aisearch.ingestion.chunking import embedding_text
from aisearch.interfaces import Embedder, IndexSpec
from aisearch.logconfig import get_logger
from aisearch.models import SiteRef

log = get_logger(__name__)


class ReindexError(Exception):
    """A model change cannot proceed as asked. The message says what to do about it."""


@dataclass(frozen=True, slots=True)
class ReembedResult:
    source_index: str
    target_index: str
    model_version: str
    chunks: int


@dataclass(frozen=True, slots=True)
class SwitchResult:
    previous_indexes: list[str]
    index: str
    chunks: int


async def _live_index(backend: ElasticsearchIndexBackend, site: SiteRef) -> str:
    indexes = await backend.alias_indexes(site)
    if not indexes:
        raise ReindexError(
            f"The site has no index behind {site.index_alias!r}: there is nothing to move. A site "
            "without an index gets one, built with the configured model, on its first write."
        )
    if len(indexes) > 1:
        raise ReindexError(
            f"The alias {site.index_alias!r} points at several indexes ({', '.join(indexes)}); "
            "remove all but one before moving the site."
        )
    return indexes[0]


async def reembed_site(
    backend: ElasticsearchIndexBackend,
    embedder: Embedder,
    site: SiteRef,
    *,
    batch_size: int = 64,
    progress: Callable[[int], None] | None = None,
) -> ReembedResult:
    """Copy the live index of ``site`` into ``<alias>-v1-<embedder.model_version>``, embedding
    every chunk with ``embedder``. Safe to repeat (same chunk ids: a second run replaces)."""
    source = await _live_index(backend, site)
    spec = IndexSpec(embedder.dimensions, embedder.model_version)
    target = index_name(site.index_alias, spec.embedding_model_version)
    if target == source:
        raise ReindexError(
            f"The live index {source!r} already uses {embedder.model_version!r}: "
            "nothing to do. Set EMBEDDER to the model to move to."
        )
    await backend.create_model_index(site, spec)
    chunks = 0
    async for rows in backend.scan_chunks(source, batch_size=batch_size):
        texts = [embedding_text(stored["title"], stored["text"]) for _, stored in rows]
        vectors = await embedder.embed(texts, kind="document")
        await backend.write_chunks(target, rows, vectors, spec.embedding_model_version)
        chunks += len(rows)
        if progress is not None:
            progress(chunks)
    log.info(
        "site_reembedded", tenant_id=site.tenant_id, source=source, target=target, chunks=chunks
    )
    return ReembedResult(source, target, spec.embedding_model_version, chunks)


async def switch_site(
    backend: ElasticsearchIndexBackend,
    site: SiteRef,
    model_version: str,
    *,
    force: bool = False,
) -> SwitchResult:
    """Point the alias of ``site`` at its index of ``model_version``. Refuses an index that does
    not exist, is of another model, or holds fewer chunks than the live one (an unfinished copy)
    unless ``force``. Every API node must run the matching ``EMBEDDER`` afterwards: a node that
    still runs the old one has cached that its check passed and would write old vectors into the
    new index, so stop writes and restart the nodes with the switch."""
    live = await _live_index(backend, site)
    target = index_name(site.index_alias, model_version)
    if target == live:
        raise ReindexError(f"The alias already points at {target!r}.")
    recorded = await backend.index_model_version(target)
    if recorded is None:
        raise ReindexError(
            f"There is no index {target!r}: run 'index reembed' with that model first."
        )
    if recorded != model_version:  # a hand-made index with a conforming name
        raise ReindexError(
            f"The index {target!r} was built with {recorded!r}, not {model_version!r}."
        )
    new_chunks = await backend.chunk_count(target)
    live_chunks = await backend.chunk_count(live)
    if new_chunks < live_chunks and not force:
        raise ReindexError(
            f"{target!r} holds {new_chunks} chunks, the live index {live!r} holds {live_chunks}: "
            "the copy is unfinished, or documents were added since. Run 'index reembed' again, or "
            "use --force to switch anyway."
        )
    previous = await backend.switch_alias(site, target)
    return SwitchResult(previous, target, new_chunks)
