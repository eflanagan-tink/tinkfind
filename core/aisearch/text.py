"""Text normalisation shared by the interim embedder, the lexical reranker, snippets and the
cleaning of ingested and crawled text.

Everything here is deterministic and dependency-free. Folding makes French match with or
without accents ("été" and "ete"), which a visitor typing on a phone often omits.
"""

from __future__ import annotations

import re
import unicodedata

_WORD = re.compile(r"\w+", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")  # \s covers no-break spaces
_LIGATURES = str.maketrans({"œ": "oe", "æ": "ae", "\u2019": "'", "\u2018": "'"})
ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"  # invisible, carry no text
_NO_ZERO_WIDTH = str.maketrans("", "", ZERO_WIDTH)
# An inline style that hides an element: its text is not part of the readable page.
HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)

_FRENCH = (
    "a au aux avec ce ces dans de des du elle en et eux il je la le les leur lui ma mais me meme "
    "mes moi mon ne nos notre nous on ou par pas pour qu que qui sa se ses son sur ta te tes toi "
    "ton tu un une vos votre vous c d j l m n s t y est sont etre avoir ete fait comment quoi "
    "quel quelle quels quelles si plus peut"
)
_ENGLISH = (
    "an and are as at be been but by can do does for from had has have how i if in into is it "
    "its of on or our so than that the their them then there these they this to up us was we "
    "were what when where which who will with would you your"
)

# Function words of French and English. Small on purpose: enough that "le", "de", "the" do not
# dominate a hashed vector or a lexical score, not a linguistic resource. Folded spelling.
STOPWORDS = frozenset(f"{_FRENCH} {_ENGLISH}".split())


def fold(text: str) -> str:
    """Lowercase and strip accents: ``"Réservé À l'été"`` becomes ``"reserve a l'ete"``."""
    if text.isascii():  # no accent, ligature or curly quote to rewrite
        return text.casefold()
    decomposed = unicodedata.normalize("NFKD", text.translate(_LIGATURES).casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def squash(text: str) -> str:
    """``text`` as one line: NFC, no zero-width characters, runs of whitespace (no-break spaces
    included) as one space."""
    return _WHITESPACE.sub(
        " ", unicodedata.normalize("NFC", text).translate(_NO_ZERO_WIDTH)
    ).strip()


def tokenize(text: str) -> list[str]:
    """Folded word tokens in order. Apostrophes split words (``l'avion`` is ``l``, ``avion``);
    one-letter tokens that are not digits are dropped as noise."""
    return [t for t in _WORD.findall(fold(text)) if len(t) > 1 or t.isdigit()]


def content_tokens(text: str) -> list[str]:
    """Tokens without stop words."""
    return [t for t in tokenize(text) if t not in STOPWORDS]
