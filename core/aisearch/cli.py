"""Admin CLI for local use: ``python -m aisearch.cli --help``.

Does what the admin API does, straight on the tenant database. Key plaintexts are printed once,
at creation or rotation. Needs the same configuration as the app (``../.env``), including the
non-local admin password guard.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Protocol

import typer
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from aisearch.config import Settings, load_settings
from aisearch.db import (
    create_tables,
    make_engine,
    make_session_factory,
    missing_tables,
    session_scope,
    sqlite_file,
    utcnow,
)
from aisearch.errors import AppError, ConfigError
from aisearch.interfaces import Inspectable, Reindexable
from aisearch.models import SUPPORTED_LOCALES, SiteRef
from aisearch.tenants.models import Tenant
from aisearch.tenants.service import IssuedKey, TenantService

if TYPE_CHECKING:
    from aisearch.connectors.base import ReportingConnector
    from aisearch.connectors.push import CrawlSummary

app = typer.Typer(help="Manage AI Search tenants and API keys.", no_args_is_help=True)
tenant_app = typer.Typer(help="Tenants (one per site).", no_args_is_help=True)
key_app = typer.Typer(help="API keys.", no_args_is_help=True)
index_app = typer.Typer(
    help="Move a site's index to another embedding model (see 'reembed' and 'switch-alias').",
    no_args_is_help=True,
)
app.add_typer(tenant_app, name="tenant")
app.add_typer(key_app, name="key")
app.add_typer(index_app, name="index")

KeyKindOption = Annotated[str, typer.Argument(help="secret or public")]


def _unreadable(exc: Exception) -> typer.Exit:
    # Only the kind of error: its text can quote the URL.
    return _fail(f"The tenant database cannot be read ({type(exc).__name__}).")


def _existing_engine(url: str) -> Engine:
    """An engine on a database that is already there, for a command that must create nothing."""
    try:
        path = sqlite_file(url)
        if path is not None and not path.is_file():
            raise _fail(f"There is no database file {path.resolve()} (see DATABASE_URL).")
        engine = make_engine(url)
        missing = missing_tables(engine)
    # ImportError: no driver for the URL. ValueError: a URL that cannot be parsed.
    except (SQLAlchemyError, ImportError, ValueError) as exc:
        raise _unreadable(exc) from None
    if missing:
        raise _fail(f"The database has no table {', '.join(missing)} ('init-db' creates them).")
    return engine


@contextmanager
def _service(*, read_only: bool = False) -> Iterator[TenantService]:
    """A tenant service in one committed transaction; errors become a message and exit code 1.
    With ``read_only`` nothing is created, and a database failure is such a message too."""
    try:
        settings = load_settings()
        if read_only:
            engine = _existing_engine(settings.database_url)
        else:
            engine = make_engine(settings.database_url)
            if settings.is_local:
                create_tables(engine)
        try:
            with session_scope(make_session_factory(engine)) as session:
                yield TenantService(session)
        except SQLAlchemyError as exc:
            if not read_only:
                raise
            raise _unreadable(exc) from None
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


def _printable(text: str) -> str:
    """``text`` with its control characters escaped: a damaged id quoted in a finding must not
    move the cursor, or start a line that passes for another finding."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


