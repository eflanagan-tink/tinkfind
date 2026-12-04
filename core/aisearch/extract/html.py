"""HTML page to canonical :class:`~aisearch.models.Document`.

The crawler's counterpart of a CMS plugin's field mapping (``docs/api/document-schema.md``):
title, cleaned plain-text body, locale, canonical URL, type, date. Pure functions over an HTML
string; no I/O, so it is tested on fixtures.

Body cleaning follows the schema's "Cleaning body" section: main content only (``main``,
``[role=main]`` or a single ``article``, else ``body``), no navigation, sidebars, footers,
scripts, styles, forms, cookie banners or hidden text; headings on their own line, paragraphs
separated by a blank line, list items as ``- item``, table rows as ``cell | cell``; whitespace
collapsed and Unicode NFC. The page title is not repeated at the top of the body.

The walk never mutates the parsed tree (removing nodes that contain other removed nodes is
unsafe in the parser), it skips what it should not render.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from aisearch.extract.dates import parse_timestamp
from aisearch.extract.urls import entity_id_for, host_of, normalize_url
from aisearch.models import SUPPORTED_LOCALES, Document
from aisearch.text import HIDDEN_STYLE, squash

MAX_TITLE = 500
MAX_BODY = 200_000
MAX_DESCRIPTION = 500
MAX_URL = 2048
_MAX_DEPTH = 150
_MAX_BANNER_TEXT = 1500  # a node with more text than this is not a cookie banner

_DOC_TYPE = re.compile(r"^[a-z0-9_-]{1,64}$")
_TITLE_SEPARATORS = re.compile(
    r"\s+[" + re.escape("|-" + "".join(map(chr, (0x2013, 0x2014, 0xB7, 0x3A, 0xBB)))) + r"]\s+"
)

# Never part of the readable page.
_DROP_TAGS = frozenset(
    {
        "nav",
        "aside",
        "script",
        "style",
        "noscript",
        "template",
        "iframe",
        "object",
        "embed",
        "svg",
        "canvas",
        "map",
        "audio",
        "video",
        "form",
        "button",
        "select",
        "option",
        "input",
        "textarea",
        "label",
        "dialog",
        "datalist",
        "meter",
        "progress",
        "head",
        "title",
        "meta",
        "link",
    }
)
_DROP_ROLES = frozenset(
    {
        "navigation",
        "banner",
        "contentinfo",
        "complementary",
        "search",
        "dialog",
        "alertdialog",
    }
)
_HIDDEN_CLASSES = frozenset(
    {
        "sr-only",
        "visually-hidden",
        "screen-reader-text",
        "screen-reader-only",
        "assistive-text",
        "skip-link",
        "hidden",
        "d-none",
    }
)
_BANNER_TOKENS = frozenset(
    {
        "consent",
        "gdpr",
        "onetrust",
        "cookiebot",
        "cybotcookiebot",
    }
)
_HEADINGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }
)
_BLOCKS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "main",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "blockquote",
        "pre",
        "figure",
        "figcaption",
        "address",
        "details",
        "summary",
        "body",
        "hgroup",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "caption",
        "center",
        "fieldset",
        "hr",
    }
)
_CELLS = frozenset(("td", "th"))


class PageSkipped(Exception):
    """The page must not be indexed. ``reason`` is a short machine word for the run summary."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class TypeRule:
    """``pattern`` is searched in the URL path; the first rule that matches sets the type."""

    pattern: re.Pattern[str]
    doc_type: str

    @classmethod
    def parse(cls, text: str) -> TypeRule:
        """``'<path regex>=<type>'``, for example ``'^/(fr|en)/blog/=post'``."""
        regex, sep, doc_type = text.rpartition("=")
        if not sep or not regex or not _DOC_TYPE.match(doc_type):
            raise ValueError(f"Type rule {text!r} must look like '<path regex>=<type>'.")
        return cls(re.compile(regex), doc_type)


@dataclass(frozen=True, slots=True)
class ExtractConfig:
    # Locales to keep; a page in any other language is skipped, never sent as a wrong locale.
    locales: tuple[str, ...] = SUPPORTED_LOCALES
    # Used when a page declares no language at all (no <html lang>, header or /fr/ path).
    default_locale: str | None = None
    default_type: str = "page"
    type_rules: tuple[TypeRule, ...] = ()
    # Hosts a canonical URL may point to. None: any (tests, offline extraction).
    allowed_hosts: frozenset[str] | None = None
    # Names this crawler answers to in <meta name="..."> robots directives.
    robots_names: tuple[str, ...] = ("robots", "tinkaisearchcrawler")


