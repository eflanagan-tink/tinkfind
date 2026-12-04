"""Admin CLI for local use: ``python -m aisearch.cli --help``.

Does what the admin API does, straight on the tenant database. Key plaintexts are printed once,
at creation or rotation. Needs the same configuration as the app (``../.env``), including the
non-local admin password guard.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from aisearch.config import Settings, load_settings
from aisearch.db import create_tables, make_engine, make_session_factory, session_scope, utcnow
from aisearch.errors import AppError, ConfigError
from aisearch.models import SUPPORTED_LOCALES
from aisearch.tenants.models import Tenant
from aisearch.tenants.service import IssuedKey, TenantService

app = typer.Typer(help="Manage AI Search tenants and API keys.", no_args_is_help=True)
tenant_app = typer.Typer(help="Tenants (one per site).", no_args_is_help=True)
key_app = typer.Typer(help="API keys.", no_args_is_help=True)
app.add_typer(tenant_app, name="tenant")
app.add_typer(key_app, name="key")

KeyKindOption = Annotated[str, typer.Argument(help="secret or public")]


@contextmanager
def _service() -> Iterator[TenantService]:
    """A tenant service in one committed transaction; errors become a message and exit code 1."""
    try:
        settings = load_settings()
        engine = make_engine(settings.database_url)
        if settings.is_local:
            create_tables(engine)
        with session_scope(make_session_factory(engine)) as session:
            yield TenantService(session)
    except (AppError, ConfigError) as exc:
        typer.secho(f"Error: {getattr(exc, 'detail', None) or exc}", fg=typer.colors.RED, err=True)
        extra = getattr(exc, "extra", {}).get("errors")
        for item in extra or []:
            typer.secho(f"  {item['pointer']}: {item['detail']}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc


def _kind(value: str) -> str:
    if value not in ("secret", "public"):
        raise typer.BadParameter("must be 'secret' or 'public'")
    return value


def _show_key(issued: IssuedKey) -> None:
    typer.echo(f"{issued.kind} key {issued.key_id}:")
    typer.secho(f"  {issued.plaintext}", bold=True)
    typer.secho(
        "  Shown once. It is stored hashed and cannot be read back.", fg=typer.colors.YELLOW
    )


def _show_tenant(tenant: Tenant) -> None:
    status = "enabled" if tenant.enabled else "DISABLED"
    typer.echo(f"{tenant.id}  {tenant.slug}  ({status})  {tenant.name}")
    typer.echo(f"  domains: {', '.join(tenant.allowed_domains) or '-'}")
    typer.echo(f"  locales: {', '.join(tenant.locales)}")
    now = utcnow()
    for key in tenant.keys:
        state = "active" if key.is_active(now) else "revoked/expired"
        typer.echo(f"  key {key.id}  {key.kind:<6}  {state}  created {key.created_at:%Y-%m-%d}")


@app.command("init-db")
def init_db() -> None:
    """Create the tenant tables (the app does this itself only with APP_ENV=local)."""
    try:
        settings = load_settings()
    except ConfigError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from exc
    create_tables(make_engine(settings.database_url))
    typer.echo("Tables are in place.")


@tenant_app.command("create")
def tenant_create(
    name: Annotated[str, typer.Argument(help="Display name of the site")],
    domain: Annotated[
        list[str] | None,
        typer.Option(
            "--domain", "-d", help="Registered domain (repeat). '*.example.com' = subdomains"
        ),
    ] = None,
    locale: Annotated[
        list[str] | None,
        typer.Option("--locale", "-l", help="Locale (repeat); default all"),
    ] = None,
    slug: Annotated[str | None, typer.Option(help="URL-safe id; default from the name")] = None,
    public_key: Annotated[
        bool, typer.Option("--public-key", help="Also issue a search-only public key")
    ] = False,
) -> None:
    """Create a site and issue its secret key (and, with --public-key, a public key)."""
    with _service() as service:
        tenant = service.create_tenant(
            name, slug=slug, allowed_domains=domain or [], locales=locale or None
        )
        secret = service.issue_key(tenant.id, "secret")
        public = service.issue_key(tenant.id, "public") if public_key else None
        _show_tenant(tenant)
        _show_key(secret)
        if public:
            _show_key(public)


@tenant_app.command("list")
def tenant_list() -> None:
    """List sites and the state of their keys (never the keys themselves)."""
    with _service() as service:
        tenants = service.list_tenants()
        if not tenants:
            typer.echo("No sites yet. Create one with: tenant create NAME --domain example.com")
        for tenant in tenants:
            _show_tenant(tenant)


@tenant_app.command("update")
def tenant_update(
    ref: Annotated[str, typer.Argument(help="Site id or slug")],
    domain: Annotated[
        list[str] | None, typer.Option("--domain", "-d", help="Replace the domains")
    ] = None,
    locale: Annotated[
        list[str] | None, typer.Option("--locale", "-l", help="Replace the locales")
    ] = None,
    enabled: Annotated[bool | None, typer.Option("--enabled/--disabled")] = None,
) -> None:
    """Change a site's domains, locales or enabled state."""
    with _service() as service:
        tenant = service.update_tenant(ref, allowed_domains=domain, locales=locale, enabled=enabled)
        _show_tenant(tenant)


