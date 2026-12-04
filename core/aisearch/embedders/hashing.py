"""Interim embedder: deterministic feature hashing. **A stand-in, not a semantic model.**

ADR-0002 selects bge-m3 as the real embedder (:mod:`aisearch.embedders.bge_m3`, needs the ``ml``
extra and a 2.3 GB model). This class lets ingestion, the index mapping, hybrid retrieval and the
tests run end to end without one. It has the right *shape* (1024 dimensions, L2-normalised, cosine)
and none of the *meaning*:

* It captures lexical similarity only: shared words, word pairs and character 3 to 5-grams
  (so "billet" is near "billets"). It does not know that "remboursement" and "refund" are
  related, and it has no cross-language ability.
* Evaluation numbers measured with it are not representative and say nothing about bge-m3
  versus multilingual-e5-large (ADR-0002).
* Vectors are **not comparable** with any other model's. Switching to bge-m3 means re-embedding
  into a new index and switching the alias (CLI ``index reembed``, ``index switch-alias``);
  ``model_version`` is stored on every chunk and
  checked by the index backend so the two can never mix.

How it works: text is accent-folded and lowercased, stop words are dropped, and three kinds of
features are hashed (BLAKE2b, so the result is the same in every process, unlike ``hash()``)
into 1024 signed buckets with weights ``1 + log(count)``: word unigrams, word bigrams and
character 3 to 5-grams of each padded word. The vector is then scaled to unit length.
"""

from __future__ import annotations

import asyncio
import itertools
import math
from collections import Counter
from collections.abc import Sequence
from functools import lru_cache
from hashlib import blake2b
from typing import Literal

from aisearch.interfaces import Embedder
from aisearch.text import content_tokens

DIMENSIONS = 1024
_WEIGHTS = {"w": 1.0, "b": 0.8, "c": 0.4}  # by feature prefix: word, bigram, character n-gram
_CHAR_SIZES = (3, 4, 5)


@lru_cache(maxsize=262_144)
def _slot(feature: str) -> tuple[int, float]:
    """The bucket and sign of a feature. The sign keeps unrelated collisions from adding up."""
    digest = int.from_bytes(blake2b(feature.encode(), digest_size=8).digest(), "little")
    return digest % DIMENSIONS, 1.0 if (digest >> 40) & 1 else -1.0


def _features(text: str) -> Counter[str]:
    tokens = content_tokens(text)
    features: Counter[str] = Counter()
    for token in tokens:
        features[f"w:{token}"] += 1
        padded = f"#{token}#"
        for size in _CHAR_SIZES:
            for start in range(len(padded) - size + 1):
                features[f"c:{padded[start : start + size]}"] += 1
    for left, right in itertools.pairwise(tokens):
        features[f"b:{left} {right}"] += 1
    return features


def embed_text(text: str) -> list[float]:
    """The unit vector of ``text``. Text without any content word maps to a fixed unit vector
    (never the zero vector, which a cosine index refuses)."""
    vector = [0.0] * DIMENSIONS
    for feature, count in _features(text).items():
        bucket, sign = _slot(feature)
        vector[bucket] += sign * _WEIGHTS[feature[0]] * (1.0 + math.log(count))
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0.0:
        vector[0] = 1.0
        return vector
    return [v / norm for v in vector]


class HashingEmbedder(Embedder):
    """``EMBEDDER=hashing``. See the module docstring: lexical, deterministic, a stand-in."""

    name = "hashing"
    model_version = f"hashing-v1-{DIMENSIONS}"
    dimensions = DIMENSIONS

    async def embed(
        self,
        texts: Sequence[str],
        *,
        kind: Literal["document", "query"] = "document",
    ) -> list[list[float]]:
        """``kind`` is ignored: queries and passages are embedded the same way."""
        batch = list(texts)
        # Pure CPU: keep it off the event loop (a 256-word chunk is about a millisecond).
        return await asyncio.to_thread(lambda: [embed_text(text) for text in batch])
