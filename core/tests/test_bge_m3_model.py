"""The real bge-m3 model on CPU. Marked ``model``: skipped when the ``ml`` extra is not installed
or the model is not in the Hugging Face cache (nothing is ever downloaded by a test).

Run: ``.venv/bin/pytest -m model`` after installing the extra and fetching the model once
(core/README.md, "The bge-m3 embedder"). Takes about 15 s: most of it loading the model."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator

import pytest

from aisearch.config import Settings
from aisearch.embedders.bge_m3 import BgeM3Embedder

pytestmark = pytest.mark.model

QUERY_FR = "Comment changer mon billet de train ?"
PARAPHRASE_FR = "Vous pouvez modifier votre billet en ligne jusqu'à deux heures avant le départ."
PARAPHRASE_EN = "How can I modify my train ticket?"
UNRELATED = "La recette du gâteau au chocolat demande trois oeufs et du beurre."


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.fixture(scope="module")
def embedder() -> Iterator[BgeM3Embedder]:
    pytest.importorskip("torch")
    pytest.importorskip("transformers")
    settings = Settings(_env_file=None)
    if settings.embedder_model_path is None:
        hub = pytest.importorskip("huggingface_hub")
        cached = hub.try_to_load_from_cache(
            settings.embedder_model,
            "config.json",
            cache_dir=settings.embedder_cache_dir,
            revision=settings.embedder_model_revision,
        )
        if not isinstance(cached, str):
            pytest.skip(f"{settings.embedder_model} is not in the Hugging Face cache")
    # Offline: a test never downloads, and nothing leaves the machine.
    instance = BgeM3Embedder.from_settings(Settings(_env_file=None, embedder_offline=True))
    yield instance
    asyncio.run(instance.aclose())


async def test_vectors_have_1024_dimensions_and_unit_length(embedder: BgeM3Embedder) -> None:
    vectors = await embedder.embed([QUERY_FR, PARAPHRASE_EN, ""], kind="document")
    assert len(vectors) == 3
    for vector in vectors:
        assert len(vector) == embedder.dimensions == 1024
        assert math.isclose(math.sqrt(_dot(vector, vector)), 1.0, abs_tol=1e-4)
        assert all(math.isfinite(x) for x in vector)


async def test_a_french_query_is_closest_to_its_paraphrases_not_to_an_unrelated_sentence(
    embedder: BgeM3Embedder,
) -> None:
    [query] = await embedder.embed([QUERY_FR], kind="query")
    fr, en, other = await embedder.embed([PARAPHRASE_FR, PARAPHRASE_EN, UNRELATED])
    assert _dot(query, fr) > _dot(query, other) + 0.1
    assert _dot(query, en) > _dot(query, other) + 0.1  # across languages: what hashing cannot do


async def test_batching_and_padding_do_not_change_a_vector(embedder: BgeM3Embedder) -> None:
    texts = [UNRELATED, QUERY_FR, PARAPHRASE_FR * 3, PARAPHRASE_EN]
    together = await embedder.embed(texts)
    for text, vector in zip(texts, together, strict=True):
        [alone] = await embedder.embed([text])
        assert _dot(vector, alone) > 0.999


async def test_text_beyond_the_limit_is_cut_not_rejected(embedder: BgeM3Embedder) -> None:
    [vector] = await embedder.embed(["billet de train " * 2000])
    assert len(vector) == 1024
