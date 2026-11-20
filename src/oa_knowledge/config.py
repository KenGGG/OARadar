from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, field_validator, model_validator

# Keys whose presence in YAML means a plaintext credential is being stored inline.
# Credentials must come from environment variables instead (see AGENTS.md). Exact
# lower-cased match avoids substring false-positives (e.g. "bypass").
FORBIDDEN_KEYS = {
    "password", "pass", "pwd", "apikey", "api_key", "access_key", "secret_key",
    "client_secret", "private_key", "credential", "credentials", "bearer",
    "authorization", "token", "secret", "cookie", "cookies", "auth",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppConfig(StrictModel):
    timezone: str = "Asia/Shanghai"
    data_root: Path = Path("data")
    privacy_mode: str = "local_only"


class RuntimeConfig(StrictModel):
    """Local application state that must never live below ``data_root``."""

    model_config = ConfigDict(extra="forbid", validate_default=True)
    state_root: Path = Path("~/.local/state/oaradar")
    cache_root: Path = Path("~/.cache/oaradar")

    @field_validator("state_root", "cache_root")
    @classmethod
    def absolute_runtime_root(cls, value: Path, info) -> Path:
        expanded = value.expanduser()
        if not expanded.is_absolute():
            raise ValueError(f"runtime.{info.field_name} must be an absolute local path")
        return expanded.resolve()


class BrowserConfig(StrictModel):
    base_url: str = "https://oa.example.invalid"
    context_path: str = "/oa"
    login_path: str = "/oa/login"
    executable_path: Path = Path("/usr/bin/google-chrome")
    user_data_dir: Path = Path("browser-profile")
    credential_profile_path: Path | None = None
    headless: bool = True
    ignore_https_errors: bool = False
    done_list_path: str = "/oa/done"
    navigation_timeout_seconds: int = Field(default=30, ge=5, le=120)

    @field_validator("user_data_dir")
    @classmethod
    def relative_profile(cls, value: Path) -> Path:
        return ensure_relative(value, "browser.user_data_dir")

    @field_validator("credential_profile_path")
    @classmethod
    def absolute_credential_profile(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        expanded = value.expanduser()
        if not expanded.is_absolute():
            raise ValueError("browser.credential_profile_path must be absolute")
        return expanded.resolve()


class CollectorConfig(StrictModel):
    overlap_days: int = Field(default=7, ge=0)
    daily_stop_pages: int = Field(default=5, ge=1)
    max_attachment_depth: int = Field(default=10, ge=1, le=10)
    list_page_delay_seconds: float = Field(default=0.5, ge=0.2, le=10)
    item_delay_seconds: float = Field(default=0.5, ge=0.2, le=30)
    download_timeout_seconds: int = Field(default=60, ge=10, le=600)
    attachment_total_timeout_seconds: int = Field(default=900, ge=60, le=1800)
    excluded_title_patterns: tuple[str, ...] = ("出差申请", "休假申请", "请假申请", "报销单")
    exclude_title_keywords: tuple[str, ...] = ()

    @property
    def effective_exclude_title_keywords(self) -> tuple[str, ...]:
        """Canonical title-only exclusions, with the legacy key kept compatible."""
        return self.exclude_title_keywords or self.excluded_title_patterns


class StorageConfig(StrictModel):
    sqlite_path: Path = Path("oa.db")
    archive_dir: Path = Path("originals")
    journal_mode: str = "WAL"
    compute_sha256: bool = True

    @field_validator("sqlite_path", "archive_dir")
    @classmethod
    def relative_storage(cls, value: Path, info) -> Path:
        return ensure_relative(value, f"storage.{info.field_name}")

    @field_validator("journal_mode")
    @classmethod
    def wal_only(cls, value: str) -> str:
        if value.upper() != "WAL":
            raise ValueError("stage 1 requires SQLite WAL mode")
        return "WAL"


class ArchiveConfig(StrictModel):
    max_recursive_depth: int = Field(default=2, ge=0, le=5)
    max_members: int = Field(default=10_000, ge=1, le=100_000)
    max_member_bytes: int = Field(default=512 * 1024 * 1024, ge=1)
    max_total_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=1)
    max_ratio: float = Field(default=200.0, gt=1, le=10_000)


class ParserConfig(StrictModel):
    default_engine: str = "markitdown"
    supported_extensions: list[str] = [
        ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".html", ".htm",
        ".txt", ".csv", ".json", ".xml", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp",
    ]
    max_file_size_mb: int = 100


class MineruConfig(StrictModel):
    enabled: bool = False
    on_demand: bool = False
    startup_timeout_seconds: float = Field(default=180.0, gt=0, le=900)
    api_url: str = "http://127.0.0.1:58000"
    connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    read_timeout_seconds: float = Field(default=1800.0, gt=0, le=7200)
    health_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    workers: int = 1
    model_source: str = "local"
    output_content_list: bool = True
    tier: Literal["flash", "basic", "standard", "advanced"] = "standard"

    @field_validator("api_url")
    @classmethod
    def loopback_api_only(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("mineru.api_url must use a loopback HTTP address")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("mineru.api_url must not contain credentials, query, or fragment")
        return value.rstrip("/")

    @field_validator("workers")
    @classmethod
    def single_worker_only(cls, value: int) -> int:
        if value != 1:
            raise ValueError("mineru.workers must be 1")
        return value


class FeishuConfig(StrictModel):
    enabled: bool = False
    webhook_env: str = "FEISHU_OA_WEBHOOK"
    secret_env: str = "FEISHU_OA_SECRET"
    message_type: str = "interactive"
    max_items_per_section: int = 10
    redact_confidential: bool = True
    retry_attempts: int = 3
    content_mode: str = "summary"
    max_summary_chars: int = 500
    max_action_chars: int = 200
    max_risk_items: int = 3
    include_detail_link: bool = True


# Official Feishu/Lark custom-bot webhook hosts. The webhook path itself is a
# secret, so only these hosts are ever accepted.
OFFICIAL_FEISHU_HOSTS = frozenset({"open.feishu.cn", "open.feishu.com", "www.feishu.cn"})


def validate_feishu_runtime_config(settings: Settings) -> str:
    """Return the effective Feishu runtime state.

    Unlike simply checking for an environment variable, this honors
    ``feishu.enabled`` and distinguishes every misconfiguration so the caller
    can fail loudly instead of silently treating a broken config as success
    (plan-0805-02 §1.1). One of:

    * ``disabled``        — ``feishu.enabled`` is false; never send.
    * ``ready``           — enabled with a valid webhook and signing secret.
    * ``missing_webhook`` — enabled but the webhook env var is empty.
    * ``missing_secret``  — enabled and webhook present, but no signing secret.
    * ``invalid_webhook`` — enabled but the webhook URL fails validation.
    """
    if not settings.feishu.enabled:
        return "disabled"
    webhook = os.environ.get(settings.feishu.webhook_env, "")
    if not webhook:
        return "missing_webhook"
    parsed = urlparse(webhook)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in OFFICIAL_FEISHU_HOSTS
        or parsed.username
        or parsed.password
        or parsed.fragment
        or not parsed.path.startswith("/open-apis/bot/v2/hook/")
    ):
        return "invalid_webhook"
    secret = os.environ.get(settings.feishu.secret_env, "")
    if not secret:
        return "missing_secret"
    return "ready"


class PendingProxyConfig(StrictModel):
    _local_key: SecretStr | None = PrivateAttr(default=None)
    enabled: bool = False
    base_url: str = "http://127.0.0.1:3001/v1"
    api_key_env: str = "PENDING_PROXY_API_KEY"
    model: str = "auto"
    timeout_seconds: int = Field(default=180, ge=5, le=600)
    max_tokens: int = Field(default=2048, ge=256, le=8192)
    context_window: int = Field(default=16384, ge=4096, le=131072)

    def resolved_key(self) -> str:
        return self._local_key.get_secret_value() if self._local_key is not None else os.environ.get(self.api_key_env, '')

    @field_validator("base_url")
    @classmethod
    def valid_endpoint(cls, value: str) -> str:
        parsed = urlparse(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path.rstrip("/") != "/v1"):
            raise ValueError("pending_proxy.base_url must be an HTTP(S) /v1 endpoint without credentials")
        return value.rstrip("/")

    @field_validator("api_key_env")
    @classmethod
    def valid_key_name(cls, value: str) -> str:
        import re
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
            raise ValueError("api_key_env must name an environment variable")
        return value


class LlmConfig(StrictModel):
    enabled: bool = False
    active_provider: str = "ollama"
    ollama_base_url: str = "http://127.0.0.1:11434/v1"
    ollama_model: str = "qwen3.5:9b"
    provider_name: str = "newapi"
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key_env: str = "LOCAL_LLM_API_KEY"
    model: str = "glm-4.7-flash:q4_K_M"
    text_model: str = "glm-4.7-flash"
    vision_model: str = "qwen3-vl:8b"
    temperature: float = 0.1
    timeout_seconds: int = 180
    max_tokens: int = 4096
    max_retries: int = 2
    provider_mode: str = "local_only"
    supports_json_schema: bool = False
    supports_vision: bool = False
    uses_local_gpu: bool = False
    allow_confidential: bool = False
    allow_restricted: bool = False
    require_redaction: bool = True
    max_concurrency: int = 1
    context_window_fallback: int = 8192
    context_window_cap: int = 131072
    context_safety_margin: int = 1024

    @model_validator(mode="after")
    def apply_provider_choice(self) -> LlmConfig:
        if self.active_provider != "ollama":
            raise ValueError("llm.active_provider must be ollama; OA model processing is local-only")
        if self.ollama_model != "qwen3.5:9b":
            raise ValueError("llm.ollama_model must be qwen3.5:9b")
        self.provider_name = "ollama"
        self.base_url = self.ollama_base_url
        self.model = self.ollama_model
        self.text_model = self.ollama_model
        self.vision_model = "qwen3-vl:8b"
        self.api_key_env = "OLLAMA_API_KEY"
        self.provider_mode = "local_only"
        self.uses_local_gpu = True
        return self


class AgnesConfig(StrictModel):
    """Narrowly scoped public-model configuration for public external OA only."""

    enabled: bool = False
    base_url: str = "https://apihub.agnes-ai.com/v1"
    api_key_env: str = "AGNES_API_KEY"
    model: str = "agnes-2.0-flash"
    timeout_seconds: int = Field(default=180, ge=5, le=600)
    max_tokens: int = Field(default=4096, ge=256, le=16384)
    max_retries: int = Field(default=2, ge=0, le=5)
    max_concurrency: int = Field(default=1, ge=1, le=4)

    @model_validator(mode="after")
    def approved_public_endpoint(self) -> AgnesConfig:
        parsed = urlparse(self.base_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "apihub.agnes-ai.com"
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.query
            or parsed.path.rstrip("/") != "/v1"
        ):
            raise ValueError("agnes.base_url must be the approved Agnes API v1 endpoint")
        if self.api_key_env != "AGNES_API_KEY":
            raise ValueError("agnes.api_key_env must be AGNES_API_KEY")
        if self.model != "agnes-2.0-flash":
            raise ValueError("agnes.model must be agnes-2.0-flash")
        return self


class ProcessingConfig(StrictModel):
    enabled: bool = True
    max_workers: int = 1
    batch_limit: int = 50


class CurationConfig(StrictModel):
    enabled: bool = False
    batch_limit: int = Field(default=10, ge=1, le=100)
    confidence_threshold: float = Field(default=0.75, ge=0.5, le=1.0)
    # Item-level local-Qwen aggregation is deliberately bounded.  Larger
    # source documents are reduced in chunks before this final request.
    max_input_tokens: int = Field(default=6_000, ge=1024, le=8_000)
    cpu_weight: int = 50
    io_class: str = "idle"
    pause_on_backfill_degradation: bool = True


class MarkdownExportConfig(StrictModel):
    enabled: bool = True
    workspace_root: Path = Path("workspace")
    source_markdown_dir: Path = Path("raw/sources/oa")
    preserve_source_tree: bool = True
    filename_mode: str = "append_md"
    write_frontmatter: bool = True
    write_assets: bool = True
    atomic_publish: bool = True
    keep_last_success_on_failure: bool = True
    generate_failure_stub: bool = True

    @field_validator("source_markdown_dir")
    @classmethod
    def safe_source_dir(cls, value: Path) -> Path:
        value = ensure_relative(value, "markdown_export.source_markdown_dir")
        if value.parts and value.parts[0].casefold() == "wiki":
            raise ValueError("Markdown sources must not target workspace/wiki")
        return value

    @field_validator("filename_mode")
    @classmethod
    def append_md_only(cls, value: str) -> str:
        if value != "append_md":
            raise ValueError("markdown_export.filename_mode must be append_md")
        return value


class ConversionConfig(StrictModel):
    incremental: bool = True
    workers: int = Field(default=1, ge=1, le=1)
    force_rebuild: bool = False


class DailyDoneConfig(StrictModel):
    enabled: bool = False
    at_local_time: str = '02:00'
    poll_seconds: int = Field(default=30, ge=5, le=300)

    @field_validator('at_local_time')
    @classmethod
    def valid_time(cls, value: str) -> str:
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
            raise ValueError('daily time must be HH:MM')
        return value


class OnlineAuditConfig(StrictModel):
    item_timeout_seconds: int = Field(default=120, ge=30, le=600)
    download_timeout_seconds: int = Field(default=30, ge=5, le=120)


class PendingCleanupConfig(StrictModel):
    """Retention policy for short-lived pending (待办) notification data (plan-0807-1 §6.5).

    Pending items are not permanent knowledge assets. Once Feishu confirms a
    successful delivery the business payload (body, opinion text, page snapshots,
    temporary attachments, summaries) is erased, leaving only the minimal ledger
    required to prevent duplicate notifications.
    """

    auto_cleanup_after_success: bool = True
    cleanup_delay_hours: float = Field(default=0.0, ge=0, le=720)
    failed_retention_days: int = Field(default=30, ge=1, le=3650)
    keep_summary_body: bool = False
    keep_page_snapshot: bool = False
    keep_temp_attachments: bool = False
    allow_force_cleanup: bool = True


class WebConfig(StrictModel):
    host: str = "127.0.0.1"
    port: int = Field(default=2567, ge=1024, le=65535)
    require_auth: bool = Field(default=False, description="Gate /api/* behind a one-time bootstrap token")

    @field_validator("host")
    @classmethod
    def loopback_only(cls, value: str) -> str:
        if value not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("web.host must be a loopback address")
        return value


class Settings(StrictModel):
    classification_private_dir: Path | None = None
    app: AppConfig = AppConfig()
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    browser: BrowserConfig = BrowserConfig()
    collector: CollectorConfig = CollectorConfig()
    storage: StorageConfig = StorageConfig()
    archive: ArchiveConfig = ArchiveConfig()
    parser: ParserConfig = ParserConfig()
    mineru: MineruConfig = MineruConfig()
    feishu: FeishuConfig = FeishuConfig()
    llm: LlmConfig = LlmConfig()
    pending_proxy: PendingProxyConfig = PendingProxyConfig()
    agnes: AgnesConfig = AgnesConfig()
    processing: ProcessingConfig = ProcessingConfig()
    curation: CurationConfig = CurationConfig()
    markdown_export: MarkdownExportConfig = MarkdownExportConfig()
    conversion: ConversionConfig = ConversionConfig()
    daily_done: DailyDoneConfig = DailyDoneConfig()
    online_audit: OnlineAuditConfig = OnlineAuditConfig()
    pending_cleanup: PendingCleanupConfig = PendingCleanupConfig()
    web: WebConfig = WebConfig()

    @field_validator("classification_private_dir")
    @classmethod
    def absolute_classification_private_dir(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        expanded = value.expanduser()
        if not expanded.is_absolute():
            raise ValueError("classification_private_dir must be an absolute local path")
        # Preserve a final symlink for the private loader's fail-closed check.
        # abspath normalizes the absolute spelling without dereferencing it.
        return Path(os.path.abspath(expanded))

    @model_validator(mode="after")
    def local_only(self) -> Settings:
        if self.app.privacy_mode != "local_only":
            raise ValueError("privacy_mode must be local_only")
        for name, root in (("runtime.state_root", self.state_root), ("runtime.cache_root", self.cache_root)):
            try:
                root.relative_to(self.data_root)
            except ValueError:
                continue
            raise ValueError(f"{name} must be outside app.data_root")
        if self.markdown_root == self.archive_root:
            raise ValueError("Markdown output must not target the raw archive")
        return self

    @property
    def data_root(self) -> Path:
        return self.app.data_root.expanduser().resolve()

    @property
    def database_path(self) -> Path:
        return (self.state_root / self.storage.sqlite_path).resolve()

    @property
    def state_root(self) -> Path:
        return self.runtime.state_root

    @property
    def cache_root(self) -> Path:
        return self.runtime.cache_root

    @property
    def runtime_root(self) -> Path:
        return self.state_root / "runtime"

    @property
    def browser_profile_path(self) -> Path:
        return (self.cache_root / self.browser.user_data_dir).resolve()

    @property
    def parse_work_root(self) -> Path:
        return self.cache_root / "work"

    @property
    def originals_root(self) -> Path:
        return self.data_root / "originals"

    @property
    def archive_root(self) -> Path:
        return self.originals_root

    @property
    def workspace_root(self) -> Path:
        return self.markdown_root

    @property
    def markdown_root(self) -> Path:
        return self.data_root / "markdown"


def ensure_relative(value: Path, field: str) -> Path:
    if value.is_absolute() or value.anchor or ".." in value.parts or re.match(r"^[A-Za-z]:[\\/]", str(value)):
        raise ValueError(f"{field} must be a safe relative path")
    return value


def _reject_secrets(value: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in FORBIDDEN_KEYS:
                raise ValueError(f"plaintext credential key is forbidden: {'.'.join((*path, str(key)))}")
            _reject_secrets(child, (*path, str(key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _reject_secrets(child, (*path, str(index)))


def load_settings(path: Path | None = None) -> Settings:
    raw: dict[str, Any] = {}
    if path:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ValueError("configuration root must be a mapping")
        raw = loaded
    # Older local configuration files may still contain inactive fields from
    # the removed remote-provider UI. Ignore those names only; selecting the
    # old provider itself still fails LlmConfig validation.
    llm_raw = raw.get("llm")
    if isinstance(llm_raw, dict):
        llm_raw.pop("agnes_base_url", None)
        llm_raw.pop("agnes_model", None)
    _reject_secrets(raw)
    # Read on each load so edits take effect for the next collection operation.
    # Do not populate os.environ: that would retain stale values in the worker.
    env_path = path.resolve().parent / ".env" if path else Path.cwd() / ".env"
    local_env = dotenv_values(env_path, encoding="utf-8-sig", interpolate=False) if env_path.is_file() else {}
    for variable, field in {
        "OA_BASE_URL": "base_url", "OA_CONTEXT_PATH": "context_path",
        "OA_LOGIN_PATH": "login_path", "OA_DONE_LIST_PATH": "done_list_path",
    }.items():
        # Magika loads .env into os.environ during import. The file is the
        # authoritative local connection config, so prefer its current value.
        value = local_env[variable] if variable in local_env else os.getenv(variable)
        if value:
            raw.setdefault("browser", {})[field] = value.strip()
    from urllib.parse import urlsplit
    connection = raw.get("browser", {})
    if connection.get("base_url"):
        origin = urlsplit(connection["base_url"])
        if origin.scheme not in {"http", "https"} or not origin.hostname or origin.username or origin.password or origin.path not in {"", "/"} or origin.query or origin.fragment:
            raise ValueError("OA_BASE_URL must contain only the HTTP(S) origin")
    for field in ("context_path", "login_path", "done_list_path"):
        value = connection.get(field)
        if value and (not value.startswith("/") or value.startswith("//") or "\\" in value):
            raise ValueError(f"browser.{field} must be a local application path")
    env_root = os.getenv("OA_APP__DATA_ROOT")
    if env_root:
        raw.setdefault("app", {})["data_root"] = env_root
    env_db = os.getenv("OA_STORAGE__SQLITE_PATH")
    if env_db:
        raw.setdefault("storage", {})["sqlite_path"] = env_db
    env_web_host = os.getenv("OA_WEB__HOST")
    if env_web_host:
        raw.setdefault("web", {})["host"] = env_web_host
    env_web_port = os.getenv("OA_WEB__PORT")
    if env_web_port:
        raw.setdefault("web", {})["port"] = env_web_port
    env_web_require_auth = os.getenv("OA_WEB__REQUIRE_AUTH")
    if env_web_require_auth:
        raw.setdefault("web", {})["require_auth"] = env_web_require_auth.strip().lower() in {"1", "true", "yes", "on"}
    env_classification_private_dir = os.getenv("OA_CLASSIFICATION_PRIVATE_DIR")
    if env_classification_private_dir:
        raw["classification_private_dir"] = env_classification_private_dir
    settings = Settings.model_validate(raw)
    key_name = settings.pending_proxy.api_key_env
    if key_name in local_env:
        settings.pending_proxy._local_key = SecretStr(local_env[key_name] or '')
    # A machine-local enable switch lets an existing long-running worker keep
    # reading its older strict YAML schema until a normal restart. The daily
    # coordinator is independent and uses the latest settings loader.
    daily_override = settings.runtime_root / 'daily-done-settings.json'
    if daily_override.is_file():
        import json
        overrides=json.loads(daily_override.read_text(encoding='utf8'))
        settings.daily_done=DailyDoneConfig.model_validate({**settings.daily_done.model_dump(),**overrides})
    return settings
