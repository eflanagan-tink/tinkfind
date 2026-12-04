"""The real embedder: BAAI/bge-m3, dense vectors only, on CPU (ADR-0002). ``EMBEDDER=bge-m3``.

* **Output.** 1024 floats per text, L2-normalised, which is what the index's cosine similarity
  expects. Dense only: bge-m3's sparse and ColBERT heads are not used (BM25 is the lexical leg).
  The dense vector is the final hidden state of the first token (``[CLS]``), normalised, as the
  model's authors define it. That is all the model needs, so the code uses ``transformers`` and
  ``torch`` directly and not ``sentence-transformers``.
* **No instruction prefix.** Unlike the e5 family, bge-m3 is trained without "query: " and
  "passage: " prefixes, so ``kind`` only changes the maximum length (a query is short, a chunk is
  up to ``EMBEDDER_MAX_SEQ_LENGTH`` tokens), never the text.
* **Off the event loop.** Inference runs on one dedicated worker thread (PyTorch already spreads
  one forward pass over every CPU, so a second concurrent pass would only fight for them and
  double the memory). :meth:`BgeM3Embedder.embed` awaits one batch at a time, so a query that
  arrives during a long ingestion call waits for the batch in flight (seconds at most), not for
  the whole call.
* **Loaded once per process, lazily.** The model (2.3 GB in float32, about 3 GB of RAM) loads on
  the worker thread at first use, or at start-up with ``EMBEDDER_PRELOAD`` (the default), which
  also turns a missing model or extra into a refusal to start rather than a failing first request.
* **Where the model comes from.** ``EMBEDDER_MODEL_PATH`` (a local directory, no network) wins.
  Otherwise the Hugging Face id ``EMBEDDER_MODEL`` at the pinned ``EMBEDDER_MODEL_REVISION``, from
  the standard Hugging Face cache (``HF_HOME``, or ``EMBEDDER_CACHE_DIR``), downloaded on first use
  unless ``EMBEDDER_OFFLINE`` forbids it. Production loads from a mirrored path, never the Hub
  (docs/hosting.md section 4.4).
* **``model_version``** is ``bge-m3-dense-v1`` at the default 512-token limit. A different limit
  changes the vectors of long chunks, so it is part of the version (``bge-m3-dense-v1-len256``):
  an index never mixes the two.

Needs the ``ml`` extra (PyTorch CPU build and transformers); without it the registry refuses to
build this embedder with the install command in the message.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from aisearch.config import Settings
from aisearch.errors import ConfigError
from aisearch.interfaces import Embedder
from aisearch.logconfig import get_logger

log = get_logger(__name__)

DIMENSIONS = 1024
DEFAULT_MAX_SEQ_LENGTH = 512
_VERSION = "bge-m3-dense-v1"

INSTALL_HINT = (
    "EMBEDDER=bge-m3 needs the 'ml' extra (PyTorch CPU build and transformers), which is not "
    "installed. From core/: pip install --no-deps --require-hashes -r requirements-ml.txt "
    "(see core/README.md, 'The bge-m3 embedder')."
)


class EmbedderLoadError(ConfigError):
    """The model could not be loaded: a missing extra, path or cached file."""


def version_for(max_seq_length: int) -> str:
    """The ``model_version`` of an embedder with this token limit (see the module docstring)."""
    suffix = "" if max_seq_length == DEFAULT_MAX_SEQ_LENGTH else f"-len{max_seq_length}"
    return f"{_VERSION}{suffix}"


def model_version_from_settings(settings: Settings) -> str:
    """The ``model_version`` ``EMBEDDER=bge-m3`` would have, without building the embedder."""
    return version_for(settings.embedder_max_seq_length)


class Encoder(Protocol):
    """One forward pass: what the embedder needs from a loaded model."""

    def encode(self, texts: Sequence[str], max_length: int) -> list[list[float]]:
        """L2-normalised vectors of ``texts`` (one batch), each cut at ``max_length`` tokens."""
        ...


# The defaults of the embedder settings are written once, in ``Settings``, and read from there.
_D = Settings.model_fields


@dataclass(frozen=True, slots=True)
class BgeM3Config:
    model: str = _D["embedder_model"].default
    revision: str | None = _D["embedder_model_revision"].default
    path: Path | None = _D["embedder_model_path"].default
    cache_dir: Path | None = _D["embedder_cache_dir"].default
    offline: bool = _D["embedder_offline"].default
    max_seq_length: int = _D["embedder_max_seq_length"].default
    query_max_seq_length: int = _D["embedder_query_max_seq_length"].default
    batch_size: int = _D["embedder_batch_size"].default
    threads: int | None = _D["embedder_threads"].default

    @classmethod
    def from_settings(cls, settings: Settings) -> BgeM3Config:
        return cls(
            model=settings.embedder_model,
            revision=settings.embedder_model_revision,
            path=settings.embedder_model_path,
            cache_dir=settings.embedder_cache_dir,
            offline=settings.embedder_offline,
            max_seq_length=settings.embedder_max_seq_length,
            query_max_seq_length=settings.embedder_query_max_seq_length,
            batch_size=settings.embedder_batch_size,
            threads=settings.embedder_threads,
        )


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def require_ml_extra() -> None:
    """Raise :class:`EmbedderLoadError` with the install command if the ``ml`` extra is absent."""
    if not (_module_available("torch") and _module_available("transformers")):
        raise EmbedderLoadError(INSTALL_HINT)


class TorchEncoder:
    """bge-m3 on PyTorch (CPU): tokenizer, model, CLS pooling, normalisation."""

    def __init__(self, config: BgeM3Config) -> None:
        require_ml_extra()
        if config.offline or config.path is not None:
            # local_files_only alone is not enough: for a .bin checkpoint transformers still asks
            # the Hub about safetensors conversions. The Hub client's offline flag stops every call
            # (process-wide, which is the point: this service never needs the Hub in this mode).
            os.environ["HF_HUB_OFFLINE"] = "1"
        import huggingface_hub
        import torch
        from transformers import AutoModel, AutoTokenizer
        from transformers.utils import logging as transformers_logging

        if config.offline or config.path is not None:
            huggingface_hub.constants.HF_HUB_OFFLINE = True  # already imported: set it as well
        transformers_logging.disable_progress_bar()
        if config.threads:
            torch.set_num_threads(config.threads)
        if config.path is not None:
            if not config.path.is_dir():
                raise EmbedderLoadError(
                    f"EMBEDDER_MODEL_PATH {str(config.path)!r} is not a directory."
                )
            source, options = str(config.path), {"local_files_only": True}
        else:
            source = config.model
            options = {"local_files_only": config.offline, "cache_dir": config.cache_dir}
            if config.revision:
                options["revision"] = config.revision
        try:
            self._tokenizer = AutoTokenizer.from_pretrained(source, **options)
            # No pooler: bge-m3 does not use one (and the checkpoint has no weights for it).
            self._model = AutoModel.from_pretrained(
                source, dtype=torch.float32, add_pooling_layer=False, **options
            )
        except (OSError, ValueError) as exc:  # not cached and offline, no network, corrupt files
            hint = " (offline: the model must already be in the cache)" if config.offline else ""
            raise EmbedderLoadError(
                f"Could not load the bge-m3 model from {source!r}{hint}: {exc}"
            ) from exc
        self._model.eval()
        self._torch = torch

    def encode(self, texts: Sequence[str], max_length: int) -> list[list[float]]:
        torch = self._torch
        batch = self._tokenizer(
            list(texts),
            padding=True,
            truncation=True,
            max_length=max_length,
            return_tensors="pt",
        )
        with torch.inference_mode():
            hidden = self._model(**batch).last_hidden_state
            vectors = torch.nn.functional.normalize(hidden[:, 0], p=2, dim=1)
        return vectors.tolist()


class BgeM3Embedder(Embedder):
    """``EMBEDDER=bge-m3``. See the module docstring."""

    name = "bge-m3"
    dimensions = DIMENSIONS

    def __init__(
        self,
        config: BgeM3Config,
        *,
        load_encoder: Callable[[BgeM3Config], Encoder] = TorchEncoder,
    ) -> None:
        self._config = config
        self._load_encoder = load_encoder
        self._encoder: Encoder | None = None
        self._load_lock = threading.Lock()
        # One worker: see the module docstring. Threads start on the first submit.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bge-m3")
        self.model_version = version_for(config.max_seq_length)

    @classmethod
    def from_settings(cls, settings: Settings) -> BgeM3Embedder:
        require_ml_extra()  # fail here, with the install command, not on the first request
        return cls(BgeM3Config.from_settings(settings))

    # --- loading ---

    def _encoder_loaded(self) -> Encoder:
        """The encoder, loaded on the first call. Runs on the worker thread; the lock makes a
        direct call from another thread (a test, a script) safe too."""
        with self._load_lock:
            if self._encoder is None:
                started = time.perf_counter()
                self._encoder = self._load_encoder(self._config)
                log.info(
                    "embedder_loaded",
                    model_version=self.model_version,
                    seconds=round(time.perf_counter() - started, 1),
                )
            return self._encoder

    async def warmup(self) -> None:
        """Load the model now, off the event loop. Raises :class:`EmbedderLoadError` if it
        cannot be loaded."""
        await asyncio.get_running_loop().run_in_executor(self._executor, self._encoder_loaded)

    # --- embedding ---

    async def embed(
        self,
        texts: Sequence[str],
        *,
        kind: Literal["document", "query"] = "document",
    ) -> list[list[float]]:
        """``kind`` selects the length limit only: bge-m3 takes no prefix for either."""
        items = list(texts)
        if not items:
            return []
        max_length = (
            self._config.query_max_seq_length if kind == "query" else self._config.max_seq_length
        )
        # Texts of similar length share a batch: padding to the longest of 16 chunks is wasted
        # work on a CPU. The order of the result is restored below.
        order = sorted(range(len(items)), key=lambda i: len(items[i]))
        by_position: dict[int, list[float]] = {}
        loop = asyncio.get_running_loop()
        size = self._config.batch_size
        for start in range(0, len(order), size):
            positions = order[start : start + size]
            batch = [items[i] for i in positions]
            # One batch at a time: another caller's query can run between two batches.
            encoded = await loop.run_in_executor(
                self._executor, lambda batch=batch: self._encoder_loaded().encode(batch, max_length)
            )
            # strict: an encoder that returns too few vectors is an error, not a shorter result
            by_position.update(zip(positions, encoded, strict=True))
        return [by_position[position] for position in range(len(items))]

    async def aclose(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._encoder = None