@key_app.command("issue")
def key_issue(ref: str, kind: KeyKindOption) -> None:
    """Issue an additional key for a site."""
    with _service() as service:
        _show_key(service.issue_key(ref, _kind(kind)))  # type: ignore[arg-type]


@key_app.command("rotate")
def key_rotate(
    ref: str,
    kind: KeyKindOption,
    grace_minutes: Annotated[
        int, typer.Option(help="Keep the old keys working this long (default: revoke now)")
    ] = 0,
) -> None:
    """Issue a new key and retire the current ones of that kind."""
    with _service() as service:
        _show_key(
            service.rotate_key(ref, _kind(kind), grace_seconds=grace_minutes * 60)  # type: ignore[arg-type]
        )


@key_app.command("revoke")
def key_revoke(ref: str, key_id: str) -> None:
    """Revoke one key by its id (the part after the prefix, e.g. 1a2b3c4d5e6f)."""
    with _service() as service:
        service.revoke_key(ref, key_id)
        typer.echo(f"Revoked {key_id}.")


DEFAULT_KEY_ENV = "AISEARCH_SITE_KEY"


def _fail(message: str, code: int = 1) -> typer.Exit:
    typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _secret_key(key_env: str, key_file: Path | None) -> str:
    """The site's secret key from a file or an environment variable, never from argv."""
    if key_file is not None:
        try:
            value = key_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise _fail(f"Cannot read the key file: {exc.strerror}.", 2) from exc
        source = f"file {key_file}"
    else:
        value = os.environ.get(key_env, "").strip()
        source = f"environment variable {key_env}"
    if not value:
        raise _fail(f"No site key: {source} is empty or unset.", 2)
    return value


