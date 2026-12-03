"""Split a cleaned body into overlapping chunks of about 256 tokens.

Tokens are approximated by whitespace-separated words (no tokenizer, no model needed): 256 words
is a safe upper bound for a 256-token budget in English and a close one in French. Chunks end at
paragraph boundaries when they can, so a heading and its text tend to stay together; a paragraph
longer than a chunk is cut at the word limit. Each chunk starts with the last ``overlap`` words
of the previous one, so a sentence cut at a boundary is whole in one of the two.

The title is not part of the stored chunk text (a snippet should not start with it), but it is
prefixed to the text that is embedded: see :func:`embedding_text`.
"""

from __future__ import annotations

MAX_WORDS = 256
OVERLAP_WORDS = 32


def split_chunks(
    body: str, *, max_words: int = MAX_WORDS, overlap: int = OVERLAP_WORDS
) -> list[str]:
    """Chunks of ``body`` (cleaned text, blocks separated by blank lines), in order.

    Every chunk has at most ``max_words`` words. Returns ``[]`` for a body without words."""
    if not 0 <= overlap < max_words // 2:
        raise ValueError("overlap must be at least 0 and less than half of max_words")
    chunks: list[str] = []
    current: list[str] = []
    fresh = 0  # words of `current` not yet emitted in a previous chunk (the rest is overlap)

    def flush() -> None:
        nonlocal current, fresh
        chunks.append(" ".join(current))
        current = current[len(current) - overlap :] if overlap else []
        fresh = 0

    for block in body.split("\n\n"):
        words = block.split()
        if not words:
            continue
        if fresh and len(current) + len(words) > max_words:
            flush()
        while len(current) + len(words) > max_words:
            room = max_words - len(current)
            current.extend(words[:room])
            fresh += room
            words = words[room:]
            flush()
        current.extend(words)
        fresh += len(words)
    if fresh:
        chunks.append(" ".join(current))
    return chunks


def embedding_text(title: str, chunk: str) -> str:
    """What is embedded for a chunk: the page title, then the chunk. The title gives a chunk in
    the middle of a long page the context it lacks (the same chunk text on two pages embeds
    differently)."""
    return f"{title}\n\n{chunk}"
