"""Read-only Drupal database connector: a :class:`~aisearch.interfaces.SourceConnector` that maps
the public content of a Drupal 10 site, straight from its database, to the canonical document
(``docs/api/document-schema.md``, "Mapping example: Drupal node"). What was found on the first
site, and why each table is read or not, is in ``DRUPAL_DB_NOTES.md`` next to this file.

Boundaries (agreed with the site owner, enforced here and not only by convention):

* **Read-only.** The session is opened ``READ ONLY`` and verified; every statement goes through
  :class:`GuardedDatabase`, which accepts a single ``SELECT`` and nothing else.
* **Content tables only.** The guard also checks every table name against an allow list (node,
  node access, path aliases, taxonomy terms, paragraphs, block content and their field tables).
  Users, sessions, webform submissions, orders, logs, caches and config are not on it, so a
  coding mistake cannot read them.
* **Published and anonymous-accessible only.** A translation is sent when its own ``status`` is 1
  and ``node_access`` gives anonymous visitors a view grant (the ``all`` realm, gid 0). Where
  that cannot be established the translation is skipped, never guessed.

Text comes from the node's own fields and from its paragraph tree (container paragraphs,
accordions, tabs, rich text, cards, reusable blocks), in a fixed reading order, cleaned with the
crawler's HTML helper. Nothing here writes; sending the documents to the core, with a generation,
is :mod:`aisearch.connectors.push`.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import quote, unquote, urlsplit

from aisearch.connectors.sitemap import RunReport
from aisearch.errors import ConfigError
from aisearch.extract.html import MAX_BODY, MAX_TITLE, html_fragment_to_text
from aisearch.extract.urls import normalize_url
from aisearch.interfaces import SourceConnector
from aisearch.logconfig import get_logger
from aisearch.models import SUPPORTED_LOCALES, DependencyStatus, Document, SiteRef
from aisearch.text import squash

if TYPE_CHECKING:
    from aisearch.config import Settings

log = get_logger(__name__)

# --- What is read, per bundle ---

# Reading order inside a paragraph: its own texts first, then its children in this field order.
# A heading-like field (title, accordion or tab title) comes before the body it introduces.
PARAGRAPH_TEXT_FIELDS = (
    "field_title",
    "field_subtitle",
    "field_accordion_title",
    "field_onglet_title",
    "field_route_name",
    "field_sub_title_direction1",
    "field_sub_title_direction2",
    "field_content",
    "field_description",
    "field_extended_description",
)
PARAGRAPH_CHILD_FIELDS = (
    "field_inside_content",
    "field_paragraph",
    "field_accordion_wrapper",
    "field_accordion_body",
    "field_field_onglet_wrapper",
    "field_onglet_content",
    "field_food_menu_items",
    "field_route_direction_1",
    "field_route_direction_2",
)
PARAGRAPH_BLOCK_FIELD = "field_block"  # reusable block_content, body text only
# Paragraph types that are read; any other type (and its children) is left out: carousels,
# promotional tiles, fare tiles, maps, social buttons, related-article teasers, alerts.
PARAGRAPH_TYPES = frozenset(
    {
        "accordion",
        "accordion_wrapper",
        "block",
        "card",
        "ckeditor",
        "content_wrapper",
        "food_menu_category",
        "food_menu_item",
        "hero_banner",
        "jumbotron",
        "onglet",
        "onglet_wrapper",
        "route",
        "scroll_driven_animation",
        "switcher_route",
    }
)
# Term reference fields of the node, read as taxonomy (vocabulary = the term's vocabulary id).
TAXONOMY_FIELDS = (
    "field_categories_research",
    "field_blog_tags",
    "field_faq_category",
    "field_promo_category",
    "field_related_seasons",
    "field_reservia_category",
    "field_route_entity",
)
_MAX_PARAGRAPH_DEPTH = 12
_STATION_ADDRESS = ("field_street", "field_town", "field_province", "field_postal_code")


@dataclass(frozen=True, slots=True)
class BundleSpec:
    """Node text fields in reading order, then the paragraph reference fields. A tuple entry is a
    group joined on one line with ``, `` (an address)."""

    text: tuple[str | tuple[str, ...], ...] = ()
    paragraphs: tuple[str, ...] = ()


_PARAGRAPHS = ("field_paragraph",)
BUNDLE_SPECS: dict[str, BundleSpec] = {
    "page": BundleSpec(("body",), _PARAGRAPHS),
    "page_paragraph": BundleSpec(("field_surtitle",), _PARAGRAPHS),
    "page_hub": BundleSpec(("field_surtitle",), _PARAGRAPHS),
    "route_page": BundleSpec(("body",), _PARAGRAPHS),
    "classes_and_services_page": BundleSpec(("body",), _PARAGRAPHS),
    "service_status_page": BundleSpec(("body",), _PARAGRAPHS),
    "food_menu": BundleSpec(("body", "field_ckeditor"), _PARAGRAPHS),
    "blog_content": BundleSpec(("body",), _PARAGRAPHS),
    "text": BundleSpec(("body",)),
    "webform": BundleSpec(("body",)),  # the page text only; the form and its submissions never
    "sale_page": BundleSpec(("field_ckeditor_live", "field_ckeditor_post"), _PARAGRAPHS),
    "lowest_fare": BundleSpec(("field_conditions_text",), _PARAGRAPHS),
    "faq": BundleSpec(("field_answer", "field_answer_short", "field_answer_long")),
    "station_content": BundleSpec(
        (
            _STATION_ADDRESS,
            "field_direction",
            "field_stationnement",
            "field_accessibility",
            "field_wheel_chair_comments",
            "field_baggage_comments",
            "field_comments_on_ticket_counter",
            "field_comments_other_services",
            "field_comments_panorama_lounge",
            "field_business_lounges_access",
            "field_special_opening_hours",
            "field_more_infos",
        )
    ),
}
# Mapped, but not read unless asked for with --bundle: "text" holds snippets of the booking
# application (their titles are paths such as /reservia_content/...), "webform" holds forms whose
# only readable text is a line or two.
OPTIONAL_BUNDLES = frozenset({"text", "webform"})
DEFAULT_BUNDLES = tuple(b for b in BUNDLE_SPECS if b not in OPTIONAL_BUNDLES)

# --- The database boundary ---

_ALLOWED_TABLE = re.compile(
    r"^(?:node_field_data|node_access|path_alias|taxonomy_term_field_data|paragraphs_item_field_data"
    r"|block_content_field_data|(?:node|paragraph|block_content)__[a-z0-9_]+)$"
)
_TABLE_REF = re.compile(r"\b(?:FROM|JOIN)\s+`?([A-Za-z0-9_]+)`?", re.IGNORECASE)
# A lone SELECT that only reads: no second statement, comment, file output, row lock or sleep.
_FORBIDDEN_SQL = re.compile(
    r";|--|/\*|#|\b(?:INTO|OUTFILE|DUMPFILE|LOCK|FOR\s+UPDATE|SLEEP|BENCHMARK|GET_LOCK)\b",
    re.IGNORECASE,
)


class ReadOnlyViolation(ConfigError):
    """A statement the connector must never send: not a lone SELECT, or a table off the list."""


def check_select_sql(sql: str) -> None:
    """Raise :class:`ReadOnlyViolation` unless ``sql`` is one ``SELECT`` over allowed tables."""
    text = sql.strip()
    if not text.upper().startswith("SELECT") or _FORBIDDEN_SQL.search(text):
        raise ReadOnlyViolation(
            "Only a single SELECT statement may be sent to the Drupal database."
        )
    for table in _TABLE_REF.findall(text):
        if not _ALLOWED_TABLE.match(table):
            raise ReadOnlyViolation(
                f"Table {table!r} is not a content table the connector may read."
            )


class DrupalDatabase(Protocol):
    """What the connector needs of a database: run one SELECT, release the connection."""

    def select(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]: ...

    def close(self) -> None: ...


class GuardedDatabase:
    """Any :class:`DrupalDatabase`, with every statement checked by :func:`check_select_sql`."""

    def __init__(self, inner: DrupalDatabase) -> None:
        self._inner = inner

    def select(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        check_select_sql(sql)
        return self._inner.select(sql, params)

    def close(self) -> None:
        self._inner.close()


@dataclass(frozen=True, slots=True, repr=False)
class DbSettings:
    """Connection settings. The password is never part of the URL, ``repr`` or any message."""

    host: str
    port: int
    user: str
    database: str
    password: str

    def __repr__(self) -> str:
        return f"DbSettings({self.user}@{self.host}:{self.port}/{self.database})"

    @classmethod
    def from_url(cls, url: str, password: str) -> DbSettings:
        """``mysql://user@host:port/database``. A password in the URL is refused: it would end up
        in shell history and process lists; it comes from the environment or a file."""
        try:
            parts = urlsplit(url)
            port = parts.port or 3306
        except ValueError as exc:
            raise ConfigError("The database URL is not valid.") from exc
        if parts.scheme not in ("mysql", "mariadb"):
            raise ConfigError("The database URL must look like mysql://user@host:port/database.")
        if parts.password:
            raise ConfigError("Leave the password out of the database URL; use the environment.")
        database = parts.path.lstrip("/")
        if not (parts.hostname and parts.username and database):
            raise ConfigError("The database URL must look like mysql://user@host:port/database.")
        if not password:
            raise ConfigError("No database password: the environment variable is empty or unset.")
        return cls(parts.hostname, port, unquote(parts.username), unquote(database), password)


class PyMySqlDatabase:
    """A PyMySQL connection that is read-only by construction: the session is set to
    ``READ ONLY`` and verified, then one consistent-snapshot read-only transaction covers the
    whole run. Rolled back on close, never committed."""

    def __init__(self, settings: DbSettings, *, timeout_seconds: float = 120.0) -> None:
        import pymysql  # local: the driver is only needed for a real database

        self._conn = pymysql.connect(
            host=settings.host,
            port=settings.port,
            user=settings.user,
            password=settings.password,
            database=settings.database,
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=timeout_seconds,
            autocommit=True,
        )
        try:
            with self._conn.cursor() as cursor:
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
                cursor.execute("SELECT @@session.tx_read_only")
                row = cursor.fetchone()
                if not row or int(row[0]) != 1:
                    raise ReadOnlyViolation("The database session could not be set read-only.")
                cursor.execute("START TRANSACTION READ ONLY, WITH CONSISTENT SNAPSHOT")
        except Exception:
            self._conn.close()
            raise

    def select(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        with self._conn.cursor() as cursor:
            cursor.execute(sql, tuple(params))
            return list(cursor.fetchall())

    def close(self) -> None:
        try:
            self._conn.rollback()
        finally:
            self._conn.close()


# --- Config ---


@dataclass(frozen=True, slots=True)
class DrupalDbConfig:
    base_url: str  # https://www.example.com : scheme and host, no language prefix
    bundles: tuple[str, ...] = DEFAULT_BUNDLES
    locales: tuple[str, ...] = SUPPORTED_LOCALES

    def __post_init__(self) -> None:
        unknown = [b for b in self.bundles if b not in BUNDLE_SPECS]
        if unknown:
            raise ConfigError(
                f"No field mapping for bundle(s) {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(BUNDLE_SPECS))}."
            )
        if not self.bundles:
            raise ConfigError("At least one bundle is needed.")
        if normalize_url(self.base_url) is None:
            raise ConfigError("The base URL must be an absolute http(s) URL.")

    def is_complete(self, site_locales: Sequence[str] = ()) -> bool:
        """Whether this run covers everything the connector knows for the site (so a full run
        may complete its generation and delete what it did not see)."""
        wanted = set(site_locales) or set(SUPPORTED_LOCALES)
        return set(DEFAULT_BUNDLES) <= set(self.bundles) and wanted <= set(self.locales)


# --- Loaded rows ---

type ByLang = dict[str, list[tuple[int, Any]]]  # langcode -> [(delta, value)] in delta order


def _in(values: Sequence[Any]) -> tuple[str, list[Any]]:
    return ", ".join(["%s"] * len(values)), list(values)


class _Content:
    """One consistent read of everything the documents are built from, indexed in memory. Sizes
    are those of a site's content, not of its logs or fare tables, so this stays small."""

    def __init__(self, db: DrupalDatabase, config: DrupalDbConfig, since: datetime | None) -> None:
        self.db = db
        self.config = config
        self.locales = tuple(config.locales)
        self.bundles = tuple(config.bundles)
        self.since = since
        marks, params = _in(self.bundles)
        self._bundle_sql = (marks, params)

    # nodes
    def candidates(self) -> tuple[list[tuple[int, str, str, str, int]], int]:
        """Published translations in scope as ``(nid, bundle, langcode, title, changed)``, and
        how many translations in scope are unpublished (for the report)."""
        bundle_marks, bundle_params = self._bundle_sql
        lang_marks, lang_params = _in(self.locales)
        # Only "%s" placeholders and constant identifiers are interpolated, never a value.
        scope = f"type IN ({bundle_marks}) AND langcode IN ({lang_marks})"
        params = [*bundle_params, *lang_params]
        sql = "SELECT nid, type, langcode, title, changed FROM node_field_data"
        sql += f" WHERE status = 1 AND {scope}"
        if self.since is not None:
            sql += " AND changed > %s"
            params.append(int(self.since.timestamp()))
        rows = self.db.select(sql + " ORDER BY nid, langcode", params)
        unpublished = self.db.select(
            f"SELECT COUNT(*) FROM node_field_data WHERE status = 0 AND {scope}",  # noqa: S608
            [*bundle_params, *lang_params],
        )
        return [tuple(r) for r in rows], int(unpublished[0][0])

    def node_default_langs(self) -> dict[int, str]:
        marks, params = self._bundle_sql
        rows = self.db.select(
            "SELECT nid, langcode FROM node_field_data "  # noqa: S608
            f"WHERE default_langcode = 1 AND type IN ({marks})",
            params,
        )
        return {int(nid): lang for nid, lang in rows}

    def anonymous_viewable(self) -> Callable[[int, str], bool]:
        """A predicate ``(nid, langcode) -> bool``: does ``node_access`` give anonymous visitors
        a view grant (realm ``all``, gid 0) on that translation? Drupal's rule: a translation with
        grant rows of its own uses them, else the fallback rows; the nid-0 ``all`` row is the
        default grant of a site with no access module and opens everything."""
        marks, params = self._bundle_sql
        rows = self.db.select(
            "SELECT nid, langcode, fallback, realm, gid, grant_view FROM node_access "  # noqa: S608
            "WHERE nid = 0 OR nid IN "
            f"(SELECT nid FROM node_field_data WHERE type IN ({marks}))",
            params,
        )
        by_nid: dict[int, list[tuple[str, int, str, int, int]]] = defaultdict(list)
        for nid, lang, fallback, realm, gid, view in rows:
            by_nid[int(nid)].append((lang, int(fallback), realm, int(gid), int(view)))
        if any(realm == "all" and gid == 0 and view >= 1 for _, _, realm, gid, view in by_nid[0]):
            return lambda _nid, _lang: True

        def viewable(nid: int, lang: str) -> bool:
            grants = by_nid.get(nid, [])
            own = [g for g in grants if g[0] == lang] or [g for g in grants if g[1] == 1]
            return any(realm == "all" and gid == 0 and view >= 1 for _, _, realm, gid, view in own)

        return viewable

    # paths
    def aliases(self) -> dict[tuple[int, str], str]:
        """``(nid, langcode) -> alias``: Drupal's rule, the highest alias id of the language."""
        rows = self.db.select(
            "SELECT id, path, alias, langcode FROM path_alias WHERE status = 1 AND path LIKE %s",
            ("/node/%",),
        )
        best: dict[tuple[int, str], tuple[int, str]] = {}
        for alias_id, path, alias, lang in rows:
            match = re.fullmatch(r"/node/(\d+)", path or "")
            if not match or not alias or not alias.startswith("/"):
                continue
            key = (int(match.group(1)), lang)
            if key not in best or int(alias_id) > best[key][0]:
                best[key] = (int(alias_id), alias)
        return {key: alias for key, (_, alias) in best.items()}

    # fields
    def _field(
        self, table: str, columns: Sequence[str], where: str, params: Sequence[Any]
    ) -> list[Any]:
        return self.db.select(
            f"SELECT entity_id, langcode, delta, {', '.join(columns)} FROM {table} "  # noqa: S608
            f"WHERE deleted = 0 AND {where}",
            params,
        )

    def node_values(self, field: str, *, ref: bool = False) -> dict[int, ByLang]:
        """Rows of a node field of the bundles in scope: strict per language for text, all
        languages for references (they are structure and often untranslated)."""
        table = f"node__{field}"
        column = f"{field}_target_id" if ref else f"{field}_value"
        marks, params = self._bundle_sql
        where, query_params = f"bundle IN ({marks})", list(params)
        if not ref:
            lang_marks, lang_params = _in(self.locales)
            where += f" AND langcode IN ({lang_marks})"
            query_params += lang_params
        rows = self._field(table, [column], where, query_params)
        return _group(rows)

    def paragraph_meta(self) -> tuple[dict[tuple[int, str], tuple[str, int]], dict[int, str]]:
        """``(id, langcode) -> (type, status)`` and each paragraph's default langcode."""
        rows = self.db.select(
            "SELECT id, langcode, type, status, default_langcode FROM paragraphs_item_field_data",
        )
        meta: dict[tuple[int, str], tuple[str, int]] = {}
        default: dict[int, str] = {}
        for pid, lang, ptype, status, is_default in rows:
            meta[int(pid), lang] = (ptype, int(status))
            if int(is_default) == 1:
                default[int(pid)] = lang
        return meta, default

    def paragraph_values(self, field: str, *, ref: bool = False) -> dict[int, ByLang]:
        column = f"{field}_target_id" if ref else f"{field}_value"
        where, params = "1 = 1", []
        if not ref:
            marks, params = _in(self.locales)
            where = f"langcode IN ({marks})"
        return _group(self._field(f"paragraph__{field}", [column], where, params))

    def paragraph_flags(self) -> set[tuple[int, str]]:
        """Paragraphs the editors marked unpublished (``field_unpublished`` = 1)."""
        rows = self._field("paragraph__field_unpublished", ["field_unpublished_value"], "1 = 1", [])
        return {(int(pid), lang) for pid, lang, _delta, value in rows if int(value) == 1}

    def block_bodies(self) -> dict[tuple[int, str], str]:
        """Body of each published reusable block translation."""
        marks, params = _in(self.locales)
        published = {
            (int(i), lang)
            for i, lang in self.db.select(
                "SELECT id, langcode FROM block_content_field_data "  # noqa: S608
                f"WHERE status = 1 AND langcode IN ({marks})",
                params,
            )
        }
        rows = self._field("block_content__body", ["body_value"], f"langcode IN ({marks})", params)
        return {
            (int(pid), lang): value
            for pid, lang, _delta, value in rows
            if (int(pid), lang) in published and value
        }

    def terms(self) -> dict[tuple[int, str], tuple[str, str]]:
        """``(tid, langcode) -> (vocabulary, name)`` of published terms."""
        rows = self.db.select(
            "SELECT tid, langcode, vid, name FROM taxonomy_term_field_data WHERE status = 1"
        )
        return {(int(tid), lang): (vid, name) for tid, lang, vid, name in rows}


