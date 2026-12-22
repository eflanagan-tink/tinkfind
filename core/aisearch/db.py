"""Database plumbing: engine, sessions and the declarative base.

The URL comes from configuration so the same code runs on MariaDB (local Docker and
hosted) and on SQLite (tests, and a local fallback). Schema changes after the first release
need migrations (Alembic); until then ``create_all`` runs at startup only when
``APP_ENV=local``, and ``python -m aisearch.cli init-db`` creates the tables elsewhere.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sqlalchemy import DateTime, Engine, TypeDecorator, create_engine, event, inspect, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC datetimes on every backend (SQLite drops the offset)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetime: use timezone-aware UTC values.")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        kwargs: dict[str, Any] = {"connect_args": {"check_same_thread": False}}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool  # one shared connection, so tests see one database
        engine = create_engine(url, **kwargs)

        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

        return engine
    return create_engine(url, pool_pre_ping=True)


def sqlite_file(url: str) -> Path | None:
    """The file a SQLite URL names, which connecting creates when it is not there. ``None`` for
    an in-memory database and for another kind of database."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return None
    database = parsed.database or ""
    if parsed.query.get("uri"):
        if parsed.query.get("mode") == "memory":
            return None
        database = unquote(database.removeprefix("file:"))
    return None if database in ("", ":memory:") else Path(database)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def create_tables(engine: Engine) -> None:
    from aisearch.tenants import models  # noqa: F401 - registers the tables on Base

    Base.metadata.create_all(engine)


def missing_tables(engine: Engine) -> list[str]:
    """The tables of the models that the database does not have. Creates nothing."""
    from aisearch.tenants import models  # noqa: F401 - registers the tables on Base

    inspector = inspect(engine)
    return [name for name in Base.metadata.tables if not inspector.has_table(name)]


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """One transaction: commit on success, roll back on error."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
