"""The read-only Drupal database connector, against a Drupal-shaped SQLite database in memory.

SQLite stands in for MariaDB: the connector only sends portable ``SELECT`` statements with ``%s``
placeholders, which the fake rewrites. What is checked is behaviour a wrong mapping would break:
which translations are sent (per-translation status, node access), paragraph text in reading
order without leaking another language, URLs, taxonomy labels, the read-only guard, and what the
push does with the result.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from aisearch.cli import app as cli_app
from aisearch.connectors.drupal_db import (
    BUNDLE_SPECS,
    DEFAULT_BUNDLES,
    PARAGRAPH_BLOCK_FIELD,
    PARAGRAPH_CHILD_FIELDS,
    PARAGRAPH_TEXT_FIELDS,
    TAXONOMY_FIELDS,
    DbSettings,
    DrupalDbConfig,
    DrupalDbConnector,
    GuardedDatabase,
    ReadOnlyViolation,
    check_select_sql,
    clean_field_text,
)
from aisearch.connectors.push import CoreClient, run_crawl
from aisearch.errors import ConfigError
from aisearch.models import Document, SiteRef

BASE = "https://www.example.test"
SITE = SiteRef(tenant_id="t", slug="via", index_alias="", locales=("fr", "en"))


class FakeDrupal:
    """A DrupalDatabase over SQLite; ``statements`` records everything that was sent."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.statements: list[str] = []
        self.closed = False
        c = self.conn
        c.execute(
            "CREATE TABLE node_field_data (nid INT, type TEXT, langcode TEXT, status INT,"
            " title TEXT, changed INT, default_langcode INT)"
        )
        c.execute(
            "CREATE TABLE node_access (nid INT, langcode TEXT, fallback INT, gid INT,"
            " realm TEXT, grant_view INT)"
        )
        c.execute(
            "CREATE TABLE path_alias (id INT, path TEXT, alias TEXT, langcode TEXT, status INT)"
        )
        c.execute(
            "CREATE TABLE taxonomy_term_field_data (tid INT, langcode TEXT, vid TEXT, name TEXT,"
            " status INT)"
        )
        c.execute(
            "CREATE TABLE paragraphs_item_field_data (id INT, langcode TEXT, type TEXT,"
            " status INT, default_langcode INT)"
        )
        c.execute("CREATE TABLE block_content_field_data (id INT, langcode TEXT, status INT)")
        node_text = {f for s in BUNDLE_SPECS.values() for e in s.text for f in _flat(e)}
        node_refs = {f for s in BUNDLE_SPECS.values() for f in s.paragraphs} | set(TAXONOMY_FIELDS)
        for field in node_text:
            self._field_table(f"node__{field}", f"{field}_value")
        for field in node_refs:
            self._field_table(f"node__{field}", f"{field}_target_id")
        for field in PARAGRAPH_TEXT_FIELDS:
            self._field_table(f"paragraph__{field}", f"{field}_value")
        for field in (*PARAGRAPH_CHILD_FIELDS, PARAGRAPH_BLOCK_FIELD):
            self._field_table(f"paragraph__{field}", f"{field}_target_id")
        self._field_table("paragraph__field_unpublished", "field_unpublished_value")
        self._field_table("block_content__body", "body_value")

    def _field_table(self, table: str, column: str) -> None:
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (bundle TEXT, deleted INT, entity_id INT,"
            f" langcode TEXT, delta INT, {column})"
        )

    # DrupalDatabase
    def select(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        self.statements.append(sql)
        return self.conn.execute(sql.replace("%s", "?"), tuple(params)).fetchall()

    def close(self) -> None:
        self.closed = True

    # test data
    def node(
        self,
        nid: int,
        bundle: str = "page",
        title: str = "A page",
        *,
        fr: bool | None = True,
        en: bool | None = True,
        default: str = "fr",
        changed: int = 1_700_000_000,
        open_access: bool = True,
    ) -> None:
        """``fr`` / ``en``: True published, False unpublished, None no such translation."""
        for lang, status in (("fr", fr), ("en", en)):
            if status is None:
                continue
            self.conn.execute(
                "INSERT INTO node_field_data VALUES (?,?,?,?,?,?,?)",
                (nid, bundle, lang, int(status), f"{title} {lang}", changed, int(lang == default)),
            )
            if open_access:
                self.grant(nid, lang, fallback=int(lang == default))

    def grant(self, nid: int, lang: str, *, realm: str = "all", gid: int = 0, fallback: int = 0):
        self.conn.execute(
            "INSERT INTO node_access VALUES (?,?,?,?,?,1)", (nid, lang, fallback, gid, realm)
        )

    def _bundle_of(self, nid: int) -> str:
        return self.conn.execute(
            "SELECT type FROM node_field_data WHERE nid = ?", (nid,)
        ).fetchone()[0]

    def text(self, field: str, nid: int, lang: str, value: str, delta: int = 0) -> None:
        self.conn.execute(
            f"INSERT INTO node__{field} VALUES (?, 0, ?, ?, ?, ?)",  # noqa: S608
            (self._bundle_of(nid), nid, lang, delta, value),
        )

    def ref(self, table: str, entity: int, lang: str, target: int, delta: int = 0) -> None:
        bundle = self._bundle_of(entity) if table.startswith("node__") else "x"
        self.conn.execute(
            f"INSERT INTO {table} VALUES (?, 0, ?, ?, ?, ?)",  # noqa: S608
            (bundle, entity, lang, delta, target),
        )

    def paragraph(
        self, pid: int, ptype: str, *langs: str, status: int = 1, default: str = "fr"
    ) -> None:
        for lang in langs:
            self.conn.execute(
                "INSERT INTO paragraphs_item_field_data VALUES (?,?,?,?,?)",
                (pid, lang, ptype, status, int(lang == default)),
            )

    def ptext(self, field: str, pid: int, lang: str, value: str) -> None:
        self.conn.execute(
            f"INSERT INTO paragraph__{field} VALUES ('x', 0, ?, ?, 0, ?)",  # noqa: S608
            (pid, lang, value),
        )

    def alias(self, alias_id: int, nid: int, alias: str, lang: str) -> None:
        self.conn.execute(
            "INSERT INTO path_alias VALUES (?,?,?,?,1)", (alias_id, f"/node/{nid}", alias, lang)
        )

    def term(self, tid: int, vid: str, lang: str, name: str) -> None:
        self.conn.execute(
            "INSERT INTO taxonomy_term_field_data VALUES (?,?,?,?,1)", (tid, lang, vid, name)
        )


def _flat(entry: str | tuple[str, ...]) -> tuple[str, ...]:
    return (entry,) if isinstance(entry, str) else entry


async def read(
    db: FakeDrupal, *, bundles: Sequence[str] = ("page", "faq"), since: datetime | None = None
) -> tuple[dict[str, Document], DrupalDbConnector]:
    connector = DrupalDbConnector(DrupalDbConfig(BASE, tuple(bundles)), connect=lambda: db)
    documents = [d async for d in connector.iter_documents(SITE, since=since)]
    return {d.id: d for d in documents}, connector


# --- Which translations are sent ---


async def test_status_is_per_translation():
    db = FakeDrupal()
    db.node(1, en=False)  # French published, English translation unpublished
    db.node(2, fr=False, en=True, default="en")
    db.node(3, en=None)  # never translated
    for nid in (1, 2, 3):
        for lang in ("fr", "en"):
            db.text("body", nid, lang, f"<p>Text of {nid} {lang}</p>")
    documents, connector = await read(db)
    assert sorted(documents) == ["1:fr", "2:en", "3:fr"]
    assert connector.report.counts["skipped_unpublished"] == 2
    assert documents["1:fr"].locale == "fr"
    assert documents["2:en"].access == "public"


async def test_a_translation_without_anonymous_view_grant_is_not_sent():
    db = FakeDrupal()
    db.node(1, open_access=False)  # published, but grants only for some other realm
    db.grant(1, "fr", realm="view_unpublished_content", gid=1, fallback=1)
    db.grant(1, "en", realm="view_unpublished_content", gid=1)
    db.node(2, open_access=False)  # no grant rows at all
    # fr has grant rows of its own that lack "all": the en fallback "all" must not rescue it
    db.node(3, default="en", open_access=False)
    db.grant(3, "en", fallback=1)
    db.grant(3, "fr", realm="view_unpublished_author", gid=7)
    db.node(4)  # the normal case
    for nid in (1, 2, 3, 4):
        for lang in ("fr", "en"):
            db.text("body", nid, lang, "<p>Some text</p>")
    documents, connector = await read(db)
    assert sorted(documents) == ["3:en", "4:en", "4:fr"]
    assert connector.report.counts["skipped_access"] == 5


async def test_grant_with_view_zero_or_for_another_gid_is_no_access():
    db = FakeDrupal()
    db.node(1, open_access=False)
    db.conn.execute("INSERT INTO node_access VALUES (1, 'fr', 1, 0, 'all', 0)")  # view = 0
    db.conn.execute("INSERT INTO node_access VALUES (1, 'en', 0, 5, 'all', 1)")  # gid 5
    for lang in ("fr", "en"):
        db.text("body", 1, lang, "<p>Some text</p>")
    documents, _ = await read(db)
    assert documents == {}


async def test_the_default_grant_of_a_site_without_access_modules_opens_everything():
    db = FakeDrupal()
    db.node(1, open_access=False)
    db.conn.execute("INSERT INTO node_access VALUES (0, 'en', 0, 0, 'all', 1)")
    db.text("body", 1, "fr", "<p>Some text</p>")
    documents, _ = await read(db)
    assert list(documents) == ["1:fr"]


async def test_untranslated_text_is_never_borrowed_from_another_language():
    db = FakeDrupal()
    db.node(1)
    db.text("body", 1, "fr", "<p>Texte seulement</p>")  # no English body at all
    documents, connector = await read(db)
    assert list(documents) == ["1:fr"]
    assert connector.report.counts["skipped_empty"] == 1


async def test_since_only_returns_changed_translations():
    db = FakeDrupal()
    db.node(1, changed=1_000)
    db.node(2, changed=2_000_000_000)
    for nid in (1, 2):
        db.text("body", nid, "fr", "<p>Some text</p>")
    since = datetime.fromtimestamp(1_700_000_000, UTC)
    documents, _ = await read(db, since=since)
    assert list(documents) == ["2:fr"]
    assert documents["2:fr"].updated_at == datetime.fromtimestamp(2_000_000_000, UTC)


# --- Text ---


async def test_paragraph_text_follows_the_reading_order_and_nests():
    db = FakeDrupal()
    db.node(1, "page_paragraph", "Landing", en=None)
    # node references in delta order: 30, 10, 20
    for delta, pid in enumerate((30, 10, 20)):
        db.ref("node__field_paragraph", 1, "fr", pid, delta)
    db.paragraph(30, "ckeditor", "fr")
    db.ptext("field_content", 30, "fr", "<p>Delta zero block</p>")
    db.paragraph(10, "content_wrapper", "fr")
    db.ref("paragraph__field_inside_content", 10, "fr", 11, 0)
    db.ref("paragraph__field_inside_content", 10, "fr", 12, 1)
    db.paragraph(11, "ckeditor", "fr")
    db.ptext(
        "field_content",
        11,
        "fr",
        "<h2>Heading</h2><p>First paragraph</p><ul><li>One</li><li>Two</li></ul>",
    )
    db.paragraph(12, "accordion", "fr")
    db.ptext("field_accordion_title", 12, "fr", "Accordion question")
    db.ref("paragraph__field_accordion_body", 12, "fr", 13)
    db.paragraph(13, "ckeditor", "fr")
    db.ptext("field_content", 13, "fr", "<p>Accordion answer</p>")
    db.paragraph(20, "card", "fr")
    db.ptext("field_title", 20, "fr", "Card title")
    db.ptext("field_content", 20, "fr", "<p>Card text</p>")
    documents, _ = await read(db, bundles=("page_paragraph",))
    body = documents["1:fr"].body
    order = [
        "Delta zero block",  # paragraph 30 is first in the node's field, whatever its id
        "Heading",
        "First paragraph",
        "- One",
        "- Two",
        "Accordion question",
        "Accordion answer",
        "Card title",
        "Card text",
    ]
    positions = [body.index(part) for part in order]
    assert positions == sorted(positions)
    # a heading on its own line, blocks separated by a blank line
    assert "Heading\n\nFirst paragraph\n\n- One\n- Two" in body


async def test_paragraphs_that_must_not_appear_stay_out():
    db = FakeDrupal()
    db.node(1, "page_paragraph", "Landing", en=None)
    for delta, pid in enumerate((1, 2, 3, 4, 5, 6)):
        db.ref("node__field_paragraph", 1, "fr", pid, delta)
    db.paragraph(1, "ckeditor", "fr")
    db.ptext("field_content", 1, "fr", "<p>Visible text</p>")
    db.paragraph(2, "ckeditor", "fr", status=0)  # translation unpublished
    db.ptext("field_content", 2, "fr", "<p>Unpublished paragraph</p>")
    db.paragraph(3, "ckeditor", "fr")  # hidden by the editors' flag
    db.ptext("field_content", 3, "fr", "<p>Flagged paragraph</p>")
    db.conn.execute("INSERT INTO paragraph__field_unpublished VALUES ('x', 0, 3, 'fr', 0, 1)")
    db.paragraph(4, "hero_carousel_tile", "fr")  # a type that is not read
    db.ptext("field_description", 4, "fr", "Promotional tile")
    db.paragraph(5, "content_wrapper", "fr")  # container of an unread type: children go too
    db.ref("paragraph__field_inside_content", 5, "fr", 7)
    db.paragraph(7, "crowdriff", "fr")
    db.ptext("field_title", 7, "fr", "Social feed")
    db.paragraph(6, "ckeditor", "fr")  # cycle-free but deleted field rows are ignored
    db.conn.execute(
        "INSERT INTO paragraph__field_content VALUES ('x', 1, 6, 'fr', 0, '<p>Deleted value</p>')"
    )
    documents, _ = await read(db, bundles=("page_paragraph",))
    assert documents["1:fr"].body == "Visible text"


async def test_a_paragraph_keeps_each_languages_own_text():
    db = FakeDrupal()
    db.node(1, "page_paragraph", "Landing")
    # paragraph references are not translated: only the default language holds them
    db.ref("node__field_paragraph", 1, "fr", 10)
    db.paragraph(10, "ckeditor", "fr", "en")
    db.ptext("field_content", 10, "fr", "<p>Contenu francais</p>")
    db.ptext("field_content", 10, "en", "<p>English content</p>")
    db.paragraph(11, "ckeditor", "fr")  # no English translation of this paragraph
    db.ptext("field_content", 11, "fr", "<p>Seulement en francais</p>")
    db.ref("node__field_paragraph", 1, "fr", 11, 1)
    documents, _ = await read(db, bundles=("page_paragraph",))
    assert documents["1:fr"].body == "Contenu francais\n\nSeulement en francais"
    assert documents["1:en"].body == "English content"


async def test_a_paragraph_cycle_does_not_loop():
    db = FakeDrupal()
    db.node(1, "page_paragraph", "Landing", en=None)
    db.ref("node__field_paragraph", 1, "fr", 1)
    db.paragraph(1, "content_wrapper", "fr")
    db.ptext("field_title", 1, "fr", "Wrapper")
    db.ref("paragraph__field_inside_content", 1, "fr", 2)
    db.paragraph(2, "content_wrapper", "fr")
    db.ptext("field_title", 2, "fr", "Inner")
    db.ref("paragraph__field_inside_content", 2, "fr", 1)  # points back
    documents, _ = await read(db, bundles=("page_paragraph",))
    assert documents["1:fr"].body == "Wrapper\n\nInner"


async def test_reusable_blocks_contribute_their_published_body():
    db = FakeDrupal()
    db.node(1, "page_paragraph", "Landing", en=None)
    db.ref("node__field_paragraph", 1, "fr", 1)
    db.paragraph(1, "content_wrapper", "fr")
    db.ref("paragraph__field_inside_content", 1, "fr", 2)
    db.ref("paragraph__field_inside_content", 1, "fr", 3, 1)
    for pid, block in ((2, 50), (3, 51)):
        db.paragraph(pid, "block", "fr")
        db.ref("paragraph__field_block", pid, "fr", block)
    db.conn.execute("INSERT INTO block_content_field_data VALUES (50, 'fr', 1)")
    db.conn.execute("INSERT INTO block_content_field_data VALUES (51, 'fr', 0)")  # unpublished
    db.conn.execute(
        "INSERT INTO block_content__body VALUES ('x', 0, 50, 'fr', 0, '<p>Block text</p>')"
    )
    db.conn.execute(
        "INSERT INTO block_content__body VALUES ('x', 0, 51, 'fr', 0, '<p>Hidden block</p>')"
    )
    documents, _ = await read(db, bundles=("page_paragraph",))
    assert documents["1:fr"].body == "Block text"


async def test_a_summary_repeated_in_the_full_answer_is_not_sent_twice():
    db = FakeDrupal()
    db.node(1, "faq", "Is there wifi?", en=None)
    db.text("field_answer_short", 1, "fr", "<p>Yes, on most trains.</p>")
    db.text("field_answer_long", 1, "fr", "<p>Yes, on most trains.</p><p>Speed varies.</p>")
    documents, _ = await read(db)
    assert documents["1:fr"].body == "Yes, on most trains.\n\nSpeed varies."


async def test_the_title_is_not_repeated_in_the_body_and_an_empty_body_is_skipped():
    db = FakeDrupal()
    db.node(1, title="Same", en=None)
    db.text("body", 1, "fr", "<h1>Same fr</h1><p>Real text</p>")
    db.node(2, en=None)
    db.text("body", 2, "fr", "<p> </p><script>var x = 1;</script>")
    documents, connector = await read(db)
    assert documents["1:fr"].body == "Real text"
    assert "2:fr" not in documents
    assert connector.report.counts["skipped_empty"] == 1


def test_clean_field_text_removes_markup_and_unrendered_cms_syntax():
    value = (
        '<style>p{}</style><p>Book at <a href="[url:reservia]">our site</a> &amp; save.</p>'
        "<p>[blog-article:1,2:false]</p><div hidden>secret</div>{{field}}<p>End</p>"
    )
    assert clean_field_text(value) == "Book at our site & save.\n\nEnd"
    assert clean_field_text(None) == ""
    assert clean_field_text("   ") == ""


async def test_the_station_address_is_one_line():
    db = FakeDrupal()
    db.node(1, "station_content", "Ottawa station", en=None)
    for field, value in (
        ("field_street", "200 Example Road"),
        ("field_town", "Ottawa"),
        ("field_province", "ON"),
        ("field_postal_code", "A1A 1A1"),
    ):
        db.text(field, 1, "fr", value)
    db.text("field_accessibility", 1, "fr", "<p>Step-free access.</p>")
    documents, _ = await read(db, bundles=("station_content",))
    assert documents["1:fr"].body == "200 Example Road, Ottawa, ON, A1A 1A1\n\nStep-free access."


# --- URLs ---


async def test_urls_are_base_plus_language_prefix_plus_alias():
    db = FakeDrupal()
    db.node(1)
    db.node(2)
    db.node(3)
    for nid in (1, 2, 3):
        for lang in ("fr", "en"):
            db.text("body", nid, lang, "<p>Some text</p>")
    db.alias(1, 1, "/offres/billets", "fr")
    db.alias(2, 1, "/offers/tickets", "en")
    db.alias(3, 2, "/old-alias", "fr")
    db.alias(4, 2, "/new alias/é", "fr")  # the highest id wins; unsafe characters are encoded
    db.alias(5, 2, "/shared", "und")  # a language-neutral alias serves the English one
    documents, _ = await read(db)
    assert documents["1:fr"].url == f"{BASE}/fr/offres/billets"
    assert documents["1:en"].url == f"{BASE}/en/offers/tickets"
    assert documents["2:fr"].url == f"{BASE}/fr/new%20alias/%C3%A9"
    assert documents["2:en"].url == f"{BASE}/en/shared"
    assert documents["3:fr"].url == f"{BASE}/fr/node/3"  # no alias at all


async def test_base_url_may_end_with_a_slash():
    db = FakeDrupal()
    db.node(1, en=None)
    db.text("body", 1, "fr", "<p>Some text</p>")
    connector = DrupalDbConnector(
        DrupalDbConfig(BASE + "/", ("page",)),
        connect=lambda: db,
    )
    [document] = [d async for d in connector.iter_documents(SITE)]
    assert document.url == f"{BASE}/fr/node/1"


# --- Metadata and taxonomy ---


async def test_taxonomy_labels_are_in_the_translations_language():
    db = FakeDrupal()
    db.node(1)
    for lang in ("fr", "en"):
        db.text("body", 1, lang, "<p>Some text</p>")
    # the node's term references are not translated: only the default language holds them
    for delta, tid in enumerate((10, 11, 12)):
        db.ref("node__field_categories_research", 1, "fr", tid, delta)
    db.term(10, "categories", "fr", "Avant le voyage")
    db.term(10, "categories", "en", "Before your trip")
    db.term(11, "routes", "zxx", "Ottawa-Toronto")  # language-neutral
    db.term(12, "categories", "fr", "Seulement en francais")  # no English name
    documents, _ = await read(db)
    assert documents["1:fr"].taxonomy == {
        "categories": ["Avant le voyage", "Seulement en francais"],
        "routes": ["Ottawa-Toronto"],
    }
    assert documents["1:en"].taxonomy == {
        "categories": ["Before your trip"],
        "routes": ["Ottawa-Toronto"],
    }


async def test_metadata_is_minimal_and_the_document_is_valid():
    db = FakeDrupal()
    db.node(7, "faq", "Question?", en=None, changed=1_700_000_000)
    db.text("field_answer_short", 7, "fr", "<p>Answer.</p>")
    documents, _ = await read(db)
    document = documents["7:fr"]
    assert document.type == "faq"
    assert document.metadata == {"nid": 7, "bundle": "faq"}
    assert document.taxonomy is None
    assert document.updated_at == datetime.fromtimestamp(1_700_000_000, UTC)
    Document.model_validate(document.model_dump(mode="json"))


# --- The read-only boundary ---


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT nid FROM node_field_data WHERE status = 1",
        "SELECT a.nid FROM node_access a JOIN node_field_data d ON d.nid = a.nid",
        "SELECT entity_id FROM node__field_paragraph WHERE bundle IN (%s, %s)",
        "SELECT id FROM paragraphs_item_field_data",
        "SELECT 1",
    ],
)
def test_the_guard_accepts_content_selects(sql: str):
    check_select_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE node_field_data SET status = 0",
        "DELETE FROM node_field_data",
        "INSERT INTO path_alias VALUES (1)",
        "DROP TABLE node_field_data",
        "SET SESSION TRANSACTION READ WRITE",
        "SELECT nid FROM node_field_data; DROP TABLE users_field_data",
        "SELECT nid FROM node_field_data -- comment",
        "SELECT /* x */ nid FROM node_field_data",
        "SELECT name, pass FROM users_field_data",
        "SELECT * FROM sessions",
        "SELECT * FROM webform_submission",
        "SELECT * FROM watchdog",
        "SELECT * FROM cache_default",
        "SELECT * FROM key_value",
        "SELECT * FROM config",
        "SELECT * FROM node_field_data n JOIN users_field_data u ON u.uid = n.uid",
        "SELECT * FROM node_field_data WHERE nid IN (SELECT uid FROM users)",
        "SELECT * FROM node__body_x_ ; ",
        "SELECT nid FROM node_field_data INTO OUTFILE '/tmp/x'",
        "SELECT nid FROM node_field_data FOR UPDATE",
        "SELECT SLEEP(10)",
        "SELECT n.nid, u.pass FROM node_field_data, users_field_data u",
        "SELECT n.nid FROM node_field_data n, users_field_data u WHERE u.uid = n.uid",
    ],
)
def test_the_guard_refuses_everything_else(sql: str):
    with pytest.raises(ReadOnlyViolation):
        check_select_sql(sql)


