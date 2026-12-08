"""The sitemap crawler against a local fixture site and a fake core (no real website is touched).

The fixture site has a sitemap index (one child gzipped), FR and EN pages with navigation and
footer noise, a robots.txt that disallows one path, two noindex pages (meta and header), a
redirect to another host, a redirect inside the host, a page that answers 503 once, a PDF and a
page in German.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aisearch.cli import app as cli_app
from aisearch.config import Settings
from aisearch.connectors.fetch import FetchConfig, Fetcher
from aisearch.connectors.push import CoreClient, CoreError, run_crawl
from aisearch.connectors.robots import RobotsRules, x_robots_blocks
from aisearch.connectors.sitemap import CrawlConfig, SitemapConnector, parse_sitemap
from aisearch.extract.html import ExtractConfig, PageSkipped, TypeRule, extract_document
from aisearch.extract.urls import entity_id_for
from aisearch.models import Document, SiteRef
from tests.fixture_server import LocalServer, Reply, Request

FIXTURES = Path(__file__).parent / "fixtures" / "site"
SITE = SiteRef(tenant_id="t1", slug="demo", index_alias="aisearch-demo", locales=("fr", "en"))
KEY = "aisk_testsecretkey"


def page(lang: str, title: str, content: str, head: str = "") -> str:
    """A small page with the usual noise around the content."""
    return f"""<!DOCTYPE html><html lang="{lang}"><head><title>{title} | Demo</title>{head}</head>
