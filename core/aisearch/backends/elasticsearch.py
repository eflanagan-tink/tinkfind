"""Elasticsearch :class:`~aisearch.interfaces.IndexBackend` (ADR-0002), Basic licence only.

Plain BM25 and kNN ``_search`` requests: no retrievers (RRF), no ELSER, no inference endpoints.
Fusion and reranking happen in the core (:mod:`aisearch.retrieval`). Talks to the REST API with
``httpx``, so there is no extra client dependency.

**Layout per site** (``site.index_alias`` is ``<prefix>-<tenant slug>``):

* ``<alias>-v1-<model_version>``: the chunks, one index document per chunk (``_id`` is
  ``<document id>#<ordinal>``), reached only through the alias ``<alias>``. The mapping records
  the embedding model version and dimensions in ``_meta``; :meth:`ensure_index` refuses an
  existing index of another model. A model change is a new index and an alias switch, which is
  not something ``ensure_index`` does: with the alias already pointing at the old index it only
  verifies and refuses. The "model change" methods (``create_model_index``, ``scan_chunks``,
  ``write_chunks``, ``switch_alias``) do that work for ``python -m aisearch.cli index`` (see
  :mod:`aisearch.reembed`).
* ``<alias>-generations``: one small document per reindex generation (see below). It is its own
  index so that search never has to filter bookkeeping out. All writes to the chunk index use
  ``require_alias`` so a missing index is an error, never an auto-created, dynamically mapped one.

**Fields.** ``title`` and ``text`` are only stored (returned, never searched). The searchable
copies are per language, ``title_fr``/``text_fr`` (analyzer ``fr_text``) or ``title_en``/
``text_en`` (``en_text``), chosen by the document's locale and excluded from ``_source`` so the
text is not kept twice. ``locale``, ``type``, ``doc_id``, ``generation`` and ``model_version``
are keywords, ``taxonomy`` is ``flattened`` (exact, case-sensitive terms per vocabulary), and
``vector`` is a 1024-dimension cosine ``dense_vector`` with an HNSW index. ``updated_at`` is the
document's date; ``written_at`` is when the core wrote the chunk (the clock of the API node that
handled the write; the "refreshed" rule compares it with a generation's ``started_at``).

**Generations.** ``mark_generation`` creates ``<alias>-generations/<generation>`` with
``op_type=create`` (first batch wins, the same on every API node), ``purge_stale`` deletes every
document whose chunks are neither stamped with the generation nor written at or after
``started_at``, then stores ``completed`` and ``deleted`` so a repeat call returns the same
number.

Searches see writes after Elasticsearch's refresh (about a second); ``PUT`` does not wait, as
the contract allows. :meth:`refresh` forces it (tests, and before counting for deletes).
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

from aisearch.config import Settings
from aisearch.db import utcnow
from aisearch.errors import IndexMismatchError, UnavailableError
from aisearch.interfaces import (
    GenerationClosedError,
    GenerationUnknownError,
    IndexBackend,
    IndexSpec,
)
from aisearch.logconfig import get_logger
from aisearch.models import (
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    Chunk,
    DependencyStatus,
    GenerationState,
    Passage,
    RetrievalQuery,
    SiteRef,
    UpsertResult,
)

log = get_logger(__name__)

SCHEMA_VERSION = 1
_SOURCE_FIELDS = ["doc_id", "ordinal", "text", "url", "title", "locale", "type"]
_MAX_NUM_CANDIDATES = 10_000


def _language(locale: str) -> str:
    return locale if locale in SUPPORTED_LOCALES else DEFAULT_LOCALE


def _iso(moment: datetime) -> str:
    """RFC 3339 UTC with milliseconds (the precision of an Elasticsearch ``date``)."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def index_name(alias: str, model_version: str) -> str:
    """The concrete index behind ``alias`` for one embedding model version."""
    return f"{alias}-v{SCHEMA_VERSION}-{model_version}".lower()