def test_a_guarded_database_never_reaches_the_inner_one_with_a_bad_statement():
    inner = FakeDrupal()
    guarded = GuardedDatabase(inner)
    with pytest.raises(ReadOnlyViolation):
        guarded.select("DELETE FROM node_field_data")
    assert inner.statements == []
    assert guarded.select("SELECT COUNT(*) FROM node_field_data") == [(0,)]


async def test_every_statement_a_real_run_sends_is_a_content_select():
    db = FakeDrupal()
    db.node(1)
    db.text("body", 1, "fr", "<p>Some text</p>")
    _, _ = await read(db, bundles=DEFAULT_BUNDLES)
    assert db.statements
    for sql in db.statements:
        check_select_sql(sql)  # the guard already ran them; this documents the contract
    assert db.closed


def test_db_settings_never_hold_a_password_in_the_url_or_show_it():
    settings = DbSettings.from_url("mysql://user@127.0.0.1:49160/dbname", "hunter2")
    assert (settings.host, settings.port, settings.user, settings.database) == (
        "127.0.0.1",
        49160,
        "user",
        "dbname",
    )
    assert "hunter2" not in repr(settings)
    with pytest.raises(ConfigError, match="password out"):
        DbSettings.from_url("mysql://user:hunter2@host/db", "x")
    with pytest.raises(ConfigError, match="No database password"):
        DbSettings.from_url("mysql://user@host/db", "")
    with pytest.raises(ConfigError):
        DbSettings.from_url("postgres://user@host/db", "x")
    with pytest.raises(ConfigError):
        DbSettings.from_url("mysql://user@host", "x")


