"""Admin CLI for local use: ``python -m aisearch.cli --help``.

Does what the admin API does, straight on the tenant database. Key plaintexts are printed once,
at creation or rotation. Needs the same configuration as the app (``../.env``), including the
non-local admin password guard.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

import typer

from aisearch.config import load_settings
from aisearch.db import create_tables, make_engine, make_session_factory, session_scope, utcnow
from aisearch.errors import AppError, ConfigError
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
        list[str] | None, typer.Option("--locale", "-l", help="fr and/or en (default both)")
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


if __name__ == "__main__":
    app()
