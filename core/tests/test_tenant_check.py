"""``tenant check`` without Elasticsearch: the store checks against rows written around the
service's validators, and the command's exit codes and output. The index checks are tested in
``test_elasticsearch_integration.py``."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from aisearch.cli import app as cli_app
from aisearch.db import create_tables, make_engine, make_session_factory, session_scope
from aisearch.errors import NotFoundError
from aisearch.tenants.integrity import Finding, check_store, load_sites
from aisearch.tenants.service import TenantService
from tests.conftest import raw_sql


@contextmanager
def service_of(database: Path) -> Iterator[TenantService]:
    engine = make_engine(f"sqlite:///{database}")
    create_tables(engine)
    try:
        with session_scope(make_session_factory(engine)) as session:
            yield TenantService(session)
    finally:
        engine.dispose()


@pytest.fixture
def database(tmp_path: Path) -> Path:
    """A store with one healthy site, ``demo``."""
    path = tmp_path / "tenants.db"
    with service_of(path) as service:
        service.create_tenant("Demo", slug="demo", allowed_domains=["*.example.com"])
        service.issue_key("demo", "secret")
    return path


def add_site(database: Path, slug: str, domains: object, locales: object, enabled: int = 1) -> None:
    raw_sql(
        database,
        "INSERT INTO tenants (id, slug, name, allowed_domains, locales, enabled, created_at,"
        " updated_at) VALUES (?, ?, 'x', ?, ?, ?, '2026-01-01', '2026-01-01')",
        f"ten_{slug}",
        slug,
        domains,
        locales,
        enabled,
    )


def add_key(database: Path, key_id: str, tenant_id: str, kind: str, key_hash: str) -> None:
    raw_sql(
        database,
        "INSERT INTO api_keys (id, tenant_id, kind, key_hash, created_at)"
        " VALUES (?, ?, ?, ?, '2026-01-01')",
        key_id,
        tenant_id,
        kind,
        key_hash,
    )


def store_findings(database: Path, ref: str | None = None) -> list[Finding]:
    with service_of(database) as service:
        stored = load_sites(service.session, ref)
        return check_store(service.session, stored, orphans=ref is None)


def test_a_healthy_store_has_no_findings(database: Path) -> None:
    assert store_findings(database) == []


def test_what_got_in_around_the_validators_is_reported(database: Path) -> None:
    add_site(database, "Bad_Slug", '["WWW.Example.com", "no host", 5]', '["fr", "de", 1]')
    add_site(database, "shapes", '{"a": 1}', "fr", enabled=0)  # "fr" is not even JSON
    add_site(database, "numbers", 7, "[]", enabled=0)
    add_key(database, "orphan", "ten_gone", "secret", "a" * 64)
    with service_of(database) as service:
        demo_id = service.get_tenant("demo").id
    add_key(database, "badkind", demo_id, "admin", "b" * 64)
    add_key(database, "badhash", demo_id, "public", "LEAKED-VALUE")

    findings = store_findings(database)

    assert Counter((f.code, f.site) for f in findings) == {
        ("slug-invalid", "Bad_Slug"): 1,
        ("domain-invalid", "Bad_Slug"): 3,
        ("locale-invalid", "Bad_Slug"): 2,
        ("no-active-secret", "Bad_Slug"): 1,  # not the disabled sites
        ("domain-invalid", "shapes"): 1,
        ("locale-invalid", "shapes"): 1,
        ("domain-invalid", "numbers"): 1,
        ("locale-invalid", "numbers"): 1,
        ("key-orphan", None): 1,
        ("key-malformed", "demo"): 2,
    }
    assert not any("LEAKED-VALUE" in f.detail or "a" * 64 in f.detail for f in findings)
    # One site: its own findings only, so nothing about keys without a site.
    assert {f.site for f in store_findings(database, "demo")} == {"demo"}
    with pytest.raises(NotFoundError):
        store_findings(database, "nosuch")


def test_an_unreadable_key_date_is_a_finding_and_the_key_does_not_count(database: Path) -> None:
    raw_sql(database, "UPDATE api_keys SET expires_at = '0000-00-00 00:00:00'")
    raw_sql(database, "UPDATE tenants SET locales = '[]'")
    assert [f.code for f in store_findings(database)] == [
        "locale-invalid",
        "key-malformed",
        "no-active-secret",
    ]
    raw_sql(database, "UPDATE api_keys SET expires_at = '2020-01-01 00:00:00.000000'")
    assert [f.code for f in store_findings(database)] == ["locale-invalid", "no-active-secret"]
    raw_sql(database, "UPDATE api_keys SET expires_at = '2999-01-01 00:00:00.000000'")
    assert [f.code for f in store_findings(database)] == ["locale-invalid"]


def test_an_unreadable_site_date_is_a_finding(database: Path) -> None:
    raw_sql(database, "UPDATE tenants SET created_at = '0000-00-00 00:00:00', updated_at = 'soon'")
    assert [(f.code, f.site, f.detail.split()[0]) for f in store_findings(database)] == [
        ("date-invalid", "demo", "created_at"),
        ("date-invalid", "demo", "updated_at"),
    ]


@pytest.fixture
def cli(database: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database}")
    monkeypatch.setenv("INDEX_BACKEND", "fake")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    return CliRunner()


def check(cli: CliRunner, *args: str) -> Result:
    return cli.invoke(cli_app, ["tenant", "check", *args])


def test_warnings_pass_errors_fail_and_json_is_all_of_stdout(
    cli: CliRunner, database: Path
) -> None:
    raw_sql(database, "UPDATE api_keys SET revoked_at = '2026-01-01'")
    warned = check(cli, "--json")
    assert warned.exit_code == 0, warned.output
    assert [f["code"] for f in json.loads(warned.stdout)] == ["no-active-secret"]
    assert "Index checks skipped" in warned.stderr  # the backend cannot be inspected

    raw_sql(database, "UPDATE tenants SET locales = 'oops'")
    failed = check(cli, "demo", "--no-index")
    assert failed.exit_code == 1
    assert "demo  error    locale-invalid" in failed.stdout
    assert "1 error(s), 1 warning(s). Index checks skipped." in failed.stdout


def test_a_damaged_id_cannot_forge_or_hide_a_line_of_the_report(
    cli: CliRunner, database: Path
) -> None:
    add_key(database, "k\n\x1b[2Jé\rdemo", "ten_gone", "secret", "a" * 64)
    result = check(cli, "--no-index")
    assert result.exit_code == 1
    finding, _summary = result.stdout.splitlines()
    assert r"key k\n\x1b[2Jé\rdemo belongs to" in finding


def test_a_missing_database_file_is_an_error_and_is_not_created(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrong = tmp_path / "wrong.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{wrong}")
    result = check(cli, "--no-index", "--json")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "no database file" in result.stderr
    assert not wrong.exists()


def test_a_missing_table_is_an_error_and_is_not_recreated(cli: CliRunner, database: Path) -> None:
    raw_sql(database, "DROP TABLE api_keys")
    result = check(cli, "--no-index", "--json")
    assert (result.exit_code, result.stdout) == (1, "")
    assert "no table api_keys" in result.stderr
    with closing(sqlite3.connect(database)) as connection:
        tables = [name for (name,) in connection.execute("SELECT name FROM sqlite_master")]
    assert "api_keys" not in tables


@pytest.mark.parametrize(
    ("variable", "value", "code", "message"),
    [
        ("ELASTICSEARCH_URL", "http://127.0.0.1:1", 1, "unreachable"),
        ("INDEX_BACKEND", "nosuch", 2, "Unknown index_backend"),
        ("DATABASE_URL", "mysql+pymysql://u:s3cret@127.0.0.1:1/x", 1, "cannot be read"),
        ("DATABASE_URL", "not a url s3cret", 1, "cannot be read"),
    ],
)
def test_a_check_that_cannot_run_is_a_message_not_a_finding(
    cli: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
    code: int,
    message: str,
) -> None:
    monkeypatch.setenv("INDEX_BACKEND", "elasticsearch")
    monkeypatch.setenv(variable, value)
    result = check(cli, "--json")
    assert result.exit_code == code
    assert isinstance(result.exception, SystemExit)  # no traceback
    assert result.stdout == ""  # the logs of the failure too go to stderr
    assert message in result.stderr
    assert "s3cret" not in result.output
