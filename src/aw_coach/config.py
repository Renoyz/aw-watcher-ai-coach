"""Configuration loading and validation."""

from __future__ import annotations

import logging
import math
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Set

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

from pydantic import BaseModel, PrivateAttr, field_validator

from aw_coach.private_permissions import ensure_private_path

VALID_BACKENDS = ("rule_only", "openai", "hybrid")
VALID_DELIVERY_CHANNELS = ("notify", "inbox", "both", "off")
VALID_COMMAND_ARGS_MODES = ("off", "summary", "full")
VALID_NOTIFICATION_METHODS = ("both", "desktop", "cli_only")
VALID_SCREENSHOT_ENVIRONMENT_SOURCES = (
    "auto",
    "process",
    "systemd",
    "explicit",
)
CURRENT_SCREENSHOT_CONSENT_VERSION = 1

logger = logging.getLogger(__name__)

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_ENV_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

DEFAULT_CONFIG_PATH = Path("~/.config/activitywatch/aw-watcher-ai-coach.toml").expanduser()
DEFAULT_DATA_DIR = Path("~/.local/share/activitywatch/aw-watcher-ai-coach").expanduser()


class AnalysisConfig(BaseModel):
    deep_work_threshold_minutes: int = 15
    live_activity_freshness_seconds: int = 120
    heartbeat_gap_tolerance_seconds: int = 10
    distraction_apps: List[str] = [
        "youtube", "bilibili", "twitter", "reddit", "tiktok"
    ]
    social_apps: List[str] = ["wechat", "qq", "slack", "telegram", "discord"]
    work_hours_start: str = "09:00"
    work_hours_end: str = "18:00"
    work_days: List[int] = [1, 2, 3, 4, 5]
    restrict_to_work_schedule: bool = False

    @field_validator("deep_work_threshold_minutes")
    @classmethod
    def validate_positive_threshold(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("deep_work_threshold_minutes must be greater than 0")
        return v

    @field_validator("live_activity_freshness_seconds")
    @classmethod
    def validate_live_activity_freshness(cls, v: int) -> int:
        if v < 30 or v > 600:
            raise ValueError("live_activity_freshness_seconds must be between 30 and 600")
        return v

    @field_validator("heartbeat_gap_tolerance_seconds")
    @classmethod
    def validate_heartbeat_gap_tolerance(cls, v: int) -> int:
        if v < 0 or v > 60:
            raise ValueError("heartbeat_gap_tolerance_seconds must be between 0 and 60")
        return v

    @field_validator("work_hours_start", "work_hours_end")
    @classmethod
    def validate_work_time(cls, v: str) -> str:
        return _validate_time(v)

    @field_validator("work_days")
    @classmethod
    def validate_work_days(cls, v: List[int]) -> List[int]:
        if len(v) != len(set(v)) or any(day < 1 or day > 7 for day in v):
            raise ValueError("work_days must contain unique ISO weekdays from 1 to 7")
        return v


class PolicyConfig(BaseModel):
    quiet_hours_enabled: bool = True
    quiet_hours_start: str = "22:00"
    quiet_hours_end: str = "08:00"

    @field_validator("quiet_hours_start", "quiet_hours_end")
    @classmethod
    def validate_quiet_time(cls, v: str) -> str:
        return _validate_time(v)


class DeliveryConfig(BaseModel):
    instant_summary: str = "notify"
    daily_report: str = "notify"
    morning_brief: str = "inbox"
    high_severity_signal: str = "notify"
    medium_signal: str = "inbox"
    task_confirm: str = "inbox"
    task_confirm_min_minutes: int = 10
    task_confirm_daily_limit: int = 3

    @field_validator(
        "instant_summary",
        "daily_report",
        "morning_brief",
        "high_severity_signal",
        "medium_signal",
        "task_confirm",
    )
    @classmethod
    def validate_channel(cls, v: str) -> str:
        if v not in VALID_DELIVERY_CHANNELS:
            raise ValueError(
                f"Invalid delivery channel '{v}'. Must be one of: "
                f"{VALID_DELIVERY_CHANNELS}"
            )
        return v

    @field_validator("task_confirm_min_minutes")
    @classmethod
    def validate_confirm_minutes(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("task_confirm_min_minutes must be greater than 0")
        return v

    @field_validator("task_confirm_daily_limit")
    @classmethod
    def validate_confirm_limit(cls, v: int) -> int:
        if v < 0:
            raise ValueError("task_confirm_daily_limit must not be negative")
        return v


class ReportConfig(BaseModel):
    daily_report_time: str = "21:00"
    daily_report_finalize_time: str = "09:00"
    morning_brief_time: str = "09:00"
    instant_summary_interval_hours: int = 2
    notification_method: str = "both"
    daily_notification_budget: int = 4
    notification_budget_exempt_kinds: List[str] = [
        "summary",
        "daily_report",
        "morning_brief",
    ]
    notification_cooldown_seconds: int = 600
    hourly_backfill_hours: int = 168
    llm_timeout_seconds: int = 90
    background_ai_summary: bool = False
    silent_if_effective_hours_below: float = 0.5
    always_notify_signals: List[str] = ["stuck", "search_loop", "death_loop"]
    delivery: DeliveryConfig = DeliveryConfig()

    @field_validator(
        "daily_report_time", "daily_report_finalize_time", "morning_brief_time"
    )
    @classmethod
    def validate_report_time(cls, v: str) -> str:
        return _validate_time(v)

    @field_validator("notification_method")
    @classmethod
    def validate_notification_method(cls, v: str) -> str:
        if v not in VALID_NOTIFICATION_METHODS:
            raise ValueError(
                f"Invalid notification_method '{v}'. Must be one of: "
                f"{VALID_NOTIFICATION_METHODS}"
            )
        return v

    @field_validator("instant_summary_interval_hours", "llm_timeout_seconds")
    @classmethod
    def validate_positive_number(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("value must be greater than 0")
        return v

    @field_validator(
        "daily_notification_budget",
        "notification_cooldown_seconds",
        "hourly_backfill_hours",
    )
    @classmethod
    def validate_non_negative_number(cls, v: int) -> int:
        if v < 0:
            raise ValueError("value must not be negative")
        return v

    @field_validator("silent_if_effective_hours_below")
    @classmethod
    def validate_non_negative_hours(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError("silent_if_effective_hours_below must not be negative")
        return v


class TasksConfig(BaseModel):
    enabled: bool = True
    project_roots: List[str] = []
    aliases: Dict[str, str] = {}
    branch_patterns: List[str] = ["feat/*", "fix/*", "issue-*"]
    # Directory names too generic to act as a project identity (e.g. ~/build).
    generic_dirs: List[str] = [
        "build", "src", "doc", "docs", "log", "logs", "out", "dist", "tmp",
        "config", "sys", "download", "downloads", "下载",
    ]
    # Medium-strength candidates must persist this long (slice seconds)
    # before a task switch is confirmed.
    switch_confirm_seconds: int = 75
    user_task_label: str = ""
    user_task_id: str = ""
    # Set by ``aw-coach task set``. Empty keeps backwards-compatible persistent
    # overrides created directly through config files.
    user_task_date: str = ""

    @field_validator("user_task_date")
    @classmethod
    def validate_user_task_date(cls, v: str) -> str:
        if v:
            try:
                date.fromisoformat(v)
            except ValueError as e:
                raise ValueError("user_task_date must use YYYY-MM-DD") from e
        return v


class ContextCaptureConfig(BaseModel):
    enabled: bool = True
    interval_seconds: int = 60
    command_args_mode: str = "summary"
    capture_cwd: bool = True
    capture_git: bool = True

    @field_validator("command_args_mode")
    @classmethod
    def validate_command_args_mode(cls, v: str) -> str:
        if v not in VALID_COMMAND_ARGS_MODES:
            raise ValueError(
                f"Invalid command_args_mode '{v}'. Must be one of: "
                f"{VALID_COMMAND_ARGS_MODES}"
            )
        return v

    @field_validator("interval_seconds")
    @classmethod
    def validate_interval(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("interval_seconds must be greater than 0")
        return v


class CronJobConfig(BaseModel):
    schedule: str = "every 4h"
    template: str = "work_progress"
    delivery: str = "inbox"


class OpenAIConfig(BaseModel):
    """OpenAI-compatible API config. Also works for DeepSeek:
    base_url = "https://api.deepseek.com/v1", model = "deepseek-v4-flash"
    (deepseek-chat / deepseek-reasoner are deprecated on 2026-07-24)
    """

    api_key: str = ""
    model: str = "deepseek-v4-flash"
    base_url: str = "https://api.deepseek.com/v1"


class LocalLLMConfig(BaseModel):
    provider: str = "ollama"
    base_url: str = "http://localhost:11434"
    model: str = "llama3"


class AIConfig(BaseModel):
    backend: str = "hybrid"
    max_remote_classifications_per_hour: int = 8
    openai: OpenAIConfig = OpenAIConfig()
    local: LocalLLMConfig = LocalLLMConfig()

    @field_validator("backend")
    @classmethod
    def validate_backend(cls, v: str) -> str:
        if v not in VALID_BACKENDS:
            raise ValueError(f"Invalid backend '{v}'. Must be one of: {VALID_BACKENDS}")
        return v

    @field_validator("max_remote_classifications_per_hour")
    @classmethod
    def validate_remote_classification_limit(cls, v: int) -> int:
        if v < 0 or v > 64:
            raise ValueError("max_remote_classifications_per_hour must be between 0 and 64")
        return v


class ModelPricing(BaseModel):
    input_per_million: float
    output_per_million: float

    @field_validator("input_per_million", "output_per_million")
    @classmethod
    def validate_price(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError("model prices must be finite and non-negative")
        return v


class CostConfig(BaseModel):
    monthly_budget_usd: float = 2.86  # ~¥20/month at 2026-06 exchange rate
    alert_thresholds: List[float] = [0.5, 0.8, 1.0]
    model_pricing: Dict[str, ModelPricing] = {}

    @field_validator("monthly_budget_usd")
    @classmethod
    def validate_budget(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0:
            raise ValueError("monthly_budget_usd must not be negative")
        return v

    @field_validator("alert_thresholds")
    @classmethod
    def validate_alert_thresholds(cls, v: List[float]) -> List[float]:
        if any(
            not math.isfinite(threshold) or threshold < 0 or threshold > 1
            for threshold in v
        ):
            raise ValueError("alert_thresholds must be between 0 and 1")
        if v != sorted(v):
            raise ValueError("alert_thresholds must be sorted")
        return v


class ScreenshotEnvironmentConfig(BaseModel):
    """How the screenshot worker obtains its graphical-session environment."""

    source: str = "auto"
    display: str = ""
    xauthority: str = ""
    refresh_seconds: int = 30

    @field_validator("source")
    @classmethod
    def validate_source(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in VALID_SCREENSHOT_ENVIRONMENT_SOURCES:
            allowed = ", ".join(VALID_SCREENSHOT_ENVIRONMENT_SOURCES)
            raise ValueError(f"screenshot.environment.source must be one of: {allowed}")
        return normalized

    @field_validator("display", "xauthority")
    @classmethod
    def validate_environment_value(cls, value: str) -> str:
        if "\x00" in value or "\n" in value or "\r" in value:
            raise ValueError("screenshot environment values must be single-line strings")
        return value.strip()

    @field_validator("refresh_seconds")
    @classmethod
    def validate_refresh_seconds(cls, value: int) -> int:
        if value < 5 or value > 600:
            raise ValueError(
                "screenshot.environment.refresh_seconds must be between 5 and 600"
            )
        return value


class ScreenshotConfig(BaseModel):
    # Capture is a useful local signal, but it is always additionally gated by
    # an explicit, versioned privacy consent.  New defaults therefore never
    # cause an upgrade to begin capturing silently.
    enabled: bool = True
    consent_version: int = 0
    retention_hours: int = 0
    interval_minutes: int = 10
    max_per_hour: int = 6
    max_per_day: int = 72
    min_diff_ratio: float = 0.02
    blocklist_apps: List[str] = ["1password", "keepass", "bank", "password"]
    environment: ScreenshotEnvironmentConfig = ScreenshotEnvironmentConfig()

    @field_validator("retention_hours")
    @classmethod
    def validate_retention(cls, v: int) -> int:
        if v < 0:
            raise ValueError("retention_hours must not be negative")
        return v

    @field_validator("consent_version", "max_per_hour", "max_per_day")
    @classmethod
    def validate_non_negative_number(cls, v: int) -> int:
        if v < 0:
            raise ValueError("value must not be negative")
        return v

    @field_validator("interval_minutes")
    @classmethod
    def validate_interval(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("interval_minutes must be greater than 0")
        return v

    @field_validator("min_diff_ratio")
    @classmethod
    def validate_diff_ratio(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0 or v > 1:
            raise ValueError("min_diff_ratio must be between 0 and 1")
        return v

    @property
    def consent_granted(self) -> bool:
        return self.consent_version == CURRENT_SCREENSHOT_CONSENT_VERSION


class VisionConfig(BaseModel):
    enabled: bool = False
    provider: str = "openai_compatible"
    api_key: str = ""
    base_url: str = "https://api.moonshot.cn/v1"
    model: str = "kimi-k2.7-code"
    timeout_seconds: int = 90
    max_tokens: int = 4096
    temperature: float = 0.1
    interval_minutes: int = 10
    max_per_hour: int = 6
    max_per_day: int = 72
    min_confidence: float = 0.55
    allow_unpriced: bool = False
    estimated_input_tokens: int = 8192

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, v: str) -> str:
        if v != "openai_compatible":
            raise ValueError("vision.provider must be 'openai_compatible'")
        return v

    @field_validator(
        "timeout_seconds",
        "max_tokens",
        "interval_minutes",
        "estimated_input_tokens",
    )
    @classmethod
    def validate_positive_number(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("value must be greater than 0")
        return v

    @field_validator("max_per_hour", "max_per_day")
    @classmethod
    def validate_capture_limit(cls, v: int) -> int:
        if v < 0:
            raise ValueError("capture limit must not be negative")
        return v

    @field_validator("temperature")
    @classmethod
    def validate_temperature(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0 or v > 2:
            raise ValueError("vision.temperature must be between 0 and 2")
        return v

    @field_validator("min_confidence")
    @classmethod
    def validate_min_confidence(cls, v: float) -> float:
        if not math.isfinite(v) or v < 0 or v > 1:
            raise ValueError("vision.min_confidence must be between 0 and 1")
        return v


class Config(BaseModel):
    analysis: AnalysisConfig = AnalysisConfig()
    report: ReportConfig = ReportConfig()
    policy: PolicyConfig = PolicyConfig()
    tasks: TasksConfig = TasksConfig()
    cron_jobs: List["CronJobConfig"] = []
    ai: AIConfig = AIConfig()
    cost: CostConfig = CostConfig()
    screenshot: ScreenshotConfig = ScreenshotConfig()
    vision: VisionConfig = VisionConfig()
    context_capture: ContextCaptureConfig = ContextCaptureConfig()
    _missing_env_vars: List[str] = PrivateAttr(default_factory=list)
    _source_path: Optional[Path] = PrivateAttr(default=None)

    @property
    def data_dir(self) -> Path:
        return DEFAULT_DATA_DIR

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "aw-coach.db"

    @property
    def missing_env_vars(self) -> List[str]:
        """Environment references that were unset while loading this config."""
        return list(self._missing_env_vars)

    @property
    def source_path(self) -> Optional[Path]:
        return self._source_path


def _validate_time(value: str) -> str:
    if not _TIME_RE.fullmatch(value):
        raise ValueError("time must use 24-hour HH:MM format")
    return value


def _expand_env_vars(value: str, missing: Optional[Set[str]] = None) -> str:
    match = _ENV_RE.fullmatch(value)
    if match:
        env_name = match.group(1)
        resolved = os.environ.get(env_name)
        if resolved is None:
            if missing is not None:
                missing.add(env_name)
            return ""
        return resolved
    return value


def _expand_env_in_dict(
    d: Dict[str, object], missing: Optional[Set[str]] = None
) -> Dict[str, object]:
    result: Dict[str, object] = {}
    for k, v in d.items():
        if isinstance(v, str):
            result[k] = _expand_env_vars(v, missing)
        elif isinstance(v, dict):
            result[k] = _expand_env_in_dict(v, missing)
        elif isinstance(v, list):
            result[k] = [
                _expand_env_in_dict(item, missing)
                if isinstance(item, dict)
                else _expand_env_vars(item, missing)
                if isinstance(item, str)
                else item
                for item in v
            ]
        else:
            result[k] = v
    return result


def _enforce_private_config_mode(path: Path) -> None:
    status = ensure_private_path(path)
    if not status.ok:
        logger.warning(
            "Could not set config permissions for %s: %s", path, status.detail
        )


def load_config(config_path: Optional[Path] = None, *, readonly: bool = False) -> Config:
    path = config_path or DEFAULT_CONFIG_PATH

    if not path.exists():
        config = Config()
        config._source_path = path
        return config

    if not readonly:
        _enforce_private_config_mode(path)
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    finally:
        if not readonly:
            _enforce_private_config_mode(path)

    remote_missing: Set[str] = set()
    # Screenshot scheduling used to live under ``vision``.  Keep old user
    # values effective while making local capture independent of remote vision.
    raw_screenshot = raw.get("screenshot")
    raw_vision = raw.get("vision")
    if not isinstance(raw_screenshot, dict):
        raw_screenshot = {}
        raw["screenshot"] = raw_screenshot
    if isinstance(raw_vision, dict):
        for key in ("interval_minutes", "max_per_hour", "max_per_day"):
            if key not in raw_screenshot and key in raw_vision:
                raw_screenshot[key] = raw_vision[key]

    raw_ai = raw.get("ai")
    raw_openai = raw_ai.get("openai") if isinstance(raw_ai, dict) else None
    if isinstance(raw_openai, dict):
        _expand_env_in_dict(raw_openai, remote_missing)

    missing: Set[str] = set()
    raw = _expand_env_in_dict(raw, missing)
    ai_raw = raw.get("ai")
    backend = (
        str(ai_raw.get("backend") or "hybrid")
        if isinstance(ai_raw, dict)
        else "hybrid"
    )
    if remote_missing and backend == "openai" and not readonly:
        names = ", ".join(sorted(remote_missing))
        raise ValueError(f"OpenAI backend requires environment variable(s): {names}")
    if remote_missing and backend == "hybrid" and isinstance(ai_raw, dict):
        openai_raw = ai_raw.get("openai")
        if isinstance(openai_raw, dict):
            openai_raw["api_key"] = ""

    config = Config.model_validate(raw)
    config._missing_env_vars = sorted(missing)
    config._source_path = path
    if config.tasks.user_task_date and config.tasks.user_task_date != date.today().isoformat():
        config.tasks.user_task_id = ""
        config.tasks.user_task_label = ""
    if remote_missing:
        logger.warning(
            "Missing environment variable(s) %s; remote AI is disabled and hybrid "
            "mode will use its local rule fallback.",
            ", ".join(sorted(remote_missing)),
        )
    elif missing:
        logger.warning(
            "Missing environment variable(s) %s; affected config values were left empty.",
            ", ".join(sorted(missing)),
        )
    if config.screenshot.enabled and not config.screenshot.consent_granted:
        logger.warning(
            "Local screenshot sampling is awaiting privacy consent version %s",
            CURRENT_SCREENSHOT_CONSENT_VERSION,
        )
    if config.vision.enabled and not (
        config.screenshot.enabled and config.screenshot.consent_granted
    ):
        logger.warning(
            "vision.enabled=true has no effect until local screenshot consent is active"
        )
    elif config.vision.enabled and not config.vision.api_key:
        logger.warning(
            "Vision is enabled without vision.api_key; screenshot events will be "
            "stored locally with vision_status=no_key"
        )
    return config