def test_the_config_rejects_unknown_bundles_and_bad_base_urls():
    with pytest.raises(ConfigError, match="No field mapping"):
        DrupalDbConfig(BASE, ("user",))
    with pytest.raises(ConfigError, match="absolute"):
        DrupalDbConfig("www.example.test")


def test_optional_bundles_are_mapped_but_not_default_and_extras_do_not_block_completion():
    assert {"text", "webform"}.isdisjoint(DEFAULT_BUNDLES)
    assert DrupalDbConfig(BASE, (*DEFAULT_BUNDLES, "text")).is_complete()
    assert not DrupalDbConfig(BASE, ("faq",)).is_complete()
    assert not DrupalDbConfig(BASE, DEFAULT_BUNDLES, ("fr",)).is_complete()
    assert DrupalDbConfig(BASE, DEFAULT_BUNDLES, ("fr",)).is_complete(("fr",))  # a French-only site


async def test_health_reports_down_instead_of_raising():
    def boom():
        raise OSError("unreachable")

    connector = DrupalDbConnector(DrupalDbConfig(BASE), connect=boom)
    assert (await connector.health()).status == "down"
    up = DrupalDbConnector(DrupalDbConfig(BASE), connect=lambda: FakeDrupal())
    assert (await up.health()).status == "up"