@app.command("crawl")
def crawl(
    site: Annotated[str, typer.Option(help="Site slug (names the run in logs and the output)")],
    base_url: Annotated[str, typer.Option(help="Site root, e.g. https://www.example.com/")],
    since: Annotated[
        str | None,
        typer.Option(help="Incremental: only pages changed after this ISO time. Never completes"),
    ] = None,
    core_url: Annotated[
        str, typer.Option(envvar="AISEARCH_CORE_URL", help="Core service URL")
    ] = "http://127.0.0.1:8000",
    key_env: Annotated[
        str, typer.Option(help="Environment variable holding the site's secret key")
    ] = DEFAULT_KEY_ENV,
    key_file: Annotated[
        Path | None, typer.Option(help="File holding the secret key (used instead of key-env)")
    ] = None,
    allowed_host: Annotated[
        list[str] | None,
        typer.Option(help="Extra host to crawl (repeat); the base host is implied"),
    ] = None,
    sitemap_url: Annotated[
        list[str] | None,
        typer.Option(help="Sitemap URL (repeat); default: robots.txt, then /sitemap.xml"),
    ] = None,
    locale: Annotated[
        list[str] | None, typer.Option(help="Locale to keep (repeat); default: all supported")
    ] = None,
    default_locale: Annotated[
        str | None, typer.Option(help="Locale for pages that declare none")
    ] = None,
    type_rule: Annotated[
        list[str] | None,
        typer.Option(help="'<path regex>=<type>' (repeat, first match wins); default type: page"),
    ] = None,
    max_pages: Annotated[
        int | None, typer.Option(min=1, help="Default: CRAWLER_MAX_PAGES, else 5000")
    ] = None,
    concurrency: Annotated[
        int | None, typer.Option(min=1, max=32, help="Default: CRAWLER_CONCURRENCY, else 4")
    ] = None,
    delay: Annotated[
        float | None,
        typer.Option(
            min=0,
            help="Seconds between requests to one host. Default: CRAWLER_DELAY_SECONDS, else 0.5",
        ),
    ] = None,
    timeout: Annotated[
        float | None, typer.Option(min=1, help="Seconds per request. Default 20")
    ] = None,
    batch_size: Annotated[int, typer.Option(min=1, max=500)] = 200,
    generation: Annotated[
        str | None, typer.Option(help="Generation id (default: UTC time)")
    ] = None,
    max_error_ratio: Annotated[
        float, typer.Option(min=0, max=1, help="Skip completing if more pages than this failed")
    ] = 0.05,
    dry_run: Annotated[
        Path | None,
        typer.Option(help="Write the documents as JSONL to this file instead of pushing"),
    ] = None,
    allow_insecure_http: Annotated[
        bool, typer.Option(help="Allow the key over plain http to a non-local core")
    ] = False,
) -> None:
    """Crawl a site through its sitemap and index it in the core.

    A full crawl sends every page under one generation, then completes it, which deletes
    what the crawl did not see. With --since, only changed pages are sent and nothing is
    deleted. Needs the site's secret key (AISEARCH_SITE_KEY or --key-file) unless --dry-run.
    """
    from aisearch.connectors.push import CoreClient, CoreError, new_generation, run_crawl
    from aisearch.connectors.sitemap import CrawlConfig, SitemapConnector
    from aisearch.extract.dates import parse_timestamp
    from aisearch.extract.html import TypeRule
    from aisearch.logconfig import configure_logging
    from aisearch.models import SiteRef
    from aisearch.net import check_core_url

    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    since_at: datetime | None = None
    if since is not None:
        since_at = parse_timestamp(since)
        if since_at is None:
            raise _fail("--since must be an ISO 8601 date or time.", 2)
    try:
        rules = tuple(TypeRule.parse(text) for text in type_rule or [])
        config = CrawlConfig.from_settings(
            Settings(),  # not load_settings(): crawling needs no admin password
            base_url=base_url,
            allowed_hosts=frozenset(h.strip().lower() for h in allowed_host or []) or None,
            sitemap_urls=tuple(sitemap_url or []) or None,
            locales=tuple(locale or SUPPORTED_LOCALES),
            default_locale=default_locale,
            type_rules=rules,
            concurrency=concurrency,
            delay_seconds=delay,
            timeout_seconds=timeout,
            max_pages=max_pages,
        )
        client_url = (
            None if dry_run else check_core_url(core_url, allow_insecure=allow_insecure_http)
        )
    except (ValueError, ConfigError) as exc:  # bad options, check_core_url, bad settings
        raise _fail(str(exc), 2) from exc
    secret = None if dry_run else _secret_key(key_env, key_file)

    async def main() -> None:
        connector = SitemapConnector(config)
        core = CoreClient(client_url, secret) if client_url and secret else None
        run_id = generation or new_generation(incremental=since_at is not None)
        site_ref = SiteRef(tenant_id=site, slug=site, index_alias="", locales=config.locales)
        try:
            summary = await run_crawl(
                connector,
                site_ref,
                core=core,
                generation=run_id,
                since=since_at,
                batch_size=batch_size,
                dry_run_path=dry_run,
                max_error_ratio=max_error_ratio,
            )
        except CoreError as exc:
            raise _fail(str(exc)) from exc
        finally:
            await connector.aclose()
            if core is not None:
                await core.aclose()
        typer.echo(
            f"generation {summary.generation}: {summary.documents} documents"
            + (
                f" written to {dry_run}"
                if dry_run
                else f", {summary.batches} batches, "
                f"{summary.accepted} accepted, {summary.rejected} rejected"
            )
        )
        if summary.counts:
            typer.echo("  " + ", ".join(f"{k}={v}" for k, v in summary.counts.items()))
        if summary.completed:
            typer.echo(f"  completed: {summary.deleted} stale documents deleted")
        else:
            typer.secho(
                "  not completed (nothing deleted): " + "; ".join(summary.not_completed),
                fg=typer.colors.YELLOW if since_at or dry_run else typer.colors.RED,
            )

    asyncio.run(main())


DEFAULT_DB_CREDENTIAL_ENV = "DRUPAL_DB_PASSWORD"