def _group(rows: Sequence[Sequence[Any]]) -> dict[int, ByLang]:
    out: dict[int, ByLang] = defaultdict(lambda: defaultdict(list))
    for entity_id, lang, delta, value in rows:
        out[int(entity_id)][lang].append((int(delta), value))
    for by_lang in out.values():
        for items in by_lang.values():
            items.sort(key=lambda item: item[0])
    return out


def _pick(by_lang: ByLang | None, lang: str, default_lang: str | None) -> list[Any]:
    """Values of ``lang``; for a structural field that is not translated, those of the default
    language of the entity."""
    if not by_lang:
        return []
    items = by_lang.get(lang) or (by_lang.get(default_lang) if default_lang else None) or []
    return [value for _, value in items]


# --- Text ---

_CMS_TOKEN = re.compile(
    r"\[[A-Za-z_-]+:[^\]\s]*\]|\{\{[^{}]*\}\}"
)  # [url:x], [blog-article:1,2], {{x}}


def clean_field_text(value: str | None) -> str:
    """Plain text of one field value: HTML cleaned by the crawler's helper, entities decoded,
    Drupal tokens and template placeholders removed (they are unrendered syntax)."""
    if not value:
        return ""
    text = html_fragment_to_text(value)
    if _CMS_TOKEN.search(text):
        text = _CMS_TOKEN.sub("", text)
        text = "\n".join(" ".join(line.split()) for line in text.split("\n"))
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def _drop_contained(blocks: Sequence[str]) -> list[str]:
    """The non-empty blocks, without one that is repeated or wholly contained in another (the
    summary of a field that the full field also holds). Only for a node's own fields: inside a
    paragraph tree a short block that happens to occur in a longer one is still content."""
    texts = [b.strip() for b in blocks if b and b.strip()]
    return [
        t
        for i, t in enumerate(texts)
        if not any(j != i and t in u and (len(u) > len(t) or j < i) for j, u in enumerate(texts))
    ]


