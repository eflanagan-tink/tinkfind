"""The bge-m3 embedder without the model: selection, the missing-extra error, batching, thread
offload, lazy loading and start-up preload, all with a fake encoder. The real model is in
``test_bge_m3_model.py`` (marked ``model``)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Sequence

import pytest

from aisearch import registry
from aisearch.app import create_app
from aisearch.config import Settings
from aisearch.embedders import bge_m3
from aisearch.embedders.bge_m3 import (
    BgeM3Config,
    BgeM3Embedder,
    EmbedderLoadError,
    Encoder,
)
from aisearch.errors import ConfigError


class FakeEncoder:
    """Records every forward pass. A text is its own index, so a vector says which text it is."""

    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[tuple[list[str], int]] = []
        self.threads: set[int] = set()
        self.delay = delay

    def encode(self, texts: Sequence[str], max_length: int) -> list[list[float]]:
        self.threads.add(threading.get_ident())
        self.calls.append((list(texts), max_length))
        if self.delay:
            time.sleep(self.delay)  # a blocking forward pass
        return [[float(text)] for text in texts]


def make_embedder(
    encoder: FakeEncoder | None = None, **config: object
) -> tuple[BgeM3Embedder, FakeEncoder, list[int]]:
    encoder = encoder or FakeEncoder()
    loads: list[int] = []

    def load(_config: BgeM3Config) -> Encoder:
        loads.append(1)
        return encoder

    return BgeM3Embedder(BgeM3Config(**config), load_encoder=load), encoder, loads  # type: ignore[arg-type]


# --- selection and the missing extra ---


def test_bge_m3_is_registered() -> None:
    assert "bge-m3" in registry.EMBEDDERS


def test_a_missing_ml_extra_is_a_clear_configuration_error(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bge_m3, "_module_available", lambda name: name != "torch")
    with pytest.raises(ConfigError) as caught:
        registry.create_embedder(make_settings(embedder="bge-m3"))
    message = str(caught.value)
    assert "'ml' extra" in message
    assert "pip install --no-deps --require-hashes -r requirements-ml.txt" in message


def test_the_app_refuses_to_start_without_the_ml_extra(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bge_m3, "_module_available", lambda name: False)
    with pytest.raises(EmbedderLoadError, match=r"requirements-ml\.txt"):
        create_app(make_settings(embedder="bge-m3"))


def test_selecting_it_builds_the_embedder_without_loading_the_model(
    make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bge_m3, "_module_available", lambda name: True)
    embedder = registry.create_embedder(make_settings(embedder="bge-m3"))
    assert isinstance(embedder, BgeM3Embedder)
    assert embedder.name == "bge-m3"
    assert embedder.dimensions == 1024
    assert embedder._encoder is None


def test_settings_reach_the_config(make_settings: Callable[..., Settings]) -> None:
    config = BgeM3Config.from_settings(
        make_settings(
            embedder_model_path="/models/bge-m3",
            embedder_offline=True,
            embedder_max_seq_length=256,
            embedder_batch_size=32,
            embedder_threads=4,
        )
    )
    assert str(config.path) == "/models/bge-m3"
    assert (config.offline, config.max_seq_length, config.batch_size, config.threads) == (
        True,
        256,
        32,
        4,
    )
    assert config.revision  # pinned by default


def test_model_version_names_the_settings_that_change_vectors() -> None:
    assert make_embedder()[0].model_version == "bge-m3-dense-v1"
    assert make_embedder(max_seq_length=256)[0].model_version == "bge-m3-dense-v1-len256"
    # batch size, threads and the query limit do not change what is stored
    same = make_embedder(batch_size=4, threads=2, query_max_seq_length=32)[0]
    assert same.model_version == "bge-m3-dense-v1"


# --- batching and order ---


async def test_texts_go_through_in_batches_and_come_back_in_order() -> None:
    embedder, encoder, _ = make_embedder(batch_size=16)
    # Different lengths ("7" before "100"), so batching by length reorders them internally.
    texts = [str(n) for n in (7, 100, 3, 25000, 42, 9, 1000, 5, 18, 66, 2, 800, 31, 4, 12, 90)] + [
        str(n) for n in range(200, 224)
    ]
    vectors = await embedder.embed(texts)
    assert [v[0] for v in vectors] == [float(t) for t in texts]
    assert [len(batch) for batch, _ in encoder.calls] == [16, 16, 8]


async def test_similar_lengths_share_a_batch() -> None:
    embedder, encoder, _ = make_embedder(batch_size=2)
    await embedder.embed(["1000", "1", "2000", "2"])
    assert [sorted(batch) for batch, _ in encoder.calls] == [["1", "2"], ["1000", "2000"]]


async def test_an_empty_call_embeds_nothing_and_loads_nothing() -> None:
    embedder, encoder, loads = make_embedder()
    assert await embedder.embed([]) == []
    assert encoder.calls == []
    assert loads == []


async def test_a_query_is_cut_short_and_a_chunk_is_not() -> None:
    embedder, encoder, _ = make_embedder(max_seq_length=512, query_max_seq_length=64)
    await embedder.embed(["1"], kind="query")
    await embedder.embed(["2"], kind="document")
    assert [length for _, length in encoder.calls] == [64, 512]


async def test_query_and_passage_texts_are_not_prefixed() -> None:
    """bge-m3 takes no instruction prefix: the text reaches the model untouched either way."""
    embedder, encoder, _ = make_embedder()
    await embedder.embed(["5"], kind="query")
    await embedder.embed(["5"], kind="document")
    assert [batch for batch, _ in encoder.calls] == [["5"], ["5"]]


# --- off the event loop ---


async def test_inference_runs_off_the_event_loop() -> None:
    embedder, encoder, _ = make_embedder(FakeEncoder(delay=0.3))
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        started = time.perf_counter()
        await embedder.embed(["1"])
        elapsed = time.perf_counter() - started
    finally:
        task.cancel()
    assert elapsed >= 0.3
    assert ticks >= 10  # the loop kept running while the (blocking) forward pass did
    assert encoder.threads
    assert threading.get_ident() not in encoder.threads


async def test_a_query_runs_between_the_batches_of_a_long_call() -> None:
    embedder, _, _ = make_embedder(FakeEncoder(delay=0.1), batch_size=1)
    long_call = asyncio.create_task(embedder.embed([str(n) for n in range(100, 110)]))
    await asyncio.sleep(0.15)  # the long call is under way
    started = time.perf_counter()
    await embedder.embed(["7"], kind="query")
    waited = time.perf_counter() - started
    assert waited < 0.5  # one batch in flight, not the remaining eight
    await long_call


# --- loading ---


async def test_the_model_loads_once_on_first_use_even_with_concurrent_callers() -> None:
    embedder, _, loads = make_embedder()
    assert loads == []
    await asyncio.gather(*(embedder.embed([str(n)]) for n in range(5)))
    await embedder.embed(["9"])
    assert loads == [1]


async def test_warmup_loads_the_model_once_and_reports_a_failure() -> None:
    embedder, _, loads = make_embedder()
    await embedder.warmup()
    await embedder.embed(["1"])
    assert loads == [1]

    def broken(_config: BgeM3Config) -> Encoder:
        raise EmbedderLoadError("no such model")

    failing = BgeM3Embedder(BgeM3Config(), load_encoder=broken)
    with pytest.raises(EmbedderLoadError, match="no such model"):
        await failing.warmup()


async def test_close_releases_the_model() -> None:
    embedder, _, _ = make_embedder()
    await embedder.embed(["1"])
    await embedder.aclose()
    assert embedder._encoder is None


# --- start-up preload ---


def _register_fake(embedder: BgeM3Embedder) -> None:
    registry.EMBEDDERS["bge-m3"] = lambda _settings: embedder


async def test_the_app_loads_the_model_at_startup_by_default(
    make_settings: Callable[..., Settings],
) -> None:
    embedder, _, loads = make_embedder()
    _register_fake(embedder)
    app = create_app(make_settings(embedder="bge-m3"))
    assert loads == []  # building the app does not load it
    async with app.router.lifespan_context(app):
        assert loads == [1]


async def test_preload_can_be_turned_off(make_settings: Callable[..., Settings]) -> None:
    embedder, _, loads = make_embedder()
    _register_fake(embedder)
    app = create_app(make_settings(embedder="bge-m3", embedder_preload=False))
    async with app.router.lifespan_context(app):
        assert loads == []


async def test_a_model_that_cannot_load_stops_the_start(
    make_settings: Callable[..., Settings],
) -> None:
    def broken(_config: BgeM3Config) -> Encoder:
        raise EmbedderLoadError("Could not load the bge-m3 model")

    _register_fake(BgeM3Embedder(BgeM3Config(), load_encoder=broken))
    app = create_app(make_settings(embedder="bge-m3"))
    with pytest.raises(EmbedderLoadError):
        async with app.router.lifespan_context(app):
            pytest.fail("the app must not start")