def _indexed(fields: dict[str, Any], vector: Sequence[float], model_version: str) -> dict[str, Any]:
    """``fields`` (with ``locale``, ``title`` and ``text``) as indexed: the per-language copies
    BM25 searches, the model version, and the vector rounded to 7 decimals."""
    language = _language(fields["locale"])
    return {
        **fields,
        f"title_{language}": fields["title"],
        f"text_{language}": fields["text"],
        "model_version": model_version,
        "vector": [round(x, 7) for x in vector],
    }


def build_index_body(
    alias: str,
    spec: IndexSpec,
    *,
    shards: int = 1,
    replicas: int = 0,
    with_alias: bool = True,
) -> dict[str, Any]:
    """Settings, mappings and (unless ``with_alias`` is False) the alias of a new chunk index.
    A model change builds the new index without it and attaches it in one atomic switch."""
    fr_stop = {"type": "stop", "stopwords": "_french_"}
    en_stop = {"type": "stop", "stopwords": "_english_"}
    return {
        "settings": {
            "index": {"number_of_shards": shards, "number_of_replicas": replicas},
            "analysis": {
                "filter": {
                    "fr_elision": {
                        "type": "elision",
                        "articles_case": True,
                        "articles": [
                            "l",
                            "m",
                            "t",
                            "qu",
                            "n",
                            "s",
                            "j",
                            "d",
                            "c",
                            "jusqu",
                            "quoiqu",
                            "lorsqu",
                            "puisqu",
                        ],
                    },
                    "fr_stop": fr_stop,
                    "fr_stemmer": {"type": "stemmer", "language": "light_french"},
                    "en_possessive": {"type": "stemmer", "language": "possessive_english"},
                    "en_stop": en_stop,
                    "en_stemmer": {"type": "stemmer", "language": "light_english"},
                },
                "analyzer": {
                    # elision, stop words and a light stemmer as the built-in `french` analyzer,
                    # then accent folding, so "ete" finds "été".
                    "fr_text": {
                        "tokenizer": "standard",
                        "filter": [
                            "fr_elision",
                            "lowercase",
                            "fr_stop",
                            "asciifolding",
                            "fr_stemmer",
                        ],
                    },
                    "en_text": {
                        "tokenizer": "standard",
                        "filter": [
                            "en_possessive",
                            "lowercase",
                            "en_stop",
                            "asciifolding",
                            "en_stemmer",
                        ],
                    },
                },
            },
        },
        "mappings": {
            "dynamic": "strict",
            "_meta": {
                "schema": SCHEMA_VERSION,
                "embedding_model_version": spec.embedding_model_version,
                "dimensions": spec.dimensions,
            },
            "_source": {"excludes": ["title_fr", "text_fr", "title_en", "text_en", "vector"]},
            "properties": {
                "doc_id": {"type": "keyword"},
                "ordinal": {"type": "integer"},
                "chunk_count": {"type": "integer", "index": False},
                "url": {"type": "keyword", "index": False, "doc_values": False},
                "title": {"type": "keyword", "index": False, "doc_values": False},
                "text": {"type": "keyword", "index": False, "doc_values": False},
                "title_fr": {"type": "text", "analyzer": "fr_text"},
                "text_fr": {"type": "text", "analyzer": "fr_text"},
                "title_en": {"type": "text", "analyzer": "en_text"},
                "text_en": {"type": "text", "analyzer": "en_text"},
                "locale": {"type": "keyword"},
                "type": {"type": "keyword"},
                "taxonomy": {"type": "flattened"},
                "metadata": {"type": "object", "enabled": False},
                "generation": {"type": "keyword"},
                "model_version": {"type": "keyword"},
                "updated_at": {"type": "date"},
                "written_at": {"type": "date"},
                "vector": {
                    "type": "dense_vector",
                    "dims": spec.dimensions,
                    "index": True,
                    "similarity": "cosine",
                    "index_options": {"type": "hnsw", "m": 16, "ef_construction": 100},
                },
            },
        },
        "aliases": {alias: {}} if with_alias else {},
    }


