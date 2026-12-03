"""PII redaction of the visitor's query before it reaches an LLM (``docs/governance.md`` section 6).

Pattern-based and deliberately greedy: over-redacting a search phrase costs a little answer
quality, leaking a booking reference or an email address to a provider outside Canada costs far
more. Each match is replaced by a placeholder (``[EMAIL]``, ``[PHONE]``, ``[CARD]``,
``[POSTAL_CODE]``, ``[REFERENCE]``, ``[NUMBER]``) that the prompt tells the model to treat as
"something the visitor typed that is not shown".

Retrieval keeps the original text (it never leaves Tink hosting). Only the LLM prompt and logs
see the redacted form. Fail closed: any error here is a ``redaction_error`` degraded answer, the
caller must not fall back to the raw text.

Proposal values: names are not detected (no entity model, governance section 6 leaves that to the
eval set), and VIA Rail's real booking-number format is still ``TBD`` from the client, so the
"reference" rule is a generic shape (an upper-case token of 6 to 12 letters and digits mixing
both) rather than their format.
"""

from __future__ import annotations

import re

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

# 13 to 19 digits, optionally grouped by single spaces or hyphens: kept only if Luhn-valid.
_CARD_CANDIDATE = re.compile(r"(?<![\d])(?:\d[ -]?){12,18}\d(?![\d])")

# North American numbers (with or without +1, parentheses, dots, spaces, hyphens) and
# international numbers written with a leading + or 00.
_PHONE_NA = re.compile(r"(?<![\w])(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?![\w])")
_PHONE_INTL = re.compile(r"(?<![\w])(?:\+|00)\d{1,3}(?:[\s.-]?\(?\d{1,4}\)?){2,5}(?![\w])")

# Canadian postal code (letters D, F, I, O, Q, U never occur; W and Z not in first position),
# and US ZIP+4. A bare 5-digit ZIP is not matched: it is indistinguishable from a train number.
_POSTAL_CA = re.compile(
    r"(?<![A-Za-z0-9])[ABCEGHJ-NPRSTVXYabceghj-nprstvxy]\d[ABCEGHJ-NPRSTV-Zabceghj-nprstv-z]"
    r"[ -]?\d[ABCEGHJ-NPRSTV-Zabceghj-nprstv-z]\d(?![A-Za-z0-9])"
)
_POSTAL_US = re.compile(r"(?<!\d)\d{5}-\d{4}(?!\d)")

# Booking-style reference: upper-case letters and digits, 6 to 12 characters, at least two of each.
_REFERENCE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Z0-9]{6,12}(?![A-Za-z0-9]))[A-Z0-9]{6,12}")

# Any remaining run of 6 or more digits (ticket, account, identity numbers).
_DIGIT_RUN = re.compile(r"(?<!\d)\d{6,}(?!\d)")


class RedactionError(Exception):
    """The redaction step failed. The caller must not send the original text anywhere."""


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _redact_cards(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group())
        return "[CARD]" if 13 <= len(digits) <= 19 and _luhn_valid(digits) else match.group()

    return _CARD_CANDIDATE.sub(replace, text)


def _redact_references(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group()
        digits = sum(char.isdigit() for char in token)
        return "[REFERENCE]" if 2 <= digits <= len(token) - 2 else token

    return _REFERENCE.sub(replace, text)


def redact_query(text: str) -> str:
    """The query with personal information replaced by placeholders. Raises
    :class:`RedactionError` on any failure (never returns the original on error)."""
    try:
        redacted = _EMAIL.sub("[EMAIL]", text)
        redacted = _redact_cards(redacted)
        redacted = _PHONE_INTL.sub("[PHONE]", redacted)
        redacted = _PHONE_NA.sub("[PHONE]", redacted)
        redacted = _POSTAL_CA.sub("[POSTAL_CODE]", redacted)
        redacted = _POSTAL_US.sub("[POSTAL_CODE]", redacted)
        redacted = _redact_references(redacted)
        redacted = _DIGIT_RUN.sub("[NUMBER]", redacted)
    except Exception as exc:  # pragma: no cover - re cannot realistically fail on a str
        raise RedactionError("Query redaction failed.") from exc
    return redacted
