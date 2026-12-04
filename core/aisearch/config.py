"""Configuration from the environment (and ``.env``), via pydantic-settings.

``core/`` is the working directory in practice, so ``../.env`` is the repo-root
file shared with docker compose and ``.env`` is an optional local override.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from aisearch.errors import ConfigError

AppEnv = Literal["local", "int", "qa", "pp", "prod"]

DEFAULT_ADMIN_PASSWORD = "admin"  # noqa: S105 - the documented local-only default

# The LLM provider that answers through the owner's local Claude Code login (see
# aisearch.llm.claude_code). A personal plan must not serve a shared service: local only.
CLAUDE_CODE_PROVIDER = "claude-code"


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

    # The bge-m3 embedder (EMBEDDER=bge-m3; needs the `ml` extra, see README). Ignored by others.
    # The Hugging Face id and revision are pinned: the weights are a .bin (pickle) file, so what
    # runs should be the commit that was approved, not a moving "main". Empty: the repo's head.
    embedder_model: str = "BAAI/bge-m3"
    embedder_model_revision: str | None = "5617a9f61b028005a4858fdac845db406aefb181"
    # A local directory with the model (a mirror, the way production loads it): wins over the id
    # and never touches the network.
    embedder_model_path: Path | None = None
    # Hugging Face cache directory. Unset: HF_HOME (or ~/.cache/huggingface), outside the repo.
    embedder_cache_dir: Path | None = None
    # Never reach the Hub: the model must already be in the cache (like HF_HUB_OFFLINE=1).
    embedder_offline: bool = False
    # Tokens per chunk (longer text is cut), per query, and chunks per forward pass.
    embedder_max_seq_length: int = Field(default=512, ge=8, le=8192)
    embedder_query_max_seq_length: int = Field(default=128, ge=8, le=8192)
    embedder_batch_size: int = Field(default=16, ge=1, le=256)
    # PyTorch intra-op threads. Unset: PyTorch's default, one per CPU.
    embedder_threads: int | None = Field(default=None, ge=1)
    # Load the model when the app starts (a bad path or a missing extra then stops the start,
    # and the first request does not pay for the load). False: load on first use.
    embedder_preload: bool = True

    # Sitemap crawler (the crawl CLI's options override these). Unset: the crawler's own default
    # (aisearch.connectors.sitemap.CrawlConfig and fetch.FetchConfig), which is not repeated here.
    crawler_base_url: str | None = None
    crawler_allowed_hosts: str = ""  # comma-separated, besides the base URL's host
    crawler_max_pages: int | None = None
    crawler_concurrency: int | None = None
    crawler_delay_seconds: float | None = None

    # Elasticsearch (used by the elasticsearch index backend).
    elasticsearch_url: str = "http://127.0.0.1:9200"
    elasticsearch_username: str | None = None
    elasticsearch_password: SecretStr | None = None
    index_prefix: str = "aisearch"  # a site's alias is "<prefix>-<tenant slug>"
    # Requests to Elasticsearch (bulk writes and kNN can be slower than a health probe).
    elasticsearch_timeout_seconds: float = 30.0
    # Replicas of a new site index: 0 on a single node (1 would stay yellow), 1 in production.
    elasticsearch_replicas: int = 0

    # Answers are behind a feature flag until the LLM acceptance criteria pass (ADR-0004).
    answers_enabled: bool = True

    # The LLM (docs/governance.md sections 3 and 5, ADR-0004). Credentials are never settings: the
    # Anthropic SDK reads ANTHROPIC_API_KEY (or an `ant auth login` profile) itself.
    llm_model: str = "claude-opus-5-5"  # global default
    # Per-site model override by tenant slug, as JSON: LLM_SITE_MODELS='{"demo": "claude-..."}'
    llm_site_models: dict[str, str] = {}
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    # Thinking tokens count as output, so this is far above the ~150 words the prompt asks for.
    llm_max_output_tokens: int = 4096
    llm_max_input_tokens: int = 6000  # the core truncates passages to fit, never the model
    llm_max_passages: int = 8  # chunks sent to the LLM (top N of the retrieved set)
    llm_first_token_timeout_seconds: float = 5.0
    llm_total_timeout_seconds: float = 20.0
    # Daily token budget per site, input plus output. 0 means unlimited. In memory, per process:
    # a shared store is needed once several API nodes run (governance section 4, TBD value).
    llm_daily_token_budget_per_site: int = 0
    # USD per million tokens (Claude Opus 5.5 list prices); replaced by the in-house rate later.
    llm_input_usd_per_mtok: float = 4.0
    llm_output_usd_per_mtok: float = 20.0
    llm_cache_read_usd_per_mtok: float = 0.20
    llm_cache_write_usd_per_mtok: float = 5.0

    # LLM_PROVIDER=claude-code only (local development, through the owner's own Claude Code login).
    # The CLI's start-up adds seconds, so its timeouts replace the two above while it is active.
    claude_code_path: str = "claude"  # executable name on PATH, or a full path
    llm_claude_code_first_token_timeout_seconds: float = 15.0
    llm_claude_code_total_timeout_seconds: float = 45.0

    # The widget's ES modules, served at /widget/. Unset: the repo's widget/ directory.
    widget_dir: Path | None = None

    # Health probes give up after this long so /v1/health itself stays fast.
    health_timeout_seconds: float = 2.0
    # The probes' result is shared by the health, readiness and metrics endpoints this long.
    health_cache_seconds: float = 5.0

    # Limits (docs/governance.md section 4; proposals to calibrate on real traffic).
    rate_limit_tenant_search_per_minute: int = 300
    rate_limit_tenant_answer_per_minute: int = 60
    rate_limit_tenant_bulk_per_minute: int = 10
    rate_limit_visitor_search_per_minute: int = 30
    rate_limit_visitor_answer_per_minute: int = 6
    rate_limit_visitor_answer_per_day: int = 100
    # Secret mixed into the daily-rotating hash of visitor IPs. Unset: random per process.
    rate_limit_salt: SecretStr | None = None

    # Largest accepted request body (openapi.yaml: 413 over 16 MiB). Only the routes that carry
    # documents (PUT /v1/documents/{id}, POST /v1/documents:bulk) get that much; every other route
    # takes at most max_small_body_bytes (a search or answer request is a few hundred bytes).
    max_body_bytes: int = 16 * 1024 * 1024
    max_small_body_bytes: int = 64 * 1024

    @property
    def is_local(self) -> bool:
        return self.app_env == "local"

    def admin_password_value(self) -> str:
        """The effective admin password. Only local may fall back to the default."""
        if self.admin_password is not None:
            return self.admin_password.get_secret_value()
        return DEFAULT_ADMIN_PASSWORD if self.is_local else ""


def require_local_for_claude_code(settings: Settings) -> None:
    """The ``claude-code`` LLM provider runs on a personal Claude Code login: ``APP_ENV=local``
    only. Checked at startup and again when the provider is built."""
    if not settings.is_local:
        raise ConfigError(
            f"LLM_PROVIDER={CLAUDE_CODE_PROVIDER} is allowed only with APP_ENV=local: it answers "
            "through a personal Claude Code login, which must not serve a shared service. "
            f"Refusing to start with APP_ENV={settings.app_env}."
        )


def check_startup(settings: Settings) -> None:
    """Refuse to start with unsafe settings.

    The admin account exists with ``admin``/``admin`` only when ``APP_ENV=local``.
    Anywhere else the password must be set and must not be ``admin``, and the ``claude-code``
    LLM provider (a personal login) is refused.
    """
    if settings.llm_provider == CLAUDE_CODE_PROVIDER:
        require_local_for_claude_code(settings)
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