def _blocks_to_body(blocks: Sequence[str], title: str) -> str:
    kept: list[str] = []
    for block in blocks:
        block = block.strip()
        if block and (not kept or kept[-1] != block):
            kept.append(block)
    body = "\n\n".join(kept)
    first, _, rest = body.partition("\n\n")
    if squash(first).casefold() == squash(title).casefold():
        body = rest.strip()  # the title is sent separately
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY].rsplit("\n", 1)[0].rstrip() or body[:MAX_BODY]
    return body


# --- The connector ---


class DrupalDbConnector(SourceConnector):
    """Yields one :class:`~aisearch.models.Document` per published, anonymous-viewable
    translation. All database reads happen up front, in one read-only snapshot, before the
    first document is yielded: a failing read stops the run with nothing sent (a half-read
    site must never complete a generation)."""

    name = "drupal-db"

    def __init__(self, config: DrupalDbConfig, connect: Callable[[], DrupalDatabase]) -> None:
        self.config = config
        self._connect = connect
        self.report = RunReport()

    @classmethod
    def from_settings(cls, settings: Settings) -> DrupalDbConnector:
        raise ConfigError("The Drupal connector is built by the drupal-import command.")

    async def health(self) -> DependencyStatus:
        try:
            await asyncio.to_thread(self._ping)
        except Exception:
            return DependencyStatus(status="down")
        return DependencyStatus(status="up")

    def _ping(self) -> None:
        db = GuardedDatabase(self._connect())
        try:
            db.select("SELECT 1")
        finally:
            db.close()

    def iter_documents(
        self, site: SiteRef, *, since: datetime | None = None
    ) -> AsyncIterator[Document]:
        return self._iterate(site, since)

    async def _iterate(self, site: SiteRef, since: datetime | None) -> AsyncIterator[Document]:
        self.report = RunReport()
        documents = await asyncio.to_thread(self._build, since, site.locales)
        log.info("drupal_read_finished", site=site.slug, **dict(sorted(self.report.counts.items())))
        for document in documents:
            yield document

    def _build(self, since: datetime | None, site_locales: Sequence[str] = ()) -> list[Document]:
        config = self.config
        if not config.is_complete(site_locales):
            self.report.incomplete.append("restricted_to_bundles_or_locales")
        db = GuardedDatabase(self._connect())
        try:
            return self._documents(db, config, since)
        finally:
            db.close()

    def _documents(
        self, db: DrupalDatabase, config: DrupalDbConfig, since: datetime | None
    ) -> list[Document]:
        report = self.report
        content = _Content(db, config, since)
        nodes, unpublished = content.candidates()
        report.counts["skipped_unpublished"] = unpublished
        viewable = content.anonymous_viewable()
        aliases = content.aliases()
        default_langs = content.node_default_langs()
        terms = content.terms()
        node_text = self._node_text_tables(content)
        node_refs = {
            field: content.node_values(field, ref=True)
            for field in sorted({f for b in config.bundles for f in BUNDLE_SPECS[b].paragraphs})
        }
        taxonomy_refs = {f: content.node_values(f, ref=True) for f in TAXONOMY_FIELDS}
        paragraphs = _Paragraphs(content)

        documents: list[Document] = []
        for nid, bundle, lang, title, changed in nodes:
            report.attempted += 1
            if not viewable(nid, lang):
                report.counts["skipped_access"] += 1
                continue
            try:
                document = self._document(
                    config,
                    BUNDLE_SPECS[bundle],
                    (nid, bundle, lang, title, changed),
                    node_text,
                    node_refs,
                    taxonomy_refs,
                    paragraphs,
                    aliases,
                    terms,
                    default_langs.get(nid),
                )
            except ValueError:  # the document failed the contract's own validation
                report.counts["skipped_invalid"] += 1
                log.warning("document_invalid", document_id=f"{nid}:{lang}")
                continue
            except Exception:  # one bad node never stops the run
                report.counts["errors"] += 1
                log.exception("node_failed", document_id=f"{nid}:{lang}")
                continue
            if document is None:
                report.counts["skipped_empty"] += 1
                continue
            report.counts["documents"] += 1
            report.counts[f"documents_{bundle}_{lang}"] += 1
            documents.append(document)
        return documents

    @staticmethod
    def _node_text_tables(content: _Content) -> dict[str, dict[int, ByLang]]:
        fields: set[str] = set()
        for bundle in content.bundles:
            for entry in BUNDLE_SPECS[bundle].text:
                fields.update((entry,) if isinstance(entry, str) else entry)
        return {field: content.node_values(field) for field in sorted(fields)}

    def _document(
        self,
        config: DrupalDbConfig,
        spec: BundleSpec,
        node: tuple[int, str, str, str, int],
        node_text: dict[str, dict[int, ByLang]],
        node_refs: dict[str, dict[int, ByLang]],
        taxonomy_refs: dict[str, dict[int, ByLang]],
        paragraphs: _Paragraphs,
        aliases: dict[tuple[int, str], str],
        terms: dict[tuple[int, str], tuple[str, str]],
        default_lang: str | None,
    ) -> Document | None:
        nid, bundle, lang, raw_title, changed = node
        title = squash(html.unescape(raw_title or ""))[:MAX_TITLE]
        if not title:
            return None
        blocks: list[str] = []
        for entry in spec.text:
            if isinstance(entry, str):
                blocks += [
                    clean_field_text(v) for v in _pick(node_text[entry].get(nid), lang, None)
                ]
            else:  # an address: one line from the parts that exist
                parts = [
                    clean_field_text(v)
                    for field in entry
                    for v in _pick(node_text[field].get(nid), lang, None)
                ]
                blocks.append(", ".join(p for p in parts if p))
        blocks = _drop_contained(blocks)  # a short answer repeated inside the long one
        for field in spec.paragraphs:
            for pid in _pick(node_refs[field].get(nid), lang, default_lang):
                blocks += paragraphs.texts(int(pid), lang)
        body = _blocks_to_body(blocks, title)
        if not body:
            return None
        return Document(
            id=f"{nid}:{lang}",
            url=self._url(config, nid, lang, aliases),
            title=title,
            body=body,
            locale=lang,  # type: ignore[arg-type] - validated against the contract by Document
            type=bundle,
            taxonomy=_taxonomy(nid, lang, default_lang, taxonomy_refs, terms),
            access="public",
            updated_at=datetime.fromtimestamp(int(changed or 0), UTC),
            metadata={"nid": nid, "bundle": bundle},
        )

    @staticmethod
    def _url(
        config: DrupalDbConfig, nid: int, lang: str, aliases: dict[tuple[int, str], str]
    ) -> str:
        """Base URL + ``/{langcode}`` + the alias of the translation (a language-neutral alias if
        it has none of its own), else ``/node/{nid}``."""
        base = config.base_url.rstrip("/")
        alias = aliases.get((nid, lang)) or aliases.get((nid, "und")) or aliases.get((nid, "zxx"))
        path = quote(alias, safe="/%:@!$&'()*+,;=-._~") if alias else f"/node/{nid}"
        url = f"{base}/{lang}{path}"
        return url if len(url) <= 2048 else f"{base}/{lang}/node/{nid}"