def extract_document(
    html: str,
    *,
    url: str,
    config: ExtractConfig | None = None,
    lastmod: datetime | None = None,
    last_modified: datetime | None = None,
    content_language: str | None = None,
    now: datetime | None = None,
) -> Document:
    """Build the canonical document for one fetched page, or raise :class:`PageSkipped`.

    ``url`` is the final URL of the response (after redirects). ``lastmod`` is the sitemap's,
    ``last_modified`` the HTTP header's, ``content_language`` the ``Content-Language`` header.

    ``updated_at``: sitemap ``lastmod`` first (the CMS's own statement), then the page's meta
    dates, then ``Last-Modified``. The schema requires a value, so a page with none gets the
    crawl time; its date then changes every run, which only costs a re-embed, never a wrong hit.
    """
    config = config or ExtractConfig()
    parser = LexborHTMLParser(html)
    if _robots_noindex_meta(parser, config.robots_names):
        raise PageSkipped("noindex")

    locale = _locale(parser, url, content_language, config)
    if locale is None:
        raise PageSkipped("locale")

    canonical = _canonical_url(parser, url, config)
    if len(canonical) > MAX_URL:
        raise PageSkipped("url_too_long")

    root, body_is_root = _content_root(parser)
    title = _title(parser, root)
    if not title:
        raise PageSkipped("no_title")

    body = render_body(root, drop_headers=body_is_root, title=title)
    if not body and root is not parser.body and parser.body is not None:
        body = render_body(parser.body, drop_headers=True, title=title)  # empty <main> shell
    if not body:
        raise PageSkipped("empty")

    description = _description(parser)
    return Document(
        id=f"{entity_id_for(canonical)}:{locale}",
        url=canonical,
        title=title,
        body=body,
        locale=locale,  # type: ignore[arg-type] - validated against the contract by Document
        type=_doc_type(canonical, config),
        access="public",
        updated_at=_updated_at(parser, lastmod, last_modified, now),
        metadata={"description": description} if description else None,
    )


# --- Metadata ---


def _meta(parser: LexborHTMLParser, *keys: str) -> str | None:
    """First non-empty ``content`` of ``<meta name|property|itemprop=key>``, in key order."""
    for key in keys:
        for attr in ("property", "name", "itemprop"):
            node = parser.css_first(f'meta[{attr}="{key}" i]')
            content = node.attributes.get("content") if node is not None else None
            if content and content.strip():
                return content
    return None


def _robots_noindex_meta(parser: LexborHTMLParser, names: tuple[str, ...]) -> bool:
    for name in names:
        for node in parser.css(f'meta[name="{name}" i]'):
            directives = {
                d.strip().lower() for d in (node.attributes.get("content") or "").split(",")
            }
            if directives & {"noindex", "none"}:
                return True
    return False


def _locale(
    parser: LexborHTMLParser, url: str, content_language: str | None, config: ExtractConfig
) -> str | None:
    html_node = parser.css_first("html")
    declared = html_node.attributes.get("lang") if html_node is not None else None
    for candidate in (declared, content_language):
        if candidate and candidate.strip():
            # fr-CA, fr_CA and FR all mean fr (document-schema.md: regional variants are dropped)
            code = re.split(r"[-_]", candidate.strip().lower())[0]
            return code if code in config.locales else None
    # No declaration: a leading /fr/ or /en/ path segment, else the configured default.
    first = next((s for s in re.split(r"/+", _path(url)) if s), "").lower()
    if first in config.locales:
        return first
    return config.default_locale if config.default_locale in config.locales else None


def _path(url: str) -> str:
    return urlsplit(url).path


def _canonical_url(parser: LexborHTMLParser, url: str, config: ExtractConfig) -> str:
    """``rel=canonical`` if it is a usable URL on an allowed host, else the page's own URL."""
    own = normalize_url(url) or url
    node = parser.css_first('link[rel~="canonical" i]')
    href = node.attributes.get("href") if node is not None else None
    if href and href.strip():
        candidate = normalize_url(href, base=url)
        if candidate and (
            config.allowed_hosts is None or host_of(candidate) in config.allowed_hosts
        ):
            return candidate
    return own