# --- The push ---


class StubCore:
    """The two core calls a push makes, over httpx's mock transport."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/documents:bulk":
            body = json.loads(request.content)
            for raw in body["documents"]:
                Document.model_validate(raw)  # the real contract
            self.calls.append(("bulk", body["generation"]))
            return httpx.Response(200, json={"accepted": len(body["documents"]), "rejected": []})
        self.calls.append(("complete", request.url.path))
        return httpx.Response(200, json={"deleted": 0})

    def client(self) -> CoreClient:
        transport = httpx.MockTransport(self.handler)
        return CoreClient(
            "http://127.0.0.1:8000", "key", client=httpx.AsyncClient(transport=transport)
        )


def populated() -> FakeDrupal:
    db = FakeDrupal()
    db.node(1)
    db.node(2, "faq")
    db.text("body", 1, "fr", "<p>Page</p>")
    db.text("field_answer_short", 2, "fr", "<p>Answer</p>")
    return db


def full_connector(db: FakeDrupal, bundles: Sequence[str] = DEFAULT_BUNDLES) -> DrupalDbConnector:
    return DrupalDbConnector(
        DrupalDbConfig(BASE, tuple(bundles)),
        connect=lambda: db,
    )


async def test_a_full_import_completes_its_generation():
    core = StubCore()
    summary = await run_crawl(
        full_connector(populated()), SITE, core=core.client(), generation="g1"
    )
    assert summary.completed and summary.documents == 2
    assert core.calls == [("bulk", "g1"), ("complete", "/v1/reindex/g1:complete")]


async def test_a_subset_of_bundles_never_completes_and_so_never_deletes():
    core = StubCore()
    summary = await run_crawl(
        full_connector(populated(), ("faq",)), SITE, core=core.client(), generation="g1"
    )
    assert summary.documents == 1
    assert not summary.completed
    assert "restricted_to_bundles_or_locales" in summary.not_completed
    assert [kind for kind, _ in core.calls] == ["bulk"]


async def test_an_incremental_import_never_completes():
    core = StubCore()
    summary = await run_crawl(
        full_connector(populated()),
        SITE,
        core=core.client(),
        generation="inc-1",
        since=datetime(2020, 1, 1, tzinfo=UTC),
    )
    assert summary.documents == 2 and not summary.completed
    assert [kind for kind, _ in core.calls] == ["bulk"]


async def test_dry_run_writes_jsonl_and_pushes_nothing(tmp_path: Path):
    out = tmp_path / "docs.jsonl"
    summary = await run_crawl(
        full_connector(populated()), SITE, core=None, generation="g1", dry_run_path=out
    )
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert sorted(r["id"] for r in rows) == ["1:fr", "2:fr"]
    assert all(r["access"] == "public" for r in rows)
    assert summary.not_completed == ["dry run"]


async def test_a_read_that_fails_stops_the_run_with_nothing_sent():
    db = populated()
    db.conn.execute("DROP TABLE paragraph__field_content")  # a failing read, mid-way
    core = StubCore()
    with pytest.raises(sqlite3.OperationalError):
        await run_crawl(full_connector(db), SITE, core=core.client(), generation="g1")
    assert core.calls == []  # nothing was sent, so nothing can complete
    assert db.closed


# --- The command ---

DB_URL = "mysql://reader@127.0.0.1:49160/content"


def run_import(*args: str, env: dict[str, str]):
    base = ["drupal-import", "--site", "via", "--base-url", BASE, "--db-url", DB_URL]
    return CliRunner().invoke(cli_app, [*base, *args], env=env)


def test_cli_needs_the_database_password_from_the_environment(monkeypatch: pytest.MonkeyPatch):
    opened: list[object] = []
    monkeypatch.setattr(
        "aisearch.connectors.drupal_db.PyMySqlDatabase", lambda settings: opened.append(settings)
    )
    result = run_import("--dry-run", "x.jsonl", env={"DRUPAL_DB_PASSWORD": ""})
    assert result.exit_code == 2
    assert "DRUPAL_DB_PASSWORD" in result.output or "No database password" in result.output
    assert opened == []  # it never connected


def test_cli_refuses_a_password_in_the_url_and_does_not_echo_it():
    result = CliRunner().invoke(
        cli_app,
        [
            "drupal-import",
            "--site",
            "via",
            "--base-url",
            BASE,
            "--db-url",
            "mysql://reader:hunter2@127.0.0.1/content",
            "--dry-run",
            "x.jsonl",
        ],
        env={"DRUPAL_DB_PASSWORD": "from-env"},
    )
    assert result.exit_code == 2
    assert "hunter2" not in result.output and "from-env" not in result.output


def test_cli_dry_run_writes_jsonl_and_needs_no_site_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    db = populated()
    seen: list[DbSettings] = []

    def connect(settings: DbSettings) -> FakeDrupal:
        seen.append(settings)
        return db

    monkeypatch.setattr("aisearch.connectors.drupal_db.PyMySqlDatabase", connect)
    out = tmp_path / "docs.jsonl"
    result = run_import(
        "--dry-run", str(out), env={"DRUPAL_DB_PASSWORD": "secret-pw", "AISEARCH_SITE_KEY": ""}
    )
    assert result.exit_code == 0, result.output
    assert "secret-pw" not in result.output
    assert sorted(json.loads(line)["id"] for line in out.read_text("utf-8").splitlines()) == [
        "1:fr",
        "2:fr",
    ]
    assert (seen[0].user, seen[0].database, seen[0].password) == ("reader", "content", "secret-pw")


def test_cli_rejects_an_unmapped_bundle():
    result = run_import("--bundle", "user", "--dry-run", "x.jsonl", env={"DRUPAL_DB_PASSWORD": "x"})
    assert result.exit_code == 2
    assert "No field mapping" in result.output