def _taxonomy(
    nid: int,
    lang: str,
    default_lang: str | None,
    refs: dict[str, dict[int, ByLang]],
    terms: dict[tuple[int, str], tuple[str, str]],
) -> dict[str, list[str]] | None:
    """Vocabulary id to term names in the translation's language. A term with no name in that
    language is left out (never a name from another language); language-neutral terms
    (``zxx``, ``und``) count for every language."""
    out: dict[str, list[str]] = {}
    for by_node in refs.values():
        for tid in _pick(by_node.get(nid), lang, default_lang):
            hit = next(
                (
                    terms[(int(tid), code)]
                    for code in (lang, "zxx", "und")
                    if (int(tid), code) in terms
                ),
                None,
            )
            if hit is None:
                continue
            vocabulary, name = hit
            name = squash(name)
            names = out.setdefault(vocabulary, [])
            if 1 <= len(name) <= 200 and name not in names and len(names) < 50:
                names.append(name)
    out = {v: names for v, names in out.items() if names and re.fullmatch(r"[a-z0-9_-]{1,64}", v)}
    return dict(list(out.items())[:20]) or None


class _Paragraphs:
    """The paragraph tree, read once and walked per node in a fixed reading order."""

    def __init__(self, content: _Content) -> None:
        self.meta, self.default_lang = content.paragraph_meta()
        self.hidden = content.paragraph_flags()
        self.text = {f: content.paragraph_values(f) for f in PARAGRAPH_TEXT_FIELDS}
        self.children = {f: content.paragraph_values(f, ref=True) for f in PARAGRAPH_CHILD_FIELDS}
        self.blocks = content.paragraph_values(PARAGRAPH_BLOCK_FIELD, ref=True)
        self.block_body = content.block_bodies()
        self._memo: dict[tuple[int, str], list[str]] = {}

    def texts(
        self, pid: int, lang: str, depth: int = 0, trail: frozenset[int] = frozenset()
    ) -> list[str]:
        key = (pid, lang)
        if depth == 0 and key in self._memo:
            return self._memo[key]
        info = self.meta.get(key)
        if (
            info is None
            or info[1] != 1  # this translation of the paragraph is unpublished
            or info[0] not in PARAGRAPH_TYPES
            or key in self.hidden
            or pid in trail  # a cycle
            or depth > _MAX_PARAGRAPH_DEPTH
        ):
            return []
        out: list[str] = []
        for field in PARAGRAPH_TEXT_FIELDS:
            out += [clean_field_text(v) for v in _pick(self.text[field].get(pid), lang, None)]
        default = self.default_lang.get(pid)
        for field in PARAGRAPH_CHILD_FIELDS:
            for child in _pick(self.children[field].get(pid), lang, default):
                out += self.texts(int(child), lang, depth + 1, trail | {pid})
        for block in _pick(self.blocks.get(pid), lang, default):
            out.append(clean_field_text(self.block_body.get((int(block), lang))))
        out = [text for text in out if text]
        if depth == 0:
            self._memo[key] = out
        return out
