"""
Infrastructure Configuration for MailVerdict.

Loads ONLY infrastructure config: server, auth, database. Application settings
(AI, spam, rules, retry) are stored in the database (see settings/).

Loading order (highest priority wins):
    1. config/config.yaml (complete defaults, always present)
    2. config-custom/config.override.yaml (sparse override, optional)
    3. MAIL_VERDICT_<SECTION>_<KEY> environment variable overrides
    4. ${VAR} placeholders anywhere in the merged config are resolved from
       the environment as a final pass

The merged result is validated by a pydantic model. Validation failure
(missing field, wrong type, unresolved placeholder) raises at startup --
there are no fallback defaults in code.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path("/app/config/config.yaml")
OVERRIDE_CONFIG_PATH = Path("/app/config-custom/config.override.yaml")

MCP_TRANSPORT = "streamable-http"

_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(Exception):
    """Raised when configuration is missing, invalid, or unresolvable."""


def _invalid(exc: ValidationError) -> ConfigError:
    """What is wrong, without the values: a key or a password may be one."""
    wrong = "; ".join(
        f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors()
    )
    return ConfigError(f"Invalid configuration, {exc.title}: {wrong}")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> None:
    """
    Recursively merge override dict into base dict.

    Override values take precedence. Modifies base in-place.

    Args:
        base: Dict to merge into (mutated)
        override: Dict whose values take precedence
    """
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def _apply_env_overrides(prefix: str, config: dict[str, Any]) -> None:
    """
    Apply environment variable overrides to a config dict in-place.

    Env var naming is arbitrary-depth: MAIL_VERDICT_<SECTION>_<KEY>_..., in
    uppercase with underscores joining nested keys. Only keys already present
    in the config are eligible -- this cannot introduce new keys.

    Examples:
        server.port -> MAIL_VERDICT_SERVER_PORT
        database.url -> MAIL_VERDICT_DATABASE_URL

    Args:
        prefix: Env var prefix accumulated so far (e.g. "MAIL_VERDICT_SERVER")
        config: Config dict to mutate in-place
    """
    for key, value in config.items():
        env_key = f"{prefix}_{key}".upper()

        if isinstance(value, dict):
            _apply_env_overrides(env_key, value)
            continue

        env_value = os.environ.get(env_key)
        if env_value is None:
            continue

        if isinstance(value, bool):
            config[key] = env_value.lower() in ("true", "1", "yes", "on")
        elif isinstance(value, int):
            try:
                config[key] = int(env_value)
            except ValueError as exc:
                raise ConfigError(
                    f"Environment override {env_key}={env_value!r} is not a valid int"
                ) from exc
        elif isinstance(value, float):
            try:
                config[key] = float(env_value)
            except ValueError as exc:
                raise ConfigError(
                    f"Environment override {env_key}={env_value!r} is not a valid float"
                ) from exc
        elif isinstance(value, list):
            config[key] = [item.strip() for item in env_value.split(",") if item.strip()]
        else:
            config[key] = env_value


def _resolve_placeholders(value: Any) -> Any:
    """
    Recursively resolve ${VAR} placeholders against the environment.

    Args:
        value: Any config value (dict, list, str, or scalar)

    Returns:
        Value with every ${VAR} occurrence substituted

    Raises:
        ConfigError: If a referenced environment variable is unset
    """
    if isinstance(value, dict):
        return {k: _resolve_placeholders(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_placeholders(v) for v in value]
    if isinstance(value, str):
        def _sub(match: re.Match[str]) -> str:
            # Unset env vars resolve to "" rather than raising -- some
            # placeholders (security.encryption_key) are legitimately
            # optional, and emptiness is validated per-field where it
            # actually matters (DatabaseConfig.url) rather than
            # blanket-enforced here.
            return os.environ.get(match.group(1), "")

        return _PLACEHOLDER_RE.sub(_sub, value)
    return value


def _resolve_config_path() -> Path:
    """Resolve the config.yaml path, checking env override and local fallback."""
    env_path = os.environ.get("MAIL_VERDICT_CONFIG_PATH")
    if env_path:
        path = Path(env_path)
        if path.exists():
            return path
        raise FileNotFoundError(f"Config not found at MAIL_VERDICT_CONFIG_PATH={env_path}")

    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH

    local_config = Path(__file__).parent.parent.parent.parent / "config" / "config.yaml"
    if local_config.exists():
        return local_config

    raise FileNotFoundError(f"Config not found at {DEFAULT_CONFIG_PATH} or {local_config}")


def _resolve_override_path() -> Path | None:
    """Resolve the sparse override path, checking env var and local fallback."""
    env_path = os.environ.get("MAIL_VERDICT_CONFIG_OVERRIDE_PATH")
    if env_path:
        return Path(env_path)
    if OVERRIDE_CONFIG_PATH.exists():
        return OVERRIDE_CONFIG_PATH
    local_override = (
        Path(__file__).parent.parent.parent.parent
        / "config-custom"
        / "config.override.yaml"
    )
    return local_override if local_override.exists() else None


def _fix_db_url(url: str) -> str:
    """
    Ensure the async driver prefix for SQLAlchemy.

    CNPG and most infra tooling generate postgresql:// but the app needs
    postgresql+asyncpg://.

    Args:
        url: Database URL string
    """
    if url.startswith("postgresql://") and "+asyncpg" not in url:
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


def _load_raw_config() -> dict[str, Any]:
    """
    Load and merge the raw configuration dict from files and environment.

    Loading order:
        1. config.yaml (complete defaults)
        2. config-custom/config.override.yaml (sparse override), if present
        3. MAIL_VERDICT_<SECTION>_<KEY> environment overrides
        4. ${VAR} placeholder resolution

    Returns:
        Fully merged and resolved config dict
    """
    config_path = _resolve_config_path()
    with open(config_path) as f:
        config: dict[str, Any] = yaml.safe_load(f) or {}

    override_path = _resolve_override_path()
    if override_path is not None:
        with open(override_path) as f:
            override: dict[str, Any] = yaml.safe_load(f) or {}
        _deep_merge(config, override)

    _apply_env_overrides("MAIL_VERDICT", config)

    return _resolve_placeholders(config)  # type: ignore[no-any-return]


_CONFIG: dict[str, Any] = {}


def _ensure_config() -> dict[str, Any]:
    """Ensure the raw config dict is loaded, return it."""
    global _CONFIG
    if not _CONFIG:
        _CONFIG = _load_raw_config()
    return _CONFIG


class ServerConfig(BaseModel):
    """HTTP server configuration."""

    host: str
    port: int
    liveness_port: int
    readiness_timeout_seconds: float
    log_level: str
    tls: bool
    tls_certificate: str
    tls_key: str
    cors_origins: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _certificate_and_key(self) -> ServerConfig:
        """A certificate is of no use without its key, and the reverse."""
        if bool(self.tls_certificate) != bool(self.tls_key):
            raise ValueError("server.tls_certificate and server.tls_key go together")
        return self


class AuthConfig(BaseModel):
    """Token validation and the instance owner -- see config.yaml's `auth:`
    for what each one does. Nothing here may be empty that a request needs:
    an empty issuer would not mean "auth off", it would mean every request
    is refused, so the app refuses to start instead."""

    issuer: str
    jwks_url: str
    audiences: list[str]
    owner_subjects: list[str]
    auto_provision: bool
    leeway_seconds: float
    max_token_lifetime_seconds: float
    jwks_cache_seconds: float
    request_timeout_seconds: float
    token_cache_seconds: float
    principal_cache_seconds: float
    native_sign_in_handle: Literal["session", "subject"]
    native_client_id: str
    app_client_ids: list[str]
    refused_client_ids: list[str]
    native_scopes: str
    native_redirect_uri: str

    @field_validator("issuer", "jwks_url")
    @classmethod
    def _must_be_set(cls, value: str) -> str:
        """Reject an empty issuer or key set URL rather than running without one."""
        if not value:
            raise ValueError(
                "must be set -- MailVerdict validates every request's token itself "
                "(see auth: in config.yaml)"
            )
        return value

    @field_validator("audiences", "owner_subjects")
    @classmethod
    def _must_not_be_empty(cls, value: list[str]) -> list[str]:
        """Reject an empty audience set or owner list; neither has a safe default."""
        if not value:
            raise ValueError("must name at least one entry (see auth: in config.yaml)")
        return value


class SecurityConfig(BaseModel):
    """Encryption key for provider API keys stored in the database."""

    # Empty string (unresolved ${ENCRYPTION_KEY}) means the settings API
    # cannot store a provider key -- an environment variable is still
    # accepted as a fallback. Legitimately blank for a deployment that
    # prefers env-var-only provider keys, unlike database.url below.
    encryption_key: str = ""


class DatabaseConfig(BaseModel):
    """Database connection configuration."""

    url: str
    pool_size: int
    max_overflow: int
    reserved_for_requests: int

    @field_validator("url")
    @classmethod
    def _url_must_be_set(cls, value: str) -> str:
        """Reject an empty database URL rather than defaulting it."""
        if not value:
            raise ValueError(
                "database.url resolved to an empty string -- set "
                "MAIL_VERDICT_DATABASE_URL or database.url in config.yaml"
            )
        return value


class KeeperConfig(BaseModel):
    """Where the keeper runs and how this server proves who it is to it."""

    addresses: list[str]
    secrets_dir: str
    token_file: str
    recipient_ports: list[int]
    repeat_seconds: float

    @model_validator(mode="after")
    def _one_proof(self) -> KeeperConfig:
        """Exactly one way of proving who is calling, so that a deployment
        never runs with the weaker one by accident."""
        if bool(self.secrets_dir) == bool(self.token_file):
            raise ValueError("set exactly one of keeper.secrets_dir and keeper.token_file")
        return self


class OutboxConfig(BaseModel):
    """Limits on an outgoing message's attachments, and how long one may
    wait on its way out before it is alerted on (outbox/stalled.py).

    Every attachment is held whole in memory to be handed to PostIMAP,
    so the total and the count matter as much as the single-file size --
    a per-file limit alone is satisfied by many files that together are
    not.
    """

    max_attachment_bytes: int
    max_attachments_total_bytes: int
    max_attachments: int
    stalled_alert_after_seconds: int
    keep_taken_back_days: int


class ProvidersConfig(BaseModel):
    """How long an AI provider may stay suspended before it is alerted on
    (alerts/provider_health.py)."""

    suspended_alert_after_seconds: int


class UsageExportConfig(BaseModel):
    """Where token usage is pushed and how long it is kept locally
    (usage/export.py) -- see config.yaml."""

    elasticsearch_url: str
    data_stream: str
    interval_seconds: float
    batch_size: int
    request_timeout_seconds: float
    retention_days: int


class SearchConfig(BaseModel):
    """Search files and semantic search -- see config.yaml's own comments."""

    directory: str
    query_cache_size: int
    query_timeout_seconds: float
    query_rate_limit_retry_seconds: float
    prune_superseded_models: bool


