"""Configuration from the environment (and ``.env``), via pydantic-settings.

``core/`` is the working directory in practice, so ``../.env`` is the repo-root
file shared with docker compose and ``.env`` is an optional local override.
"""

from __future__ import annotations

from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from aisearch.errors import ConfigError

AppEnv = Literal["local", "int", "qa", "pp", "prod"]

DEFAULT_ADMIN_PASSWORD = "admin"  # noqa: S105 - the documented local-only default


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: AppEnv = "local"
    log_level: str = "INFO"

    # Tenant and API-key store (SQLAlchemy URL; MariaDB works the same way).
    database_url: str = "sqlite:///./aisearch.db"

    # The single admin account. See check_startup().
    admin_username: str = "admin"
    admin_password: SecretStr | None = None

    # Implementations, selected by name in aisearch.registry.
    index_backend: str = "elasticsearch"
    embedder: str = "hashing"
    reranker: str = "none"
    llm_provider: str = "stub"
    rate_limiter: str = "memory"
    source_connector: str = "sitemap"

    # Sitemap crawler (the "sitemap" source connector; the crawl CLI takes the same as options).
    crawler_base_url: str | None = None
    crawler_allowed_hosts: str = ""  # comma-separated, besides the base URL's host
    crawler_max_pages: int = 5000
    crawler_concurrency: int = 4
    crawler_delay_seconds: float = 0.5

    # Elasticsearch (used by the elasticsearch index backend).
    elasticsearch_url: str = "http://127.0.0.1:9200"
    elasticsearch_username: str | None = None
    elasticsearch_password: SecretStr | None = None
    index_prefix: str = "aisearch"  # a site's alias is "<prefix>-<tenant slug>"

    # Answers are behind a feature flag until the LLM acceptance criteria pass (ADR-0004).
    answers_enabled: bool = True

    # Health probes give up after this long so /v1/health itself stays fast.
    health_timeout_seconds: float = 2.0

    # Limits (docs/governance.md section 4; proposals to calibrate on real traffic).
    rate_limit_tenant_search_per_minute: int = 300
    rate_limit_tenant_answer_per_minute: int = 60
    rate_limit_tenant_bulk_per_minute: int = 10
    rate_limit_visitor_search_per_minute: int = 30
    rate_limit_visitor_answer_per_minute: int = 6
    rate_limit_visitor_answer_per_day: int = 100
    # Secret mixed into the daily-rotating hash of visitor IPs. Unset: random per process.
    rate_limit_salt: SecretStr | None = None

    # Largest accepted request body (openapi.yaml: 413 over 16 MiB).
    max_body_bytes: int = 16 * 1024 * 1024

    @property
    def is_local(self) -> bool:
        return self.app_env == "local"

    def admin_password_value(self) -> str:
        """The effective admin password. Only local may fall back to the default."""
        if self.admin_password is not None:
            return self.admin_password.get_secret_value()
        return DEFAULT_ADMIN_PASSWORD if self.is_local else ""


def check_startup(settings: Settings) -> None:
    """Refuse to start with unsafe settings.

    The admin account exists with ``admin``/``admin`` only when ``APP_ENV=local``.
    Anywhere else the password must be set and must not be ``admin``.
    """
    if settings.is_local:
        return
    password = settings.admin_password_value()
    if not password:
        raise ConfigError(
            f"ADMIN_PASSWORD is not set. Refusing to start with APP_ENV={settings.app_env}."
        )
    if password == DEFAULT_ADMIN_PASSWORD:
        raise ConfigError(
            f"ADMIN_PASSWORD is the default. Refusing to start with APP_ENV={settings.app_env}."
        )


def load_settings() -> Settings:
    """Settings from the environment, with the startup guard applied."""
    settings = Settings()
    check_startup(settings)
    return settings