def _doc_type(url: str, config: ExtractConfig) -> str:
    path = _path(url)
    for rule in config.type_rules:
        if rule.pattern.search(path):
            return rule.doc_type
    return config.default_type


def _description(parser: LexborHTMLParser) -> str | None:
    text = _meta(parser, "description", "og:description")
    cleaned = squash(text) if text else ""
    return cleaned[:MAX_DESCRIPTION] or None


def _updated_at(
    parser: LexborHTMLParser,
    lastmod: datetime | None,
    last_modified: datetime | None,
    now: datetime | None,
) -> datetime:
    if lastmod is not None:
        return lastmod
    meta = parse_timestamp(
        _meta(
            parser,
            "article:modified_time",
            "og:updated_time",
            "og:article:modified_time",
            "dcterms.modified",
            "dc.date.modified",
            "dateModified",
            "last-modified",
            "article:published_time",
        )
    )
    return meta or last_modified or now or datetime.now(UTC)


# --- Title ---


def _title(parser: LexborHTMLParser, root: LexborNode | None) -> str:
    """``og:title``, then ``<title>``, then the first ``<h1>``; a trailing site name is cut."""
    site = squash(_meta(parser, "og:site_name") or "")
    title_node = parser.css_first("title")
    h1_node = (root.css_first("h1") if root is not None else None) or parser.css_first("h1")
    candidates = (
        _meta(parser, "og:title"),
        title_node.text() if title_node is not None else None,
        h1_node.text(separator=" ") if h1_node is not None else None,
    )
    for raw in candidates:
        text = squash(raw or "")
        if text:
            return _strip_site_name(text, site)[:MAX_TITLE]
    return ""


def _strip_site_name(title: str, site: str) -> str:
    """'Changer un billet | VIA Rail' becomes 'Changer un billet' when og:site_name says so."""
    if not site:
        return title
    parts = _TITLE_SEPARATORS.split(title)
    kept = [p for p in parts if p.strip().casefold() != site.casefold()]
    if not kept or len(kept) == len(parts):
        return title
    return " - ".join(kept) if len(kept) > 1 else kept[0]


# --- Body ---


def _content_root(parser: LexborHTMLParser) -> tuple[LexborNode | None, bool]:
    """The element holding the page's own content, and whether it is the whole ``body``.

    Order: ``main``, ``[role=main]``, a single ``article`` (several articles mean a listing,
    so the whole body), then ``body``.
    """
    for selector in ("main", '[role="main"]'):
        node = parser.css_first(selector)
        if node is not None:
            return node, False
    articles = parser.css("article")
    if len(articles) == 1:
        return articles[0], False
    return parser.body, True


def render_body(
    root: LexborNode | None, *, drop_headers: bool = True, title: str | None = None
) -> str:
    """Plain text of ``root`` as the schema describes. ``drop_headers``: also skip page-level
    ``<header>`` and ``<footer>`` (inside a chosen ``main`` or ``article`` only the footer goes,
    the header there is the article's own lead)."""
    if root is None:
        return ""
    renderer = _Renderer(drop_headers=drop_headers, root=root)
    renderer.walk(root, "p", 0)
    renderer.flush("p")
    tokens = renderer.tokens
    if title and tokens and tokens[0][0] == "h1" and same_text(tokens[0][1], title):
        tokens = tokens[1:]
    return truncate_body(_join(tokens))


def truncate_body(text: str) -> str:
    """``text`` cut to :data:`MAX_BODY` characters, at the last line break when there is one."""
    if len(text) > MAX_BODY:
        return text[:MAX_BODY].rsplit("\n", 1)[0].rstrip() or text[:MAX_BODY]
    return text


def html_fragment_to_text(fragment: str) -> str:
    """Plain text of an HTML fragment (the value of a CMS text field), cleaned like a page body:
    headings on their own line, blocks separated by a blank line, list items as ``- item``, table
    rows as ``cell | cell``, no scripts, styles, forms, svg or hidden text. A value without
    markup comes back with its whitespace collapsed."""
    if not fragment or not fragment.strip():
        return ""
    parser = LexborHTMLParser(f"<html><body>{fragment}</body></html>")
    return render_body(parser.body)