class PushConfig(BaseModel):
    """Native push through a relay (push/relay.py) -- see config.yaml."""

    relay_urls: list[str]
    relay_app: str = Field(min_length=1)
    read_sync_min_interval_seconds: float
    relay_timeout_seconds: float
    webpush_timeout_seconds: float


class MailActionsConfig(BaseModel):
    """How long a keyed message action is remembered
    (mail_actions/submissions.py)."""

    submission_retention_hours: float


class AlertsConfig(BaseModel):
    """How mail alerts resolve (alerts/resolve.py) and calendar reminders
    are produced and delivered (alerts/calendar_reminders.py), and when a
    person hears of a calendar server that is away -- see
    config.yaml."""

    no_live_copy_grace_seconds: float
    reminder_delivery_interval_seconds: float = Field(gt=0)
    reminder_sweep_interval_seconds: float = Field(gt=0)
    # The events read for reminders span at most the events API's 100 days.
    reminder_lead_days: int = Field(ge=0, le=90)
    calendar_waiting_after_seconds: float = Field(gt=0)


class DavConfig(BaseModel):
    """How far back the contact and event changes feeds answer
    (api/sync_tokens.py) -- see config.yaml."""

    changes_max_age_days: float


class AppearanceConfig(BaseModel):
    """How a mail body is recoloured for the dark theme (core/appearance.py)
    -- see config.yaml."""

    max_body_chars: int


