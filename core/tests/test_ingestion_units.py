"""The pieces of ingestion that have rules worth pinning: the hashing embedder, defensive
cleaning and chunking."""

from __future__ import annotations

import itertools
import math

import pytest

from aisearch.embedders.hashing import DIMENSIONS, HashingEmbedder, embed_text
from aisearch.ingestion.chunking import MAX_WORDS, OVERLAP_WORDS, split_chunks
from aisearch.ingestion.clean import clean_body, clean_title


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


# --- hashing embedder ---


async def test_vectors_are_deterministic_unit_length_and_1024_dimensional() -> None:
    embedder = HashingEmbedder()
    first = await embedder.embed(["Changer un billet de train"], kind="document")
    again = await HashingEmbedder().embed(["Changer un billet de train"], kind="query")
    assert first == again  # same in every instance, and `kind` does not matter
    assert len(first[0]) == DIMENSIONS == embedder.dimensions
    assert math.isclose(math.sqrt(sum(v * v for v in first[0])), 1.0, rel_tol=1e-9)
    assert embedder.model_version == "hashing-v1-1024"


def test_french_accents_and_case_do_not_change_the_vector() -> None:
    assert embed_text("Réservation d'été À Québec") == embed_text("reservation d'ete a quebec")


def test_related_text_is_closer_than_unrelated_text() -> None:
    query = embed_text("changer mon billet")
    related = embed_text("Vous pouvez changer votre billet jusqu'à 24 heures avant le départ.")
    unrelated = embed_text("Les animaux de compagnie voyagent dans la voiture des bagages.")
    assert cosine(query, related) > cosine(query, unrelated)


def test_text_without_a_content_word_is_a_valid_unit_vector_not_zero() -> None:
    vector = embed_text("le la de ??? !!")
    assert math.isclose(sum(v * v for v in vector), 1.0)  # a cosine index rejects the zero vector


# --- cleaning ---


def test_markup_scripts_and_hidden_text_are_removed_but_structure_is_kept() -> None:
    raw = (
        "<h1>Bagages</h1><script>steal()</script><style>p{}</style>"
        "<p>Deux bagages &amp; un sac&nbsp;personnel.</p>"
        "<div style='display: none'>texte caché <div>imbriqué</div></div>"
        "<ul><li>Gratuit</li><li>Sur place</li></ul>"
        "<table><tr><td>Zone</td><td>Prix</td></tr></table>"
        "<!-- commentaire --><p>Fin</p>"
    )
    assert clean_body(raw) == (
        "Bagages\n\nDeux bagages & un sac personnel.\n\n"
        "- Gratuit\n- Sur place\n\nZone | Prix\n\nFin"
    )


def test_unterminated_script_and_data_uris_never_reach_the_text() -> None:
    assert clean_body("Avant <script>alert('x')") == "Avant"
    image = "<img alt='Logo' src='data:image/png;base64," + "A" * 200 + "'>"
    assert clean_body(f"a {image} b") == "a Logo b"


def test_plain_text_is_only_normalised() -> None:
    raw = "a < b  et  3 > 2\r\n\r\n\r\n\r\nligne\x00  deux​"
    assert clean_body(raw) == "a < b et 3 > 2\n\nligne deux"
    assert clean_title("  Changer <b>un</b>\n billet &eacute; ") == "Changer un billet é"
    assert clean_body("<p></p> <br> ") == ""


# --- chunking ---


def words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def test_a_short_body_is_one_chunk() -> None:
    assert split_chunks("un deux\n\ntrois") == ["un deux trois"]
    assert split_chunks(" \n\n ") == []


def test_chunks_respect_the_limit_overlap_and_lose_no_word() -> None:
    body = "\n\n".join([words("a", 100), words("b", 100), words("c", 100), words("d", 700)])
    chunks = split_chunks(body)
    sizes = [len(c.split()) for c in chunks]
    assert max(sizes) <= MAX_WORDS
    assert len(chunks) > 3
    for previous, following in itertools.pairwise(chunks):
        tail = previous.split()[-OVERLAP_WORDS:]
        assert following.split()[:OVERLAP_WORDS] == tail
    seen = {w for chunk in chunks for w in chunk.split()}
    assert seen == set(body.split())


def test_chunks_prefer_paragraph_boundaries() -> None:
    first, second = words("a", 200), words("b", 100)
    chunks = split_chunks(f"{first}\n\n{second}")
    assert chunks[0] == first  # the second paragraph did not fit, so the cut is between them
    assert chunks[1].split()[OVERLAP_WORDS:] == second.split()


def test_overlap_must_leave_room_for_new_words() -> None:
    with pytest.raises(ValueError, match="overlap"):
        split_chunks("a b c", max_words=10, overlap=5)