@tenant_app.command("check")
def tenant_check(
    site: Annotated[
        str | None, typer.Argument(help="Site id or slug; default: every site, and what has none")
    ] = None,
    no_index: Annotated[
        bool, typer.Option("--no-index", help="Check the tenant database only")
    ] = False,
    chunks: Annotated[
        bool, typer.Option("--chunks", help="Also check every indexed chunk (reads everything)")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the findings as JSON")] = False,
) -> None:
    """Check the integrity of the tenant data and of the site indexes. Repairs and creates
    nothing.

    Exit code 0: clean, or warnings only. 1: an error finding, or the check could not run (no
    such site, or the database or Elasticsearch cannot be read). 2: the index configuration is
    unusable (an unknown INDEX_BACKEND or EMBEDDER).
    """
    from aisearch import registry
    from aisearch.logconfig import configure_logging
    from aisearch.tenants.integrity import check_indexes, check_store, load_sites, site_refs

    # Logs go to stderr: stdout is the report.
    configure_logging(os.environ.get("LOG_LEVEL", "WARNING"), stream=sys.stderr)
    with _service(read_only=True) as service:
        settings = load_settings()
        stored = load_sites(service.session, site)
        findings = check_store(service.session, stored, orphans=site is None)
        sites = site_refs(stored, settings.index_prefix)

    if no_index:
        skipped: str | None = "--no-index"
    else:
        try:
            backend = registry.create_index_backend(settings)
            model_version = registry.embedder_model_version(settings)
        except ConfigError as exc:
            raise _fail(str(exc), 2) from exc

        async def main() -> str | None:
            """Add the index findings; the reason when the backend cannot be checked."""
            async with _index_run(backend):
                if not isinstance(backend, Inspectable):
                    return "they need INDEX_BACKEND=elasticsearch"
                findings.extend(
                    await check_indexes(
                        backend,
                        sites,
                        settings.index_prefix,
                        model_version,
                        chunks=chunks,
                        orphans=site is None,
                    )
                )
            return None

        skipped = asyncio.run(main())

    findings.sort(key=lambda finding: finding.site or "")
    errors = sum(finding.severity == "error" for finding in findings)
    if skipped:
        typer.secho(f"Index checks skipped: {skipped}.", fg=typer.colors.YELLOW, err=True)
    if as_json:
        typer.echo(json.dumps([asdict(finding) for finding in findings], indent=2))
    else:
        for finding in findings:
            typer.secho(
                f"{_printable(finding.site or '-')}  {finding.severity:<7}  "
                f"{finding.code}  {_printable(finding.detail)}",
                fg=typer.colors.RED if finding.severity == "error" else typer.colors.YELLOW,
            )
        typer.echo(
            f"{len(sites)} site(s) checked: {errors} error(s), {len(findings) - errors} warning(s)."
            + (" Index checks skipped." if skipped else "")
        )
    if errors:
        raise typer.Exit(1)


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


def _index_site(ref: str) -> tuple[Settings, SiteRef, Reindexable]:
    """The site and the index backend an ``index`` command works on."""
    from aisearch import registry

    with _service() as service:
        settings = load_settings()
        tenant = service.get_tenant(ref)
        site = SiteRef.from_tenant(tenant, settings.index_prefix)
        backend = registry.create_index_backend(settings)
    if not isinstance(backend, Reindexable):
        raise _fail("The index commands need INDEX_BACKEND=elasticsearch.", 2)
    return settings, site, backend


class _Closeable(Protocol):
    async def aclose(self) -> None: ...


@asynccontextmanager
async def _index_run(backend: _Closeable) -> AsyncIterator[None]:
    """The index work of a command (``index``, ``tenant check``): a re-index, index or
    configuration error (a bad EMBEDDER, a missing ``ml`` extra) becomes a message and exit code
    1, and the backend is closed whatever happens."""
    from aisearch.reembed import ReindexError

    try:
        yield
    except ReindexError as exc:
        raise _fail(str(exc)) from exc
    except (AppError, ConfigError) as exc:
        raise _fail(getattr(exc, "detail", None) or str(exc)) from exc
    finally:
        await backend.aclose()


@index_app.command("reembed")
def index_reembed(
    site: Annotated[str, typer.Argument(help="Site id or slug")],
    batch_size: Annotated[int, typer.Option(min=1, max=500, help="Chunks read per step")] = 64,
) -> None:
    """Re-embed a site with the configured EMBEDDER into a new index (the alias is not touched).

    Creates <alias>-v1-<model_version> beside the live index, then reads every chunk of the live
    index, embeds it with EMBEDDER and writes it to the new index. The site keeps answering from
    the old index. Run it as often as needed (a repeat replaces), then 'index switch-alias'.
    """
    from aisearch import registry
    from aisearch.logconfig import configure_logging
    from aisearch.reembed import reembed_site

    configure_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    settings, site_ref, backend = _index_site(site)

    async def main() -> None:
        last = time.monotonic()

        def progress(chunks: int) -> None:
            nonlocal last
            if time.monotonic() - last >= 10:
                last = time.monotonic()
                typer.echo(f"  {chunks} chunks")

        async with _index_run(backend):
            embedder = registry.create_embedder(settings)
            try:
                await embedder.warmup()
                result = await reembed_site(
                    backend, embedder, site_ref, batch_size=batch_size, progress=progress
                )
            finally:
                await embedder.aclose()
        typer.echo(
            f"{result.chunks} chunks of {result.source_index} embedded with "
            f"{result.model_version} into {result.target_index}."
        )
        typer.echo(
            "Next: stop writes, set EMBEDDER on every API node, then "
            f"'index switch-alias {site}' and restart the nodes."
        )

    asyncio.run(main())


@index_app.command("switch-alias")
def index_switch_alias(
    site: Annotated[str, typer.Argument(help="Site id or slug")],
    model_version: Annotated[
        str | None,
        typer.Option(help="Index to switch to, by model version. Default: the EMBEDDER's"),
    ] = None,
    force: Annotated[
        bool, typer.Option(help="Switch even if the new index holds fewer chunks than the live one")
    ] = False,
) -> None:
    """Point a site's alias at its index of another embedding model (atomic).

    Forward: after 'index reembed'. Back: --model-version of the old index (it is kept). Stop
    writes first and restart every API node with the matching EMBEDDER, or a node that still runs
    the old one will keep writing its vectors into the new index.
    """
    from aisearch import registry
    from aisearch.reembed import switch_site

    settings, site_ref, backend = _index_site(site)

    async def main() -> None:
        async with _index_run(backend):
            version = model_version or registry.embedder_model_version(settings)
            result = await switch_site(backend, site_ref, version, force=force)
        typer.echo(
            f"{site_ref.index_alias} now points at {result.index} ({result.chunks} chunks); "
            f"it pointed at {', '.join(result.previous_indexes)}, which is kept."
        )

    asyncio.run(main())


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


def _since_option(since: str | None) -> datetime | None:
    """The ``--since`` option as a time (``None`` when absent)."""
    from aisearch.extract.dates import parse_timestamp

    if since is None:
        return None
    since_at = parse_timestamp(since)
    if since_at is None:
        raise _fail("--since must be an ISO 8601 date or time.", 2)
    return since_at


def _core_target(
    core_url: str, allow_insecure_http: bool, key_env: str, key_file: Path | None
) -> tuple[str, str]:
    """The core URL (checked) and the site's secret key, for a push that is not a dry run."""
    from aisearch.net import check_core_url

    try:
        url = check_core_url(core_url, allow_insecure=allow_insecure_http)
    except (ValueError, ConfigError) as exc:
        raise _fail(str(exc), 2) from exc
    return url, _secret_key(key_env, key_file)


def _report_summary(summary: CrawlSummary, dry_run: Path | None, incremental: bool) -> None:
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
            fg=typer.colors.YELLOW if incremental or dry_run else typer.colors.RED,
        )


