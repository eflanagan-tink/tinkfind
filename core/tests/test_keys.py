"""API key format, hashing and the lifecycle rules (rotate, revoke, expire)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from aisearch.db import session_scope, utcnow
from aisearch.errors import ValidationProblem
from aisearch.tenants.keys import generate_key, hash_secret, parse_key, verify_secret
from aisearch.tenants.models import ApiKey
from aisearch.tenants.service import TenantService
from tests.conftest import TenantKeys, services_of


def test_generated_key_round_trips_and_only_its_hash_is_kept() -> None:
    generated = generate_key("secret")
    parsed = parse_key(generated.plaintext)
    assert parsed is not None
    assert (parsed.kind, parsed.key_id) == ("secret", generated.key_id)
    assert hash_secret(parsed.secret) == generated.key_hash
    assert parsed.secret not in generated.key_hash
    assert verify_secret(parsed.secret, generated.key_hash)


def test_wrong_secret_or_unknown_key_does_not_verify() -> None:
    generated = generate_key("public")
    assert not verify_secret("x" * 43, generated.key_hash)
    assert not verify_secret("x" * 43, None)  # unknown key id


@pytest.mark.parametrize(
    "raw",
    ["", "aisk_abc", "aisk_0123456789ab.short", "zzzz_0123456789ab." + "a" * 43, "a" * 200, None],
)
def test_malformed_keys_do_not_parse(raw: str | None) -> None:
    assert parse_key(raw) is None


def test_public_and_secret_keys_are_told_apart_by_prefix() -> None:
    assert generate_key("secret").plaintext.startswith("aisk_")
    assert generate_key("public").plaintext.startswith("aipk_")


def test_database_holds_no_plaintext(app: FastAPI, tenant: TenantKeys) -> None:
    with session_scope(services_of(app).session_factory) as session:
        rows = session.scalars(select(ApiKey)).all()
    stored = " ".join(f"{row.id} {row.key_hash}" for row in rows)
    for plaintext in (tenant.secret, tenant.public):
        secret_part = plaintext.split(".", 1)[1]
        assert secret_part not in stored


def test_rotate_retires_old_key_immediately_or_after_grace(
    app: FastAPI, tenant: TenantKeys
) -> None:
    with session_scope(services_of(app).session_factory) as session:
        service = TenantService(session)
        old = parse_key(tenant.secret)
        assert old is not None
        assert service.resolve_key(old) is not None

        new = service.rotate_key(tenant.slug, "secret")
        assert service.resolve_key(old) is None
        new_parsed = parse_key(new.plaintext)
        assert new_parsed is not None
        assert service.resolve_key(new_parsed) is not None

        graced = service.rotate_key(tenant.slug, "secret", grace_seconds=600)
        assert service.resolve_key(new_parsed) is not None  # still inside its grace period
        later = utcnow() + timedelta(seconds=601)
        assert service.resolve_key(new_parsed, now=later) is None
        graced_parsed = parse_key(graced.plaintext)
        assert graced_parsed is not None
        assert service.resolve_key(graced_parsed, now=later) is not None


def test_rotating_one_kind_leaves_the_other_alone(app: FastAPI, tenant: TenantKeys) -> None:
    with session_scope(services_of(app).session_factory) as session:
        service = TenantService(session)
        service.rotate_key(tenant.slug, "public")
        secret = parse_key(tenant.secret)
        assert secret is not None
        assert service.resolve_key(secret) is not None


def test_revoked_key_stops_working(app: FastAPI, tenant: TenantKeys) -> None:
    parsed = parse_key(tenant.public)
    assert parsed is not None
    with session_scope(services_of(app).session_factory) as session:
        service = TenantService(session)
        service.revoke_key(tenant.slug, parsed.key_id)
        assert service.resolve_key(parsed) is None


def test_a_key_of_the_wrong_kind_prefix_is_rejected(app: FastAPI, tenant: TenantKeys) -> None:
    # Same id and secret, but claiming to be the other kind.
    secret_part = tenant.secret.split(".", 1)[1]
    key_id = tenant.secret.split("_", 1)[1].split(".", 1)[0]
    forged = parse_key(f"aipk_{key_id}.{secret_part}")
    assert forged is not None
    with session_scope(services_of(app).session_factory) as session:
        assert TenantService(session).resolve_key(forged) is None


def test_domains_are_normalised_and_bad_ones_refused(app: FastAPI) -> None:
    with session_scope(services_of(app).session_factory) as session:
        service = TenantService(session)
        created = service.create_tenant(
            "Other",
            allowed_domains=["HTTPS://WWW.Example.org/path", "*.Example.org", "example.org"],
        )
        assert created.allowed_domains == ["*.example.org", "example.org", "www.example.org"]
        with pytest.raises(ValidationProblem):
            service.create_tenant("Bad", allowed_domains=["not a domain"])
