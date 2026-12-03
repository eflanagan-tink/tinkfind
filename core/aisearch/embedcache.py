"""A small LRU of query embeddings: a repeated query (a visitor retyping, "show more" pages, the
same search and answer from the widget) is embedded once. It matters with a real model, where one
embedding costs far more than the index calls around it.

Keyed by the embedding model version and a digest of the query, so a vector of another model is
never reused and the cache does not keep the visitor's text itself (governance section 6)."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence


class QueryVectorCache:
    def __init__(self, maxsize: int = 512) -> None:
        self._maxsize = maxsize
        self._vectors: OrderedDict[tuple[str, str], Sequence[float]] = OrderedDict()

    async def get(
        self,
        model_version: str,
        text: str,
        embed: Callable[[], Awaitable[Sequence[float]]],
    ) -> Sequence[float]:
        """The vector of ``text``, from the cache or from ``embed()`` (not cached if it raises)."""
        key = (model_version, hashlib.sha256(text.encode()).hexdigest())
        cached = self._vectors.get(key)
        if cached is not None:
            self._vectors.move_to_end(key)
            return cached
        vector = await embed()
        self._vectors[key] = vector
        if len(self._vectors) > self._maxsize:
            self._vectors.popitem(last=False)
        return vector