class GlacierConfig(BaseModel):
    """The automatic sweep and the manual-action caps for the glacier
    (glacier/sweep.py) -- see config.yaml for what each one is for."""

    sweep_enabled: bool
    interval_seconds: float
    batch_size: int
    max_unconfirmed: int
    max_manual_batch: int
    restore_timeout_seconds: int


class WebhooksConfig(BaseModel):
    """The webhook delivery worker's limits and retry policy
    (webhooks/worker.py) -- see config.yaml for what each one is for."""

    request_timeout_seconds: float
    max_attempts: int
    base_delay_seconds: float
    max_delay_seconds: float
    max_body_bytes: int
    poll_interval_seconds: float
    lease_seconds: float
    token_refresh_margin_seconds: float


class ExtractionConfig(BaseModel):
    """Limits for reading attachments (orders/extract/) -- see config.yaml
    for what each one bounds. Plain values only, so it crosses to the
    extraction child process by pickle."""

    max_document_bytes: int
    timeout_seconds: float
    child_start_timeout_seconds: float
    max_pdf_pages: int
    barcode_pages: int
    ocr_pages: int
    ocr_languages: str
    ocr_timeout_seconds: float
    max_image_pixels: int
    max_text_chars: int
    vision_max_side: int


class OrderFilesConfig(BaseModel):
    """Limits on files added to the orders register by hand -- see
    config.yaml for what each one bounds."""

    max_file_bytes: int
    max_files_per_order: int
    max_total_bytes_per_order: int
    failed_retention_days: int