async def _push_run(
    connector: ReportingConnector,
    *,
    site: str,
    locales: tuple[str, ...],
    core: tuple[str, str] | None,
    since_at: datetime | None,
    generation: str | None,
    batch_size: int,
    dry_run: Path | None,
    max_error_ratio: float,
    close_connector: Callable[[], Awaitable[None]] | None = None,
    source_error: str | None = None,
) -> None:
    """Run a connector into the core (or a JSONL file), then print the summary. A core error
    becomes a message and exit code 1; with ``source_error``, so does any other failure, named
    by its type only (the message could echo connection settings)."""
    from aisearch.connectors.push import CoreClient, CoreError, new_generation, run_crawl

    client = CoreClient(*core) if core else None
    site_ref = SiteRef(tenant_id=site, slug=site, index_alias="", locales=locales)
    try:
        summary = await run_crawl(
            connector,
            site_ref,
            core=client,
            generation=generation or new_generation(incremental=since_at is not None),
            since=since_at,
            batch_size=batch_size,
            dry_run_path=dry_run,
            max_error_ratio=max_error_ratio,
        )
    except CoreError as exc:
        raise _fail(str(exc)) from exc
    except Exception as exc:
        if source_error is None:
            raise
        raise _fail(f"{source_error} ({type(exc).__name__}).") from exc
    finally:
        if close_connector is not None:
            await close_connector()
        if client is not None:
            await client.aclose()
    _report_summary(summary, dry_run, since_at is not None)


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
        float,
        typer.Option(
            min=0,
            max=1,
            help=(
                "Skip completing if more than this share of pages failed,"
                " or of documents were rejected"
            ),
        ),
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
    from aisearch.connectors.sitemap import CrawlConfig, SitemapConnector
    from aisearch.extract.html import TypeRule
    from aisearch.logconfig import configure_logging

    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    since_at = _since_option(since)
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
    except (ValueError, ConfigError) as exc:  # bad options, bad settings
        raise _fail(str(exc), 2) from exc
    core = None if dry_run else _core_target(core_url, allow_insecure_http, key_env, key_file)

    async def main() -> None:
        connector = SitemapConnector(config)
        await _push_run(
            connector,
            site=site,
            locales=config.locales,
            core=core,
            since_at=since_at,
            generation=generation,
            batch_size=batch_size,
            dry_run=dry_run,
            max_error_ratio=max_error_ratio,
            close_connector=connector.aclose,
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
        float,
        typer.Option(
            min=0,
            max=1,
            help=(
                "Skip completing if more than this share of nodes failed,"
                " or of documents were rejected"
            ),
        ),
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
    from aisearch.logconfig import configure_logging

    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    since_at = _since_option(since)
    try:
        config = DrupalDbConfig(
            base_url=base_url,
            bundles=tuple(bundle or DEFAULT_BUNDLES),
            locales=tuple(locale or SUPPORTED_LOCALES),
        )
        db_settings = DbSettings.from_url(db_url, os.environ.get(db_password_env, "").strip())
    except (ValueError, ConfigError) as exc:  # bad options, bad URL
        raise _fail(str(exc), 2) from exc
    core = None if dry_run else _core_target(core_url, allow_insecure_http, key_env, key_file)

    async def main() -> None:
        await _push_run(
            DrupalDbConnector(config, lambda: PyMySqlDatabase(db_settings)),
            site=site,
            # The site's locales are not known here: all supported ones, so that a --locale
            # subset counts as a restricted run (DrupalDbConfig.is_complete) and deletes nothing.
            locales=SUPPORTED_LOCALES,
            core=core,
            since_at=since_at,
            generation=generation,
            batch_size=batch_size,
            dry_run=dry_run,
            max_error_ratio=max_error_ratio,
            source_error="Reading the Drupal database failed",
        )

    asyncio.run(main())


if __name__ == "__main__":
    app()