_GENERATIONS_BODY = {
    "settings": {"index": {"number_of_shards": 1, "number_of_replicas": 0}},
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "generation": {"type": "keyword"},
            "started_at": {"type": "date"},
            "completed": {"type": "boolean"},
            "completed_at": {"type": "date"},
            "deleted": {"type": "integer"},
        },
    },
}

_MARK_COMPLETED = (
    "if (ctx._source.completed == true) { ctx.op = 'noop' } else { "
    "ctx._source.completed = true; ctx._source.deleted = params.deleted; "
    "ctx._source.completed_at = params.at; }"
)


def _filters(query: RetrievalQuery) -> list[dict[str, Any]]:
    """Locale, type (any of) and taxonomy (every vocabulary, any of its terms)."""
    filters: list[dict[str, Any]] = [{"term": {"locale": query.locale}}]
    if query.types:
        filters.append({"terms": {"type": list(query.types)}})
    for vocabulary, terms in query.taxonomy.items():
        filters.append({"terms": {f"taxonomy.{vocabulary}": list(terms)}})
    return filters


class ElasticsearchIndexBackend(IndexBackend):
    name = "elasticsearch"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        shards: int = 1,
        replicas: int = 0,
        health_timeout: float = 2.0,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._client = client
        self._shards = shards
        self._replicas = replicas
        self._health_timeout = health_timeout
        self._clock = clock
        self._ensured: set[tuple[str, str, int]] = set()
        self._generation_indexes: set[str] = set()

    @classmethod
    def from_settings(cls, settings: Settings) -> ElasticsearchIndexBackend:
        auth = None
        if settings.elasticsearch_username and settings.elasticsearch_password:
            auth = httpx.BasicAuth(
                settings.elasticsearch_username,
                settings.elasticsearch_password.get_secret_value(),
            )
        client = httpx.AsyncClient(
            base_url=settings.elasticsearch_url,
            auth=auth,
            timeout=httpx.Timeout(settings.elasticsearch_timeout_seconds, connect=2.0),
        )
        return cls(
            client,
            replicas=settings.elasticsearch_replicas,
            health_timeout=settings.health_timeout_seconds,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- plumbing ---

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        ndjson: str | None = None,
        params: dict[str, Any] | None = None,
        expected: tuple[int, ...] = (200,),
    ) -> httpx.Response:
        """One request. A status outside ``expected`` or a transport failure is a 503 for the
        caller; the Elasticsearch error type is logged, never the request or response body."""
        try:
            if ndjson is not None:
                response = await self._client.request(
                    method,
                    path,
                    content=ndjson.encode(),
                    params=params,
                    headers={"Content-Type": "application/x-ndjson"},
                )
            else:
                response = await self._client.request(method, path, json=body, params=params)
        except httpx.HTTPError as exc:
            log.error("index_unreachable", error_type=type(exc).__name__)
            raise UnavailableError("The search index is unreachable.") from exc
        if response.status_code not in expected:
            log.error(
                "index_error",
                status=response.status_code,
                error_type=_error_type(response),
                method=method,
            )
            raise UnavailableError("The search index failed to process the request.")
        return response

    async def health(self) -> DependencyStatus:
        started = time.perf_counter()
        try:
            response = await self._client.get("/_cluster/health", timeout=self._health_timeout)
            response.raise_for_status()
            cluster_status = response.json().get("status")
        except (httpx.HTTPError, ValueError):
            return DependencyStatus(status="down")
        # yellow is normal on a single node (replicas cannot be assigned); red is not.
        if cluster_status not in ("green", "yellow"):
            return DependencyStatus(status="down")
        return DependencyStatus(
            status="up", latency_ms=round((time.perf_counter() - started) * 1000)
        )

    async def refresh(self, site: SiteRef) -> None:
        """Make every write so far searchable. Not part of the interface: a backend-specific
        helper for tests, and used internally before counting."""
        await self._call("POST", f"/{site.index_alias}/_refresh", expected=(200, 404))

    # --- index lifecycle ---

    async def ensure_index(self, site: SiteRef, spec: IndexSpec) -> None:
        key = (site.index_alias, spec.embedding_model_version, spec.dimensions)
        if key in self._ensured:
            return
        for _ in range(2):  # the second pass covers losing a creation race to another node
            response = await self._call("GET", f"/{site.index_alias}/_mapping", expected=(200, 404))
            if response.status_code == 200:
                self._check_existing(response.json(), spec)
                self._ensured.add(key)
                return
            if await self._create_index(site, spec):
                self._ensured.add(key)
                return
        raise UnavailableError("The search index could not be created.")

    async def _create_index(
        self, site: SiteRef, spec: IndexSpec, *, with_alias: bool = True
    ) -> bool:
        """Create ``<alias>-v1-<model version>``. ``False`` when it already exists (another node
        won the race); any other refusal is an error."""
        name = self.index_for_model(site, spec.embedding_model_version)
        created = await self._call(
            "PUT",
            f"/{name}",
            body=build_index_body(
                site.index_alias,
                spec,
                shards=self._shards,
                replicas=self._replicas,
                with_alias=with_alias,
            ),
            expected=(200, 400),
        )
        if created.status_code == 200:
            log.info("index_created", index=name)
            return True
        if _error_type(created) != "resource_already_exists_exception":
            log.error("index_error", status=400, error_type=_error_type(created))
            raise UnavailableError("The search index failed to process the request.")
        return False

    @staticmethod
    def _check_existing(mappings: dict[str, Any], spec: IndexSpec) -> None:
        for name, body in mappings.items():
            meta = body.get("mappings", {}).get("_meta", {})
            if (
                meta.get("embedding_model_version") != spec.embedding_model_version
                or meta.get("dimensions") != spec.dimensions
            ):
                log.error(
                    "index_model_mismatch",
                    index=name,
                    index_model=meta.get("embedding_model_version"),
                    configured_model=spec.embedding_model_version,
                )
                raise IndexMismatchError(
                    "The site's index was built with another embedding model. "
                    "Re-embed into a new index and switch the alias."
                )

    # --- writes ---

    async def _bulk(
        self, alias: str, actions: list[dict[str, Any]], *, require_alias: bool = True
    ) -> None:
        """Send index and delete actions (``actions`` alternates action line and source).
        ``alias`` is an alias, or a concrete index name with ``require_alias=False`` (the
        model-change copy writes to the new index before it has the alias)."""
        lines = [json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in actions]
        response = await self._call(
            "POST",
            f"/{alias}/_bulk",
            ndjson="\n".join(lines) + "\n",
            params={"require_alias": "true"} if require_alias else None,
            expected=(200, 404),
        )
        if response.status_code == 404:
            self._ensured = {key for key in self._ensured if key[0] != alias}
            log.error("index_missing", alias=alias)
            raise UnavailableError("The site's index does not exist; retry the request.")
        payload = response.json()
        if payload.get("errors"):
            failed = [
                item
                for entry in payload["items"]
                for op, item in entry.items()
                if item["status"] >= 400 and not (op == "delete" and item["status"] == 404)
            ]
            if failed:
                log.error(
                    "index_bulk_failed",
                    failures=len(failed),
                    error_type=(failed[0].get("error") or {}).get("type"),
                )
                raise UnavailableError("The search index rejected part of the write.")

    async def _chunk_count(self, alias: str, document_id: str) -> int | None:
        """How many chunks the document has now, read from chunk 0 with a real-time get (it sees
        a write that is not searchable yet). ``None`` when the document is absent."""
        response = await self._call(
            "POST",
            f"/{alias}/_mget",
            body={"docs": [{"_id": f"{document_id}#0", "_source": ["chunk_count"]}]},
            expected=(200, 404),
        )
        if response.status_code == 404:
            return None
        doc = response.json()["docs"][0]
        if not doc.get("found"):
            return None
        return int(doc["_source"].get("chunk_count", 1))

    async def upsert_document(
        self,
        site: SiteRef,
        document_id: str,
        chunks: Sequence[Chunk],
        *,
        generation: str | None = None,
    ) -> UpsertResult:
        if not chunks:
            raise ValueError("A document has at least one chunk.")
        alias = site.index_alias
        written_at = _iso(self._clock())
        previous = await self._chunk_count(alias, document_id)
        actions: list[dict[str, Any]] = []
        for chunk in chunks:
            actions.append({"index": {"_id": chunk.id}})
            actions.append(self._source(chunk, generation, written_at, len(chunks)))
        # A shorter new version must not keep the old tail: delete those chunks by id.
        for ordinal in range(len(chunks), previous or 0):
            actions.append({"delete": {"_id": f"{document_id}#{ordinal}"}})
        await self._bulk(alias, actions)
        return UpsertResult(created=previous is None, chunks=len(chunks))

    @staticmethod
    def _source(
        chunk: Chunk, generation: str | None, written_at: str, count: int
    ) -> dict[str, Any]:
        source = _indexed(
            {
                "doc_id": chunk.document_id,
                "ordinal": chunk.ordinal,
                "chunk_count": count,
                "url": chunk.url,
                "title": chunk.title,
                "text": chunk.text,
                "locale": chunk.locale,
                "type": chunk.type,
                "taxonomy": chunk.taxonomy,
                "metadata": chunk.metadata,
                "updated_at": _iso(chunk.updated_at),
                "written_at": written_at,
            },
            chunk.vector,
            chunk.embedding_model_version,
        )
        if generation is not None:
            source["generation"] = generation
        return source

    async def delete_document(self, site: SiteRef, document_id: str) -> bool:
        alias = site.index_alias
        count = await self._chunk_count(alias, document_id)
        if count is not None:
            await self._bulk(
                alias, [{"delete": {"_id": f"{document_id}#{n}"}} for n in range(count)]
            )
            return True
        # No chunk 0: either it never existed, or an earlier failure left orphans. Sweep them.
        removed = await self._delete_by_query(alias, {"term": {"doc_id": document_id}})
        return removed > 0

    async def _delete_by_query(self, alias: str, query: dict[str, Any]) -> int:
        response = await self._call(
            "POST",
            f"/{alias}/_delete_by_query",
            body={"query": query},
            params={"conflicts": "proceed", "refresh": "true"},
            expected=(200, 404),
        )
        return 0 if response.status_code == 404 else int(response.json().get("deleted", 0))

    async def _count_documents(self, alias: str, query: dict[str, Any]) -> int:
        """Documents (not chunks) matching ``query``: every document has exactly one chunk 0."""
        await self._call("POST", f"/{alias}/_refresh", expected=(200, 404))
        response = await self._call(
            "POST",
            f"/{alias}/_count",
            body={"query": {"bool": {"filter": [{"term": {"ordinal": 0}}], "must": [query]}}},
            expected=(200, 404),
        )
        return 0 if response.status_code == 404 else int(response.json()["count"])

    async def delete_documents(
        self, site: SiteRef, *, doc_type: str | None = None, locale: str | None = None
    ) -> int:
        filters: list[dict[str, Any]] = []
        if doc_type is not None:
            filters.append({"term": {"type": doc_type}})
        if locale is not None:
            filters.append({"term": {"locale": locale}})
        query: dict[str, Any] = {"bool": {"filter": filters}} if filters else {"match_all": {}}
        documents = await self._count_documents(site.index_alias, query)
        await self._delete_by_query(site.index_alias, query)
        return documents

    # --- generations ---

    def _generations(self, site: SiteRef) -> str:
        return f"{site.index_alias}-generations"

    async def _ensure_generations_index(self, site: SiteRef) -> str:
        name = self._generations(site)
        if name not in self._generation_indexes:
            response = await self._call(
                "PUT", f"/{name}", body=_GENERATIONS_BODY, expected=(200, 400)
            )
            if response.status_code == 400 and (
                _error_type(response) != "resource_already_exists_exception"
            ):
                raise UnavailableError("The search index failed to process the request.")
            self._generation_indexes.add(name)
        return name

    @staticmethod
    def _state(generation: str, source: dict[str, Any]) -> GenerationState:
        return GenerationState(
            generation=generation,
            started_at=datetime.fromisoformat(source["started_at"]),
            completed=bool(source.get("completed", False)),
            deleted=source.get("deleted"),
        )

    async def _read_generation(self, site: SiteRef, generation: str) -> GenerationState | None:
        response = await self._call(
            "GET",
            f"/{self._generations(site)}/_doc/{quote(generation, safe='')}",
            expected=(200, 404),
        )
        if response.status_code == 404:
            return None
        return self._state(generation, response.json()["_source"])

    async def mark_generation(self, site: SiteRef, generation: str) -> GenerationState:
        name = await self._ensure_generations_index(site)
        started_iso = _iso(self._clock())
        response = await self._call(
            "PUT",
            f"/{name}/_create/{quote(generation, safe='')}",
            body={"generation": generation, "started_at": started_iso, "completed": False},
            params={"refresh": "true"},
            expected=(201, 409),
        )
        if response.status_code == 201:
            return GenerationState(generation, datetime.fromisoformat(started_iso))
        state = await self._read_generation(site, generation)
        if state is None:  # deleted between the two calls: practically impossible
            raise UnavailableError("The generation state is unavailable; retry the request.")
        if state.completed:
            raise GenerationClosedError(generation)
        return state

    async def purge_stale(self, site: SiteRef, generation: str) -> int:
        state = await self._read_generation(site, generation)
        if state is None:
            raise GenerationUnknownError(generation)
        if state.completed:
            return state.deleted or 0
        alias = site.index_alias
        # Not refreshed: stamped with another generation (or none) AND written before the first
        # batch of this one arrived. A plain PUT during the reindex has a later `written_at`.
        stale: dict[str, Any] = {
            "bool": {
                "must_not": [
                    {"term": {"generation": generation}},
                    {"range": {"written_at": {"gte": _iso(state.started_at)}}},
                ]
            }
        }
        deleted = await self._count_documents(alias, stale)
        await self._delete_by_query(alias, stale)
        await self._call(
            "POST",
            f"/{self._generations(site)}/_update/{quote(generation, safe='')}",
            body={
                "script": {
                    "lang": "painless",
                    "source": _MARK_COMPLETED,
                    "params": {"deleted": deleted, "at": _iso(self._clock())},
                }
            },
            params={"refresh": "true"},
        )
        final = await self._read_generation(site, generation)
        return (final.deleted or 0) if final else deleted

    # --- model change: a new index beside the live one, then an alias switch ---
    # Not part of IndexBackend: another backend does its own version of this (see aisearch.reembed).

    @staticmethod
    def index_for_model(site: SiteRef, model_version: str) -> str:
        """The name of the site's index for one embedding model version."""
        return index_name(site.index_alias, model_version)

    async def alias_indexes(self, site: SiteRef) -> list[str]:
        """The concrete indexes the site's alias points at (empty when it does not exist)."""
        response = await self._call("GET", f"/_alias/{site.index_alias}", expected=(200, 404))
        return sorted(response.json()) if response.status_code == 200 else []

    async def index_model_version(self, index: str) -> str | None:
        """The embedding model version recorded in a chunk index's mapping; ``None`` if the
        index does not exist."""
        response = await self._call("GET", f"/{index}/_mapping", expected=(200, 404))
        if response.status_code == 404:
            return None
        meta = next(iter(response.json().values())).get("mappings", {}).get("_meta", {})
        return meta.get("embedding_model_version")

    async def ping(self) -> None:
        """Raise :class:`UnavailableError` unless Elasticsearch answers. Unlike :meth:`health`,
        the state of its indexes does not count: this tells a failing index from a failing
        service."""
        await self._call("GET", "/_cluster/health")

    async def index_exists(self, name: str) -> bool:
        """Whether an index (or an alias) of this name exists."""
        response = await self._call("HEAD", f"/{name}", expected=(200, 404))
        return response.status_code == 200

    def is_chunk_index(self, site: SiteRef, name: str, model_version: str | None = None) -> bool:
        """Whether ``name`` is a chunk index of the site: with ``model_version``, exactly the one
        of that model; without, one of any model (so those kept for a rollback too). Never a
        prefix match on the alias: ``foo`` does not claim the indexes of ``foo-bar``."""
        if model_version is None:
            return name.startswith(index_name(site.index_alias, ""))
        return name == index_name(site.index_alias, model_version)

    async def unowned_indexes(self, prefix: str, sites: Sequence[SiteRef]) -> list[str]:
        """The ``<prefix>-*`` indexes whose *name* is none of ``sites``': not its generations
        and not one of its chunk indexes (:meth:`is_chunk_index`). What an alias points at is
        not looked at."""
        response = await self._call(
            "GET", f"/_cat/indices/{prefix}-*", params={"format": "json", "h": "index"}
        )
        generations = {self._generations(site) for site in sites}
        return sorted(
            name
            for row in response.json()
            if (name := row["index"]) not in generations
            and not any(self.is_chunk_index(site, name) for site in sites)
        )

    async def chunk_count(self, index: str) -> int:
        """Chunks in an index, after a refresh so that writes of the last second count."""
        await self._call("POST", f"/{index}/_refresh")
        response = await self._call("GET", f"/{index}/_count")
        return int(response.json()["count"])

    async def create_model_index(self, site: SiteRef, spec: IndexSpec) -> str:
        """Create ``<alias>-v1-<model version>`` *without* the alias, unless it exists (then check
        it is of this model: re-running a copy is allowed). Returns its name."""
        name = self.index_for_model(site, spec.embedding_model_version)
        response = await self._call("GET", f"/{name}/_mapping", expected=(200, 404))
        if response.status_code == 200:
            self._check_existing(response.json(), spec)
        else:
            await self._create_index(site, spec, with_alias=False)
        return name

    async def scan_chunks(
        self, index: str, *, batch_size: int = 100, fields: Sequence[str] | None = None
    ) -> AsyncIterator[list[tuple[str, dict[str, Any]]]]:
        """Every chunk of an index as ``(chunk id, stored source)``, in batches, by document and
        ordinal. The stored source has the text, title, url, locale, type, taxonomy, metadata and
        dates but not the vector or the per-language analysed copies; ``fields`` returns only those
        of it that are named."""
        await self._call("POST", f"/{index}/_refresh")
        after: list[Any] | None = None
        while True:
            body: dict[str, Any] = {
                "size": batch_size,
                "track_total_hits": False,
                "sort": [{"doc_id": "asc"}, {"ordinal": "asc"}],
            }
            if after is not None:
                body["search_after"] = after
            if fields is not None:
                body["_source"] = list(fields)
            hits = (await self._call("POST", f"/{index}/_search", body=body)).json()["hits"]["hits"]
            if not hits:
                return
            yield [(hit["_id"], hit["_source"]) for hit in hits]
            after = hits[-1]["sort"]

    async def write_chunks(
        self,
        index: str,
        rows: Sequence[tuple[str, dict[str, Any]]],
        vectors: Sequence[Sequence[float]],
        model_version: str,
    ) -> None:
        """Write chunks (as scanned from another index) into ``index`` with new vectors and the
        new model version. Same ids, so repeating a write replaces and never duplicates."""
        actions: list[dict[str, Any]] = []
        for (chunk_id, stored), vector in zip(rows, vectors, strict=True):
            actions.append({"index": {"_id": chunk_id}})
            actions.append(_indexed(stored, vector, model_version))
        await self._bulk(index, actions, require_alias=False)

    async def delete_chunks(self, index: str, chunk_ids: Sequence[str]) -> None:
        """Delete chunks of ``index`` by id (a chunk already gone is not an error)."""
        if chunk_ids:
            actions = [{"delete": {"_id": chunk_id}} for chunk_id in chunk_ids]
            await self._bulk(index, actions, require_alias=False)

    async def switch_alias(
        self, site: SiteRef, index: str, *, previous: Sequence[str] | None = None
    ) -> list[str]:
        """Point the site's alias at ``index`` and away from every other index, in one atomic
        request: a search sees the old index or the new one, never neither. ``previous`` is what
        the caller just read behind the alias (none: it is read here). Returns the indexes the
        alias pointed at before (kept, not deleted: they are the way back)."""
        alias = site.index_alias
        previous = list(previous) if previous is not None else await self.alias_indexes(site)
        actions: list[dict[str, Any]] = [
            {"remove": {"index": name, "alias": alias}} for name in previous if name != index
        ]
        actions.append({"add": {"index": index, "alias": alias}})
        await self._call("POST", "/_aliases", body={"actions": actions})
        self._ensured = {key for key in self._ensured if key[0] != alias}
        log.info("alias_switched", alias=alias, to_index=index, from_indexes=previous)
        return previous

    # --- search ---

    async def _search(self, alias: str, body: dict[str, Any], source: str) -> list[Passage]:
        response = await self._call("POST", f"/{alias}/_search", body=body, expected=(200, 404))
        if response.status_code == 404:  # no index yet: an empty site
            return []
        passages: list[Passage] = []
        for hit in response.json()["hits"]["hits"]:
            doc = hit["_source"]
            passages.append(
                Passage(
                    chunk_id=hit["_id"],
                    document_id=doc["doc_id"],
                    ordinal=doc["ordinal"],
                    text=doc["text"],
                    url=doc["url"],
                    title=doc["title"],
                    locale=doc["locale"],
                    type=doc["type"],
                    score=float(hit["_score"] or 0.0),
                    source=source,  # type: ignore[arg-type]
                )
            )
        return passages

    async def bm25_search(self, site: SiteRef, query: RetrievalQuery) -> list[Passage]:
        language = _language(query.locale)
        body = {
            "size": query.limit,
            "_source": _SOURCE_FIELDS,
            "track_total_hits": False,
            "query": {
                "bool": {
                    "must": [
                        {
                            "multi_match": {
                                "query": query.text,
                                "fields": [f"title_{language}^2", f"text_{language}"],
                                "type": "best_fields",
                                "tie_breaker": 0.3,
                            }
                        }
                    ],
                    "filter": _filters(query),
                }
            },
        }
        return await self._search(site.index_alias, body, "bm25")

    async def knn_search(
        self, site: SiteRef, vector: Sequence[float], query: RetrievalQuery
    ) -> list[Passage]:
        body = {
            "size": query.limit,
            "_source": _SOURCE_FIELDS,
            "track_total_hits": False,
            "knn": {
                "field": "vector",
                "query_vector": [round(x, 7) for x in vector],
                "k": query.limit,
                "num_candidates": min(max(query.limit * 4, 100), _MAX_NUM_CANDIDATES),
                "filter": _filters(query),  # inside the kNN search, not after it
            },
        }
        return await self._search(site.index_alias, body, "knn")


def _error_type(response: httpx.Response) -> str | None:
    try:
        error = response.json().get("error")
    except ValueError:
        return None
    return error.get("type") if isinstance(error, dict) else None