<body><header><nav><a href="/">Home</a></nav></header>
<main><h1>{title}</h1>{content}</main>
<footer><p>Copyright Demo</p></footer></body></html>"""


def build_site(server: LocalServer) -> None:
    base = server.base_url
    flaky = {"calls": 0}

    def sitemap(entries: list[tuple[str, str | None]], index: bool = False) -> bytes:
        tag, outer = ("sitemap", "sitemapindex") if index else ("url", "urlset")
        items = "".join(
            f"<{tag}><loc>{loc}</loc>" + (f"<lastmod>{mod}</lastmod>" if mod else "") + f"</{tag}>"
            for loc, mod in entries
        )
        ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
        return f'<?xml version="1.0"?><{outer} xmlns="{ns}">{items}</{outer}>'.encode()

    pages_urlset = sitemap(
        [
            (f"{base}/fr/billets/changer", "2026-10-01"),
            (f"{base}/en/tickets/change", "2026-12-02T09:00:00Z"),
            (f"{base}/private/secret", "2026-12-02"),
            (f"{base}/fr/cache-noindex", "2026-12-02"),
            (f"{base}/fr/entete-noindex", "2026-12-02"),
            (f"{base}/fr/vers-autre-hote", "2026-12-02"),
            (f"{base}/fr/ancienne-page", "2026-12-02"),
            (f"{base}/fr/instable", "2026-12-02"),
            (f"{base}/docs/guide.pdf", "2026-12-02"),
            (f"{base}/de/seite", "2026-12-02"),
            (f"{base}/fr/absente", "2026-12-02"),
            (f"{base}/fr/stable", None),
            (f"{server.other_host_url}/fr/ailleurs", "2026-12-02"),
        ]
    )
    routes: dict[str, Reply] = {
        "/robots.txt": Reply(
            body=f"User-agent: *\nDisallow: /private/\nSitemap: {base}/sitemap_index.xml\n",
            content_type="text/plain",
        ),
        "/sitemap_index.xml": Reply(
            body=sitemap(
                [
                    (f"{base}/sitemap-pages.xml.gz", "2026-12-02T10:00:00Z"),
                    (f"{base}/sitemap-news.xml", "2026-12-01"),
                    (f"{base}/sitemap-archive.xml", "2026-09-01"),
                ],
                index=True,
            ),
            content_type="application/xml",
        ),
        "/sitemap-pages.xml.gz": Reply(
            body=gzip.compress(pages_urlset), content_type="application/gzip"
        ),
        "/sitemap-news.xml": Reply(
            body=sitemap([(f"{base}/fr/nouvelles", "2026-12-01T00:00:00Z")]),
            content_type="application/xml",
        ),
        "/sitemap-archive.xml": Reply(
            body=sitemap([(f"{base}/fr/archive", "2026-08-01")]), content_type="application/xml"
        ),
        "/fr/billets/changer": Reply(body=(FIXTURES / "fr_changer.html").read_text("utf-8")),
        "/en/tickets/change": Reply(
            body=page("en", "Change a ticket", "<p>You can change your ticket 24 hours ahead.</p>")
        ),
        "/private/secret": Reply(body=page("fr", "Secret", "<p>Ne pas indexer.</p>")),
        "/fr/cache-noindex": Reply(
            body=page(
                "fr",
                "Cache",
                "<p>Page privee.</p>",
                '<meta name="robots" content="noindex, follow">',
            )
        ),
        "/fr/entete-noindex": Reply(
            body=page("fr", "Entete", "<p>Autre page privee.</p>"),
            headers={"X-Robots-Tag": "noindex"},
        ),
        "/fr/vers-autre-hote": Reply(
            status=302, headers={"Location": f"{server.other_host_url}/fr/ailleurs"}
        ),
        "/fr/ancienne-page": Reply(status=301, headers={"Location": "/fr/nouvelle-page"}),
        "/fr/nouvelle-page": Reply(body=page("fr", "Nouvelle page", "<p>Contenu deplace.</p>")),
        "/docs/guide.pdf": Reply(body=b"%PDF-1.4 not html", content_type="application/pdf"),
        "/de/seite": Reply(body=page("de", "Seite", "<p>Deutscher Inhalt.</p>")),
        "/fr/nouvelles": Reply(body=page("fr", "Nouvelles", "<p>Les nouvelles du jour.</p>")),
        "/fr/archive": Reply(body=page("fr", "Archive", "<p>Ancien contenu.</p>")),
    }

    def dispatch(request: Request) -> Reply:
        if request.path == "/fr/instable":
            flaky["calls"] += 1
            if flaky["calls"] == 1:
                return Reply(status=503, headers={"Retry-After": "0"})
            return Reply(body=page("fr", "Instable", "<p>Enfin disponible.</p>"))
        if request.path == "/fr/stable":
            if "if-modified-since" in request.headers:
                return Reply(status=304)
            return Reply(body=page("fr", "Stable", "<p>Contenu inchange.</p>"))
        return routes.get(request.path, Reply(status=404, body="not found"))

    server.dispatch = dispatch


@pytest.fixture
def site():
    with LocalServer(lambda _request: Reply(status=404)) as server:
        build_site(server)
        yield server


def crawl_config(site: LocalServer, *, fetch: dict | None = None, **overrides) -> CrawlConfig:
    """No politeness delay, no backoff; ``fetch`` overrides FetchConfig fields."""
    options = {"delay_seconds": 0.0, "backoff_seconds": 0.0} | (fetch or {})
    return CrawlConfig(base_url=site.base_url, fetch=FetchConfig(**options), **overrides)


async def collect(connector: SitemapConnector, since: datetime | None = None) -> list[Document]:
    return [doc async for doc in connector.iter_documents(SITE, since=since)]


# --- Extraction ---


def test_extraction_keeps_the_content_and_drops_the_noise():
    html = (FIXTURES / "fr_changer.html").read_text("utf-8")
    config = ExtractConfig(
        allowed_hosts=frozenset({"www.example.com"}),
        type_rules=(TypeRule.parse("^/fr/billets/=guide"),),
    )
    doc = extract_document(html, url="https://www.example.com/fr/billets/changer", config=config)

    assert doc.title == "Changer un billet"  # og:title without the " | VIA Rail" suffix
    assert doc.locale == "fr"  # from lang="fr-CA"
    assert doc.url == "https://www.example.com/fr/billets/changer"  # utm and fragment dropped
    assert doc.id.endswith(":fr") and doc.id.count(":") == 1
    assert doc.type == "guide"
    assert doc.access == "public"
    assert doc.metadata == {
        "description": "Modifier ou annuler un billet & obtenir un remboursement."
    }
    assert doc.body == (
        "Vous pouvez changer votre billet jusqu'à 24 heures avant le départ.\n\n"
        "Les frais varient selon le tarif.\nConsultez les conditions.\n\n"
        "Modes de modification\n\n"
        "- Modification en ligne\n- Modification par téléphone\n- Du lundi au vendredi\n\n"
        "Tarif | Frais\nÉconomie | 20 $\nAffaires | Aucun\n\n"
        "Un train en gare"
    )
    for noise in (
        "témoins",  # cookie banner
        "Horaires",  # navigation
        "Accueil",  # breadcrumb
        "Passer au contenu",  # skip link
        "lecteurs d'écran",  # screen-reader-only
        "Texte caché",  # display:none
        "Articles liés",  # aside
        "Partager",  # share buttons
        "Accessibilité",  # footer
        "dataLayer",  # script
    ):
        assert noise not in doc.body


def bare(body: str, *, head: str = "", lang: str = "en", title: str = "T") -> str:
    """A minimal page, to vary one thing at a time."""
    heading = f"<title>{title}</title>" if title else ""
    return f'<html lang="{lang}"><head>{heading}{head}</head><body>{body}</body></html>'


def test_extraction_without_main_drops_page_level_header_and_footer():
    html = (
        '<html lang="en"><head><title>Fares</title></head><body>'
        "<header><p>Site banner</p></header><div><p>Fares start at ten dollars.</p></div>"
        "<footer><p>Legal</p></footer></body></html>"
    )
    doc = extract_document(html, url="https://x.test/en/fares")
    assert doc.body == "Fares start at ten dollars."


def test_document_id_is_stable_per_canonical_url_and_locale():
    html = bare("<p>x</p>", head='<link rel="canonical" href="/a">')
    first = extract_document(html, url="https://x.test/a?utm_source=news")
    second = extract_document(html, url="https://x.test/other-alias")
    assert first.id == second.id  # the canonical URL decides, not the URL fetched


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (bare("<p>x</p>", head='<meta name="robots" content="NOINDEX">'), "noindex"),
        (bare("<p>x</p>", lang="de"), "locale"),
        (bare("<nav>menu</nav><script>1</script>"), "empty"),
        (bare("<p>no title anywhere</p>", title=""), "no_title"),
    ],
)
def test_pages_that_must_not_be_indexed_are_skipped(html: str, reason: str):
    with pytest.raises(PageSkipped) as skipped:
        extract_document(html, url="https://x.test/en/p")
    assert skipped.value.reason == reason


# --- robots.txt and X-Robots-Tag ---


def test_robots_group_choice_wildcards_and_longest_match():
    rules = RobotsRules.parse(
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: TinkAISearchCrawler\nDisallow: /private/\nAllow: /private/public/\n"
        "Disallow: /*.pdf$\nCrawl-delay: 2\nSitemap: https://x.test/s.xml\n"
    )
    assert rules.allowed("/fr/page")  # our group applies, not the `*` one
    assert not rules.allowed("/private/a")
    assert rules.allowed("/private/public/a")  # longer Allow beats shorter Disallow
    assert not rules.allowed("/docs/a.pdf")
    assert rules.allowed("/docs/a.pdf.html")  # `$` anchors the end
    assert rules.crawl_delay == 2
    assert rules.sitemaps == ["https://x.test/s.xml"]
    assert not RobotsRules.parse("User-agent: *\nDisallow: /a\n").allowed("/a/b")


def test_x_robots_tag_scopes():
    assert x_robots_blocks(["noindex, nofollow"])
    assert x_robots_blocks(["none"])
    assert x_robots_blocks(["tinkaisearchcrawler: noindex"])
    assert not x_robots_blocks(["googlebot: noindex"])
    assert not x_robots_blocks(["nofollow", "max-snippet: 20"])


# --- Crawling the fixture site ---


async def test_full_crawl_of_the_fixture_site(site: LocalServer):
    connector = SitemapConnector(crawl_config(site))
    try:
        documents = await collect(connector)
    finally:
        await connector.aclose()

    by_path = {doc.url.removeprefix(site.base_url): doc for doc in documents}
    assert set(by_path) == {
        "/fr/billets/changer",
        "/en/tickets/change",
        "/fr/nouvelle-page",  # the redirect target, under its own URL
        "/fr/instable",  # 503 once, then served
        "/fr/stable",
        "/fr/nouvelles",
        "/fr/archive",
    }
    assert by_path["/en/tickets/change"].locale == "en"
    assert all(doc.access == "public" for doc in documents)
    assert by_path["/fr/billets/changer"].updated_at == datetime(2026, 10, 1, tzinfo=UTC)

    assert site.hits["/private/secret"] == 0  # robots.txt Disallow
    assert site.hits["/fr/ailleurs"] == 0  # redirect and sitemap entry off the allowed host
    assert site.hits["/fr/instable"] == 2  # retried after the 503
    assert site.hits["/fr/cache-noindex"] == 1  # fetched, then dropped for its meta tag
    assert site.hits["/fr/entete-noindex"] == 1  # fetched, then dropped for X-Robots-Tag
    assert all(r.headers["user-agent"] == "TinkAISearchCrawler/0.1" for r in site.requests)

    counts = connector.report.counts
    assert counts["skipped_robots"] == 1
    assert counts["skipped_noindex"] == 2
    assert counts["skipped_locale"] == 1  # the German page
    assert counts["skipped_non_html"] == 1
    assert counts["skipped_off_host"] >= 2
    assert counts["skipped_http_404"] == 1
    assert connector.report.incomplete == []


async def test_incremental_crawl_skips_what_has_not_changed(site: LocalServer):
    connector = SitemapConnector(crawl_config(site))
    since = datetime(2026, 11, 15, tzinfo=UTC)
    try:
        documents = await collect(connector, since=since)
    finally:
        await connector.aclose()

    assert {doc.url.removeprefix(site.base_url) for doc in documents} == {
        "/en/tickets/change",
        "/fr/nouvelle-page",
        "/fr/instable",
        "/fr/nouvelles",
    }
    assert site.hits["/sitemap-archive.xml"] == 0  # child sitemap older than `since`
    assert site.hits["/fr/billets/changer"] == 0  # lastmod older than `since`
    stable = [r for r in site.requests if r.path == "/fr/stable"]
    assert len(stable) == 1 and "if-modified-since" in stable[0].headers  # no lastmod: asked
    assert connector.report.counts["skipped_unchanged"] >= 3


async def test_a_page_cap_and_the_crawl_stays_polite(site: LocalServer):
    connector = SitemapConnector(crawl_config(site, max_pages=2))
    try:
        documents = await collect(connector)
    finally:
        await connector.aclose()
    assert len(documents) <= 2
    assert "max_pages" in connector.report.incomplete


async def test_politeness_delay_and_concurrency_cap():
    state = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def dispatch(request: Request) -> Reply:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return Reply(body="ok")

    with LocalServer(dispatch) as server:
        host = server.base_url.removeprefix("http://").split(":")[0]
        config = FetchConfig(allowed_hosts=frozenset({host}), concurrency=2, delay_seconds=0.0)
        fetcher = Fetcher(config)
        try:
            await asyncio.gather(
                *(fetcher.get(f"{server.base_url}/p{i}", check_robots=False) for i in range(8))
            )
        finally:
            await fetcher.aclose()
        assert state["peak"] == 2

        slow = Fetcher(
            FetchConfig(allowed_hosts=frozenset({host}), concurrency=4, delay_seconds=0.15)
        )
        started = time.monotonic()
        try:
            await asyncio.gather(
                *(slow.get(f"{server.base_url}/q{i}", check_robots=False) for i in range(3))
            )
        finally:
            await slow.aclose()
        assert time.monotonic() - started >= 0.28  # requests start 0.15 s apart


def test_sitemap_xml_with_entities_is_refused():
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
        b"<urlset><url><loc>&a;</loc></url></urlset>"
    )
    with pytest.raises(ValueError, match="not a sitemap"):
        parse_sitemap(bomb)


# --- Pushing to the core ---


class FakeCore:
    """The three behaviours of the core the crawler depends on: auth, generation, purge."""

    def __init__(self) -> None:
        self.store = {"stale0000:fr": "older"}  # a document the crawl will not see again
        self.opened: set[str] = set()
        self.completed: dict[str, int] = {}
        self.calls: list[tuple[str, str]] = []  # (kind, generation) in order
        self.rejected_ids: set[str] = set()
        self.reject_all = False
        self.throttle_first_bulk = False

    def dispatch(self, request: Request) -> Reply:
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return Reply(401, json.dumps({"title": "Unauthorized"}), "application/problem+json")
        if request.path == "/v1/documents:bulk":
            body = request.json()
            generation = body["generation"]
            if self.throttle_first_bulk:
                self.throttle_first_bulk = False
                return Reply(429, "{}", "application/problem+json", {"Retry-After": "0"})
            if generation in self.completed:
                return Reply(409, json.dumps({"title": "Conflict"}), "application/problem+json")
            self.calls.append(("bulk", generation))
            self.opened.add(generation)
            accepted, rejected = 0, []
            for index, raw in enumerate(body["documents"]):
                document = Document.model_validate(raw)  # the real contract
                if self.reject_all or document.id in self.rejected_ids:
                    rejected.append({"index": index, "id": document.id, "problem": {"title": "x"}})
                    continue
                self.store[document.id] = generation
                accepted += 1
            result = {"generation": generation, "accepted": accepted, "rejected": rejected}
            return Reply(200, json.dumps(result), "application/json")
        match = re.fullmatch(r"/v1/reindex/(.+):complete", request.path)
        if match:
            generation = match.group(1)
            if generation not in self.opened:
                return Reply(404, json.dumps({"title": "Not Found"}), "application/problem+json")
            self.calls.append(("complete", generation))
            stale = [i for i, g in self.store.items() if g != generation]
            for document_id in stale:
                del self.store[document_id]
            self.completed[generation] = len(stale)
            return Reply(
                200,
                json.dumps({"generation": generation, "deleted": len(stale)}),
                "application/json",
            )
        return Reply(404, "{}", "application/problem+json")


@pytest.fixture
def core():
    fake = FakeCore()
    with LocalServer(fake.dispatch) as server:
        fake.server = server
        yield fake


async def push(site: LocalServer, core: FakeCore, **kwargs):
    connector = SitemapConnector(crawl_config(site, **kwargs.pop("crawl", {})))
    client = CoreClient(core.server.base_url, KEY, backoff_seconds=0.0, max_backoff_seconds=0.0)
    try:
        return await run_crawl(
            connector,
            SITE,
            core=client,
            generation=kwargs.pop("generation", "20261203T150000Z"),
            **kwargs,
        )
    finally:
        await connector.aclose()
        await client.aclose()


async def test_full_crawl_sends_batches_under_one_generation_then_completes(
    site: LocalServer, core: FakeCore
):
    summary = await push(site, core, batch_size=3)

    kinds = [kind for kind, _ in core.calls]
    assert kinds == ["bulk", "bulk", "bulk", "complete"]  # 7 documents in batches of 3
    assert {generation for _, generation in core.calls} == {"20261203T150000Z"}
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in core.server.requests)
    assert (summary.documents, summary.accepted, summary.rejected) == (7, 7, 0)
    assert summary.completed and summary.deleted == 1  # the stale document went
    assert "stale0000:fr" not in core.store and len(core.store) == 7
    assert KEY not in repr(CoreClient(core.server.base_url, KEY))


async def test_incremental_crawl_never_completes(site: LocalServer, core: FakeCore):
    summary = await push(site, core, since=datetime(2026, 11, 15, tzinfo=UTC), generation="inc-1")

    assert [kind for kind, _ in core.calls] == ["bulk"]
    assert not summary.completed and "incremental run" in summary.not_completed
    assert "stale0000:fr" in core.store  # nothing was deleted


@pytest.mark.parametrize(
    ("crawl", "blocker"),
    [({"max_pages": 3}, "max_pages"), ({"fetch": {"max_retries": 0}}, "pages failed to load")],
)
async def test_an_incomplete_full_crawl_does_not_delete_anything(
    site: LocalServer, core: FakeCore, crawl: dict, blocker: str
):
    summary = await push(site, core, crawl=crawl)

    assert not summary.completed
    assert any(blocker in reason for reason in summary.not_completed)
    assert ("complete", "20261203T150000Z") not in core.calls
    assert "stale0000:fr" in core.store


async def test_bulk_retries_a_429_and_reports_rejections(site: LocalServer, core: FakeCore):
    core.throttle_first_bulk = True
    core.rejected_ids = {f"{entity_id_for(site.base_url + '/fr/stable')}:fr"}
    summary = await push(site, core, batch_size=500)  # one batch; the 429 came first
    assert (summary.batches, summary.documents) == (1, 7)
    assert (summary.accepted, summary.rejected) == (6, 1)


async def test_a_full_crawl_the_core_rejects_does_not_delete_anything(
    site: LocalServer, core: FakeCore
):
    core.reject_all = True  # for example, every URL host is outside the site's registered domains
    summary = await push(site, core)

    assert (summary.documents, summary.accepted, summary.rejected) == (7, 0, 7)
    assert not summary.completed
    assert "7 of 7 documents were rejected by the core" in summary.not_completed
    assert ("complete", "20261203T150000Z") not in core.calls
    assert "stale0000:fr" in core.store


async def test_a_refused_batch_stops_the_run_with_a_clear_error(site: LocalServer, core: FakeCore):
    connector = SitemapConnector(crawl_config(site))
    client = CoreClient(core.server.base_url, "aisk_wrong", backoff_seconds=0.0)
    try:
        with pytest.raises(CoreError) as refused:
            await run_crawl(connector, SITE, core=client, generation="g1")
    finally:
        await connector.aclose()
        await client.aclose()
    assert refused.value.status == 401
    assert "aisk_wrong" not in str(refused.value)


async def test_dry_run_writes_jsonl_and_pushes_nothing(site: LocalServer, tmp_path: Path):
    out = tmp_path / "docs.jsonl"
    connector = SitemapConnector(crawl_config(site))
    try:
        summary = await run_crawl(connector, SITE, core=None, generation="g1", dry_run_path=out)
    finally:
        await connector.aclose()
    lines = [json.loads(line) for line in out.read_text("utf-8").splitlines()]
    assert len(lines) == summary.documents == 7
    assert all(Document.model_validate(line).access == "public" for line in lines)
    assert not summary.completed


# --- The command ---


def run_cli(*args: str, env: dict[str, str] | None = None):
    return CliRunner().invoke(cli_app, ["crawl", *args], env=env)


def test_cli_fails_fast_without_a_key_and_never_crawls(site: LocalServer, core: FakeCore):
    result = run_cli(
        "--site",
        "demo",
        "--base-url",
        site.base_url,
        "--core-url",
        core.server.base_url,
        env={"AISEARCH_SITE_KEY": ""},
    )
    assert result.exit_code == 2
    assert "AISEARCH_SITE_KEY" in result.output
    assert site.requests == []


def test_cli_pushes_with_the_key_from_the_environment(site: LocalServer, core: FakeCore):
    result = run_cli(
        "--site",
        "demo",
        "--base-url",
        site.base_url,
        "--core-url",
        core.server.base_url,
        "--delay",
        "0",
        env={"AISEARCH_SITE_KEY": KEY},
    )
    assert result.exit_code == 0, result.output
    assert KEY not in result.output
    assert [kind for kind, _ in core.calls][-1] == "complete"
    assert len(core.store) == 7


def test_cli_dry_run_needs_no_key(site: LocalServer, tmp_path: Path):
    out = tmp_path / "docs.jsonl"
    result = run_cli(
        "--site",
        "demo",
        "--base-url",
        site.base_url,
        "--delay",
        "0",
        "--dry-run",
        str(out),
        env={"AISEARCH_SITE_KEY": ""},
    )
    assert result.exit_code == 0, result.output
    assert len(out.read_text("utf-8").splitlines()) == 7


def test_cli_refuses_the_key_over_plain_http_to_a_remote_host(site: LocalServer):
    result = run_cli(
        "--site",
        "demo",
        "--base-url",
        site.base_url,
        "--core-url",
        "http://core.example.test",
        env={"AISEARCH_SITE_KEY": KEY},
    )
    assert result.exit_code == 2
    assert site.requests == []


def test_crawl_options_win_over_settings_which_win_over_the_defaults():
    settings = Settings(
        _env_file=None,
        crawler_base_url="https://www.example.com/",
        crawler_concurrency=2,
        crawler_max_pages=10,
    )
    config = CrawlConfig.from_settings(settings, concurrency=None, delay_seconds=0.1)

    assert config.fetch.concurrency == 2  # from the settings
    assert config.max_pages == 10
    assert config.fetch.delay_seconds == 0.1  # from the option
    assert config.fetch.timeout_seconds == FetchConfig().timeout_seconds  # neither: the default
    assert CrawlConfig.from_settings(settings, max_pages=3).max_pages == 3
    assert (
        CrawlConfig.from_settings(
            Settings(_env_file=None, crawler_base_url="https://a.test/")
        ).max_pages
        == 5000
    )


def test_the_sitemap_connector_builds_from_settings():
    settings = Settings(
        crawler_base_url="https://www.example.com/", crawler_allowed_hosts="a.test, b.test"
    )
    connector = SitemapConnector.from_settings(settings)
    assert isinstance(connector, SitemapConnector)
    assert connector.config.hosts() == {"www.example.com", "a.test", "b.test"}
