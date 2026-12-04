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

What this does not do: it copies the live index as it is when the scan runs (the whole index is
read before the first chunk is embedded). A document written or deleted afterwards is not
carried over, so pause writes between the last copy and the switch
(or run a full crawl after it: a full generation re-adds what was missed and deletes what is gone).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from aisearch.ingestion.chunking import embedding_text
from aisearch.interfaces import Embedder, IndexSpec, Reindexable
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


async def _live_index(backend: Reindexable, site: SiteRef) -> str:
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
    backend: Reindexable,
    embedder: Embedder,
    site: SiteRef,
    *,
    batch_size: int = 64,
    progress: Callable[[int], None] | None = None,
) -> ReembedResult:
    """Copy the live index of ``site`` into ``<alias>-v1-<embedder.model_version>``, embedding
    every chunk with ``embedder``. Safe to repeat (same chunk ids: a second run replaces, and
    drops the chunks the live index no longer has)."""
    source = await _live_index(backend, site)
    spec = IndexSpec(embedder.dimensions, embedder.model_version)
    # Creates nothing when the live index already is the target (it only checks its model).
    target = await backend.create_model_index(site, spec)
    if target == source:
        raise ReindexError(
            f"The live index {source!r} already uses {embedder.model_version!r}: "
            "nothing to do. Set EMBEDDER to the model to move to."
        )
    # Read everything first, then embed by increasing length: a batch of texts of similar length
    # needs little padding, which is most of the cost on a CPU. Chunks are written by id, so the
    # order they are embedded in does not matter.
    pending = [
        (embedding_text(stored["title"], stored["text"]), (chunk_id, stored))
        async for rows in backend.scan_chunks(source, batch_size=batch_size)
        for chunk_id, stored in rows
    ]
    pending.sort(key=lambda item: len(item[0]))
    chunks = 0
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        vectors = await embedder.embed([text for text, _ in batch], kind="document")
        await backend.write_chunks(
            target, [row for _, row in batch], vectors, spec.embedding_model_version
        )
        chunks += len(batch)
        if progress is not None:
            progress(chunks)
    # A repeat run: chunks an earlier copy wrote that the live index no longer has (a deleted
    # document, a document now cut into fewer chunks) go, or the switch would bring them back.
    copied = {chunk_id for _, (chunk_id, _) in pending}
    stale = [
        chunk_id
        async for rows in backend.scan_chunks(target, batch_size=batch_size)
        for chunk_id, _ in rows
        if chunk_id not in copied
    ]
    for start in range(0, len(stale), batch_size):
        await backend.delete_chunks(target, stale[start : start + batch_size])
    log.info(
        "site_reembedded",
        tenant_id=site.tenant_id,
        source=source,
        target=target,
        chunks=chunks,
        stale_deleted=len(stale),
    )
    return ReembedResult(source, target, spec.embedding_model_version, chunks)


async def switch_site(
    backend: Reindexable,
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
    target = backend.index_for_model(site, model_version)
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
    # Both are refreshed: a write to the live index just before the switch must count.
    new_chunks = await backend.chunk_count(target)
    live_chunks = await backend.chunk_count(live)
    if new_chunks < live_chunks and not force:
        raise ReindexError(
            f"{target!r} holds {new_chunks} chunks, the live index {live!r} holds {live_chunks}: "
            "the copy is unfinished, or documents were added since. Run 'index reembed' again, or "
            "use --force to switch anyway."
        )
    previous = await backend.switch_alias(site, target, previous=[live])
    return SwitchResult(previous, target, new_chunks)
