"""Defensive cleaning of ``title`` and ``body`` (docs/api/document-schema.md, "Cleaning body").

Adapters are asked to send clean plain text, but the core never trusts that. Whatever arrives is
reduced to plain text before it is chunked, embedded or stored: markup and comments removed, the
content of ``<script>``, ``<style>`` and hidden elements dropped, entities decoded, Unicode in
NFC, control characters removed, whitespace normalised. Stdlib only (``html.parser``).

The output keeps the structure that chunking uses: a blank line between blocks, one line per
list item (``- `` prefix) and per table row (cells joined by `` | ``).
"""

from __future__ import annotations

import re
import unicodedata
from html import unescape
from html.parser import HTMLParser

_DROPPED = frozenset({"script", "style", "noscript", "template", "iframe", "object", "embed"})
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)
_BLOCK = frozenset(
    {
        "p", "div", "section", "article", "aside", "main", "header", "footer", "nav", "ul", "ol",
        "table", "thead", "tbody", "tfoot", "blockquote", "pre", "figure", "figcaption",
        "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "form", "fieldset", "details",
        "summary", "address", "hr",
    }
)  # fmt: skip
_CELLS = frozenset({"td", "th"})
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_DATA_URI = re.compile(r"data:[\w.+-]+/[\w.+-]+(?:;[\w=.+-]+)*;base64,[A-Za-z0-9+/=_-]{64,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f​-‍⁠﻿]")
_INLINE_SPACE = re.compile(r"[^\S\n]+")
_BLANK_RUNS = re.compile(r"\n{3,}")
_TAG_START = re.compile(r"<[A-Za-z!/?]")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_tag: str | None = None  # element whose content is being dropped
        self._skip_depth = 0

    # -- structure helpers --

    def _break(self, text: str = "\n") -> None:
        self.parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        attributes = dict(attrs)
        hidden = (
            tag in _DROPPED
            or "hidden" in attributes
            or attributes.get("aria-hidden") == "true"
            or _HIDDEN_STYLE.search(attributes.get("style") or "") is not None
        )
        if hidden and tag not in _VOID:
            self._skip_tag, self._skip_depth = tag, 1
            return
        if tag == "br":
            self._break()
        elif tag == "img":
            alt = (attributes.get("alt") or "").strip()
            if alt:
                self._break(f" {alt} ")
        elif tag == "li":
            self._break("\n- ")
        elif tag == "tr":
            self._break("\n")
        elif tag in _CELLS:
            if self.parts and not self.parts[-1].endswith("\n"):
                self._break(" | ")
        elif tag in _BLOCK:
            self._break("\n\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <br/> and <img/>. A self-closed <script/> or <div/> is not a container: ignore it.
        if self._skip_tag is None and tag in _VOID:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skip_tag = None
            return
        if tag in _BLOCK:
            self._break("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_tag is None:
            self.parts.append(data)


def _extract(text: str) -> str:
    """Plain text of ``text``. Anything that does not look like markup skips the parser."""
    if not _TAG_START.search(text):
        return unescape(text)
    parser = _TextExtractor()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


def clean_body(raw: str) -> str:
    """Plain text of ``raw``, blocks separated by one blank line. May be empty."""
    text = _DATA_URI.sub(" ", raw)
    text = _extract(text)
    text = unicodedata.normalize("NFC", text).replace("\xa0", " ").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    lines = (_INLINE_SPACE.sub(" ", line).strip() for line in text.split("\n"))
    text = "\n".join(lines)
    return _BLANK_RUNS.sub("\n\n", text).strip()


def clean_title(raw: str) -> str:
    """A title as one line of plain text. May be empty."""
    return " ".join(clean_body(raw).split())
