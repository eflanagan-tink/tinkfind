"""PII redaction of the query before it reaches the LLM (governance section 6)."""

from __future__ import annotations

import pytest

from aisearch.redaction import redact_query


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("écrire à marie.tremblay+via@example.co.uk svp", "écrire à [EMAIL] svp"),
        ("appelez le 514-555-0199 ou (418) 555 0100", "appelez le [PHONE] ou [PHONE]"),
        ("mon numéro +1 613 555 0123", "mon numéro [PHONE]"),
        ("call +33 1 23 45 67 89 now", "call [PHONE] now"),
        ("je suis au H2X 1Y4 et lui à k1a0b1", "je suis au [POSTAL_CODE] et lui à [POSTAL_CODE]"),
        ("zip 90210-1234", "zip [POSTAL_CODE]"),
        ("carte 4111 1111 1111 1111 refusée", "carte [CARD] refusée"),
        ("réservation X7K9QP annulée", "réservation [REFERENCE] annulée"),
        ("billet 20261203999 remboursement", "billet [NUMBER] remboursement"),
    ],
)
def test_personal_data_is_replaced_by_placeholders(query: str, expected: str) -> None:
    assert redact_query(query) == expected


@pytest.mark.parametrize(
    "query",
    [
        "changer mon billet",
        "train 15 Montréal Toronto",
        "horaires du 3 décembre 2026",
        "WIFI à bord",  # upper case but no digits: not a reference
        "bagages 23 kg max",
    ],
)
def test_ordinary_search_text_is_left_alone(query: str) -> None:
    assert redact_query(query) == query


def test_a_digit_group_that_fails_the_luhn_check_is_not_called_a_card() -> None:
    assert "[CARD]" not in redact_query("1234 5678 9012 3456")


def test_the_original_value_never_survives_in_a_mixed_query() -> None:
    query = "marie@example.com 514 555 0199 H2X1Y4 4111111111111111 AB12CD34 998877665"
    redacted = redact_query(query)
    for secret in ("marie", "514", "H2X", "4111", "AB12CD34", "998877665"):
        assert secret not in redacted