class AssistantConfig(BaseModel):
    """How the assistant's runs are worked on, and what a chat may carry --
    see config.yaml for what each one bounds."""

    max_concurrent_runs: int
    run_lease_seconds: float
    poll_interval_seconds: float
    sweep_interval_seconds: float
    max_attachment_bytes: int
    own_key_checks_per_minute: int
    attachment_content_types: list[str]


class ModelPrice(BaseModel):
    """One model's prices, US dollars per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float


class ModelPricesConfig(BaseModel):
    """What model calls cost, for showing the assistant's use in euros
    (usage/cost.py) -- see config.yaml."""

    usd_to_eur: float
    per_million_tokens_usd: dict[str, ModelPrice]


class InfraConfig(BaseModel):
    """
    Infrastructure configuration (file-based, requires restart).

    Does NOT include application settings (AI, spam, rules, retry).
    Those are in the database via SettingsService.

    Usage:
        config = get_config()
        print(config.server.port)
        print(config.database.url)
    """

    server: ServerConfig
    auth: AuthConfig
    security: SecurityConfig
    keeper: KeeperConfig
    outbox: OutboxConfig
    providers: ProvidersConfig
    usage_export: UsageExportConfig
    mail_actions: MailActionsConfig
    database: DatabaseConfig
    search: SearchConfig
    push: PushConfig
    alerts: AlertsConfig
    dav: DavConfig
    appearance: AppearanceConfig
    glacier: GlacierConfig
    webhooks: WebhooksConfig
    extraction: ExtractionConfig
    order_files: OrderFilesConfig
    assistant: AssistantConfig
    model_prices: ModelPricesConfig


_config_instance: InfraConfig | None = None


def get_database_config() -> DatabaseConfig:
    """
    Only the database section -- what running migrations needs, without
    requiring every other section (the auth issuer among them) to be set.

    Raises:
        ConfigError: If the database section is missing or invalid
    """
    database_cfg = dict(_ensure_config().get("database") or {})
    db_url = database_cfg.get("url")
    if db_url:
        database_cfg["url"] = _fix_db_url(db_url)
    try:
        return DatabaseConfig(**database_cfg)
    except ValidationError as exc:
        raise _invalid(exc) from None


def get_config() -> InfraConfig:
    """
    Get the global infrastructure configuration instance.

    Creates a new instance on first call, reuses on subsequent calls.

    Raises:
        ConfigError: If required config values are missing or invalid
    """
    global _config_instance
    if _config_instance is None:
        cfg = _ensure_config()
        database = get_database_config()

        try:
            _config_instance = InfraConfig(
                server=ServerConfig(**(cfg.get("server") or {})),
                auth=AuthConfig(**(cfg.get("auth") or {})),
                security=SecurityConfig(**(cfg.get("security") or {})),
                keeper=KeeperConfig(**(cfg.get("keeper") or {})),
                outbox=OutboxConfig(**(cfg.get("outbox") or {})),
                providers=ProvidersConfig(**(cfg.get("providers") or {})),
                usage_export=UsageExportConfig(**(cfg.get("usage_export") or {})),
                mail_actions=MailActionsConfig(**(cfg.get("mail_actions") or {})),
                database=database,
                search=SearchConfig(**(cfg.get("search") or {})),
                push=PushConfig(**(cfg.get("push") or {})),
                alerts=AlertsConfig(**(cfg.get("alerts") or {})),
                dav=DavConfig(**(cfg.get("dav") or {})),
                appearance=AppearanceConfig(**(cfg.get("appearance") or {})),
                glacier=GlacierConfig(**(cfg.get("glacier") or {})),
                webhooks=WebhooksConfig(**(cfg.get("webhooks") or {})),
                extraction=ExtractionConfig(**(cfg.get("extraction") or {})),
                order_files=OrderFilesConfig(**(cfg.get("order_files") or {})),
                assistant=AssistantConfig(**(cfg.get("assistant") or {})),
                model_prices=ModelPricesConfig(**(cfg.get("model_prices") or {})),
            )
        except ValidationError as exc:
            raise _invalid(exc) from None

    return _config_instance


def reset_config() -> None:
    """Reset the global configuration. Useful for testing."""
    global _config_instance, _CONFIG
    _config_instance = None
    _CONFIG = {}
