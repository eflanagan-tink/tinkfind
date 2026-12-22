"""API key format, hashing and verification.

A key looks like ``aisk_<id>.<secret>`` (secret site key) or ``aipk_<id>.<secret>``
(search-only public key). ``id`` is 12 random hex characters, stored in clear as
the lookup handle. ``secret`` is 256 random bits; only its SHA-256 is stored. A
fast hash is right here (unlike for passwords) because the secret is
high-entropy and random, so there is nothing to brute-force or look up in a
table. The plaintext is shown once, at creation, and cannot be recovered.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from typing import Literal

KeyKind = Literal["secret", "public"]

_PREFIX_BY_KIND: dict[KeyKind, str] = {"secret": "aisk", "public": "aipk"}
_KIND_BY_PREFIX: dict[str, KeyKind] = {v: k for k, v in _PREFIX_BY_KIND.items()}
_KEY_PATTERN = re.compile(r"^(aisk|aipk)_([0-9a-f]{12})\.([A-Za-z0-9_-]{43})$")
_MAX_KEY_LENGTH = 80
_KEY_HASH = re.compile(r"[0-9a-f]{64}")

# Compared against when a key id is unknown, so a miss costs the same as a bad secret.
_DUMMY_HASH = hashlib.sha256(b"aisearch-dummy").hexdigest()


@dataclass(frozen=True, slots=True)
class ParsedKey:
    kind: KeyKind
    key_id: str
    secret: str


@dataclass(frozen=True, slots=True)
class GeneratedKey:
    plaintext: str  # show once, never store
    key_id: str
    key_hash: str
    kind: KeyKind


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def is_key_hash(value: object) -> bool:
    """Whether ``value`` has the shape of what :func:`hash_secret` returns."""
    return isinstance(value, str) and _KEY_HASH.fullmatch(value) is not None


def generate_key(kind: KeyKind) -> GeneratedKey:
    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    return GeneratedKey(
        plaintext=f"{_PREFIX_BY_KIND[kind]}_{key_id}.{secret}",
        key_id=key_id,
        key_hash=hash_secret(secret),
        kind=kind,
    )


def parse_key(raw: str | None) -> ParsedKey | None:
    """Split a presented key into kind, id and secret; None if it is not shaped like a key."""
    if not raw or len(raw) > _MAX_KEY_LENGTH:
        return None
    match = _KEY_PATTERN.match(raw)
    if match is None:
        return None
    prefix, key_id, secret = match.groups()
    return ParsedKey(kind=_KIND_BY_PREFIX[prefix], key_id=key_id, secret=secret)


def verify_secret(secret: str, stored_hash: str | None) -> bool:
    """Constant-time check. Pass ``None`` for an unknown id to spend the same time."""
    return hmac.compare_digest(hash_secret(secret), stored_hash or _DUMMY_HASH) and bool(
        stored_hash
    )