@app.command("drupal-import")
def drupal_import(
    site: Annotated[str, typer.Option(help="Site slug (names the run in logs and the output)")],
    base_url: Annotated[
        str,
        typer.Option(help="Public site root for the document URLs, e.g. https://www.example.com"),
    ],
    db_url: Annotated[
        str,
        typer.Option(
            envvar="DRUPAL_DB_URL",
            help="mysql://user@host:port/database (no password: see --db-password-env)",
        ),
    ],
    db_password_env: Annotated[
        str, typer.Option(help="Environment variable holding the database password")
    ] = DEFAULT_DB_CREDENTIAL_ENV,
    bundle: Annotated[
        list[str] | None,
        typer.Option(
            help=(
                "Content type to read (repeat); default: every mapped type but text and "
                "webform. Leaving a default type out means nothing is deleted"
            )
        ),
    ] = None,
    locale: Annotated[
        list[str] | None, typer.Option(help="Locale to keep (repeat); default: all supported")
    ] = None,
    since: Annotated[
        str | None,
        typer.Option(
            help="Incremental: only translations changed after this ISO time. Never completes"
        ),
    ] = None,
    core_url: Annotated[
        str, typer.Option(envvar="AISEARCH_CORE_URL", help="Core service URL")
    ] = "http://127.0.0.1:8000",
    key_env: Annotated[
        str, typer.Option(help="Environment variable holding the site's secret key")
    ] = DEFAULT_KEY_ENV,
    key_file: Annotated[
        Path | None, typer.Option(help="File holding the secret key (used instead of key-env)")
    ] = None,
    batch_size: Annotated[int, typer.Option(min=1, max=500)] = 200,
    generation: Annotated[
        str | None, typer.Option(help="Generation id (default: UTC time)")
    ] = None,
    max_error_ratio: Annotated[
        float, typer.Option(min=0, max=1, help="Skip completing if more nodes than this failed")
    ] = 0.05,
    dry_run: Annotated[
        Path | None,
        typer.Option(help="Write the documents as JSONL to this file instead of pushing"),
    ] = None,
    allow_insecure_http: Annotated[
        bool, typer.Option(help="Allow the key over plain http to a non-local core")
    ] = False,
) -> None:
    """Read a Drupal site's published, anonymous-accessible content from its database and index it.

    Strictly read-only (a read-only session, SELECT only, content tables only). A full import
    sends every translation under one generation, then completes it, which deletes what the
    import did not see. With --since, --bundle or --locale nothing is deleted. Needs the site's
    secret key (AISEARCH_SITE_KEY or --key-file) unless --dry-run, and the database password in
    DRUPAL_DB_PASSWORD (never an argument).
    """
    from aisearch.connectors.drupal_db import (
        DEFAULT_BUNDLES,
        DbSettings,
        DrupalDbConfig,
        DrupalDbConnector,
        PyMySqlDatabase,
    )
    from aisearch.connectors.push import CoreClient, CoreError, new_generation, run_crawl
    from aisearch.extract.dates import parse_timestamp
    from aisearch.logconfig import configure_logging
    from aisearch.models import SiteRef
    from aisearch.net import check_core_url

    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    since_at: datetime | None = None
    if since is not None:
        since_at = parse_timestamp(since)
        if since_at is None:
            raise _fail("--since must be an ISO 8601 date or time.", 2)
    try:
        config = DrupalDbConfig(
            base_url=base_url,
            bundles=tuple(bundle or DEFAULT_BUNDLES),
            locales=tuple(locale or SUPPORTED_LOCALES),
        )
        db_settings = DbSettings.from_url(db_url, os.environ.get(db_password_env, "").strip())
        client_url = (
            None if dry_run else check_core_url(core_url, allow_insecure=allow_insecure_http)
        )
    except (ValueError, ConfigError) as exc:  # bad options, check_core_url, bad URL
        raise _fail(str(exc), 2) from exc
    secret = None if dry_run else _secret_key(key_env, key_file)

    async def main() -> None:
        connector = DrupalDbConnector(config, lambda: PyMySqlDatabase(db_settings))
        core = CoreClient(client_url, secret) if client_url and secret else None
        run_id = generation or new_generation(incremental=since_at is not None)
        site_ref = SiteRef(tenant_id=site, slug=site, index_alias="", locales=config.locales)
        try:
            summary = await run_crawl(
                connector,
                site_ref,
                core=core,
                generation=run_id,
                since=since_at,
                batch_size=batch_size,
                dry_run_path=dry_run,
                max_error_ratio=max_error_ratio,
            )
        except CoreError as exc:
            raise _fail(str(exc)) from exc
        except Exception as exc:  # the driver's errors: say what failed, never echo settings
            raise _fail(f"Reading the Drupal database failed ({type(exc).__name__}).") from exc
        finally:
            if core is not None:
                await core.aclose()
        typer.echo(
            f"generation {summary.generation}: {summary.documents} documents"
            + (
                f" written to {dry_run}"
                if dry_run
                else f", {summary.batches} batches, "
                f"{summary.accepted} accepted, {summary.rejected} rejected"
            )
        )
        if summary.counts:
            typer.echo("  " + ", ".join(f"{k}={v}" for k, v in summary.counts.items()))
        if summary.completed:
            typer.echo(f"  completed: {summary.deleted} stale documents deleted")
        else:
            typer.secho(
                "  not completed (nothing deleted): " + "; ".join(summary.not_completed),
                fg=typer.colors.YELLOW if since_at or dry_run else typer.colors.RED,
            )

    asyncio.run(main())


if __name__ == "__main__":
    app()