def same_text(a: str, b: str) -> bool:
    """Whether two strings are the same text apart from case and whitespace (a body's first
    block that only repeats the title)."""
    return squash(a).casefold() == squash(b).casefold()


def _join(tokens: list[tuple[str, str]]) -> str:
    out: list[str] = []
    previous = ""
    for kind, text in tokens:
        if out:
            tight = kind == "line" or (kind == previous and kind in ("li", "row"))
            out.append("\n" if tight else "\n\n")
        out.append(f"- {text}" if kind == "li" else text)
        previous = kind
    return "".join(out)


class _Renderer:
    def __init__(self, *, drop_headers: bool, root: LexborNode) -> None:
        self.drop_headers = drop_headers
        self.root = root
        self.tokens: list[tuple[str, str]] = []
        self.buffer: list[str] = []
        self.after_break = False

    def flush(self, kind: str) -> None:
        text = squash("".join(self.buffer))
        self.buffer = []
        if not text:
            return
        if self.after_break and kind == "p":
            kind = "line"
        self.after_break = False
        self.tokens.append((kind, text))

    def skip(self, node: LexborNode) -> bool:
        tag = node.tag
        if tag in _DROP_TAGS:
            return True
        if tag == "footer" or (tag == "header" and self.drop_headers):
            return True
        attrs = node.attributes
        if "hidden" in attrs or (attrs.get("aria-hidden") or "").lower() == "true":
            return True
        if (attrs.get("role") or "").lower() in _DROP_ROLES:
            return True
        style = attrs.get("style")
        if style and HIDDEN_STYLE.search(style):
            return True
        classes = (attrs.get("class") or "").lower().split()
        if _HIDDEN_CLASSES.intersection(classes):
            return True
        return self._is_banner(node, _tokens(attrs.get("class")) | _tokens(attrs.get("id")))

    def _is_banner(self, node: LexborNode, tokens: set[str]) -> bool:
        if node is self.root or not (
            tokens & _BANNER_TOKENS or any(t.startswith("cookie") for t in tokens)
        ):
            return False
        return len(node.text()) <= _MAX_BANNER_TEXT  # a big wrapper that merely mentions cookies

    def walk(self, node: LexborNode, ctx: str, depth: int) -> None:
        for child in node.iter(include_text=True):
            tag = child.tag
            if tag == "-text":
                self.buffer.append(child.text_content or "")
            elif tag.startswith("-") or self.skip(child):  # comment, doctype, or not content
                continue
            elif depth > _MAX_DEPTH:
                self.buffer.append(child.text(separator=" "))
            else:
                self._element(child, tag, ctx, depth + 1)

    def _element(self, node: LexborNode, tag: str, ctx: str, depth: int) -> None:
        if tag == "br":
            self.flush(ctx)
            self.after_break = True
        elif tag == "img":
            alt = node.attributes.get("alt")
            if alt and alt.strip() and (node.attributes.get("role") or "") != "presentation":
                self.buffer.append(f" {alt} ")
        elif tag in _HEADINGS:
            self.flush(ctx)
            self.walk(node, tag, depth)
            self.flush(tag)
        elif tag == "li":
            self.flush(ctx)
            self.walk(node, "li", depth)
            self.flush("li")
        elif tag == "tr":
            self.flush(ctx)
            self._row(node, ctx, depth)
        elif tag in _BLOCKS:
            self.flush(ctx)
            self.walk(node, "li" if ctx == "li" else "p", depth)
            self.flush("li" if ctx == "li" else "p")
        else:  # inline: a, span, b, em, ... (td and th outside a row fall here too)
            self.walk(node, ctx, depth)

    def _row(self, row: LexborNode, ctx: str, depth: int) -> None:
        cells = [c for c in row.iter() if c.tag in _CELLS and not self.skip(c)]
        if not cells:
            self.walk(row, ctx, depth)
            self.flush(ctx)
            return
        texts = []
        for cell in cells:
            inner = _Renderer(drop_headers=self.drop_headers, root=self.root)
            inner.walk(cell, "p", depth)
            inner.flush("p")
            cell_text = squash(" ".join(text for _, text in inner.tokens))
            if cell_text:
                texts.append(cell_text)
        if texts:
            self.tokens.append(("row", " | ".join(texts)))


def _tokens(value: str | None) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", value.lower()) if t} if value else set()
