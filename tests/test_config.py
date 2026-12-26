"""Tests for configuration system."""

import os
import stat
import tempfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from aw_coach.cli import main


def test_default_config_no_file():
    """Config loads with all defaults when no TOML file exists."""
    from aw_coach.config import Config, load_config

    config = load_config(config_path=Path("/nonexistent/path.toml"))
    assert isinstance(config, Config)
    assert config.ai.backend == "hybrid"
    assert config.ai.max_remote_classifications_per_hour == 8
    assert config.cost.monthly_budget_usd == 2.86
    assert config.analysis.deep_work_threshold_minutes == 15
    assert config.report.daily_report_time == "21:00"
    assert config.report.daily_report_finalize_time == "09:00"
    assert config.analysis.live_activity_freshness_seconds == 120
    assert config.analysis.heartbeat_gap_tolerance_seconds == 10
    assert config.report.delivery.instant_summary == "notify"
    assert config.report.delivery.daily_report == "notify"
    assert config.report.delivery.medium_signal == "inbox"
    assert config.report.llm_timeout_seconds == 90
    assert "summary" in config.report.notification_budget_exempt_kinds
    assert config.report.hourly_backfill_hours == 168
    assert config.context_capture.enabled is True
    assert config.context_capture.command_args_mode == "summary"
    assert config.screenshot.enabled is True
    assert config.screenshot.consent_granted is False
    assert config.screenshot.interval_minutes == 10
    assert config.screenshot.max_per_hour == 6
    assert config.screenshot.max_per_day == 72
    assert config.screenshot.min_diff_ratio == 0.02
    assert config.screenshot.environment.source == "auto"
    assert config.screenshot.environment.display == ""
    assert config.screenshot.environment.xauthority == ""
    assert config.screenshot.environment.refresh_seconds == 30
    assert config.vision.enabled is False
    assert config.vision.api_key == ""
    assert config.vision.provider == "openai_compatible"
    assert config.vision.timeout_seconds == 90
    assert config.vision.interval_minutes == 10
    assert config.vision.max_per_hour == 6
    assert config.vision.max_per_day == 72
    assert config.vision.allow_unpriced is False
    assert config.vision.estimated_input_tokens == 8192


def test_partial_config_merges_with_defaults():
    """A partial TOML only overrides specified keys, rest stays default."""
    from aw_coach.config import load_config

    toml_content = """
[ai]
backend = "hybrid"

[cost]
monthly_budget_usd = 10.0
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
        f.write(toml_content)
        f.flush()
        config = load_config(config_path=Path(f.name))

    os.unlink(f.name)

    assert config.ai.backend == "hybrid"
    assert config.cost.monthly_budget_usd == 10.0
    # Defaults preserved
    assert config.analysis.deep_work_threshold_minutes == 15
    assert config.report.daily_report_time == "21:00"


def test_screenshot_environment_config_loads(tmp_path):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        """
[screenshot.environment]
source = "explicit"
display = ":7"
xauthority = "/run/user/1000/custom.Xauthority"
refresh_seconds = 45
""",
        encoding="utf-8",
    )

    environment = load_config(path).screenshot.environment

    assert environment.source == "explicit"
    assert environment.display == ":7"
    assert environment.xauthority == "/run/user/1000/custom.Xauthority"
    assert environment.refresh_seconds == 45


@pytest.mark.parametrize(
    "body",
    [
        '[screenshot.environment]\nsource = "unknown"\n',
        "[screenshot.environment]\nrefresh_seconds = 1\n",
    ],
)
def test_invalid_screenshot_environment_config_raises(tmp_path, body):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError):
        load_config(path)


def test_full_config_loads():
    """A complete TOML file loads without error."""
    from aw_coach.config import load_config

    toml_content = """
[analysis]
deep_work_threshold_minutes = 30
distraction_apps = ["youtube", "tiktok"]
social_apps = ["wechat"]
work_hours_start = "10:00"
work_hours_end = "19:00"
work_days = [1, 2, 3, 4, 5]

[report]
daily_report_time = "22:00"
instant_summary_interval_hours = 3
notification_method = "cli_only"
notification_budget_exempt_kinds = ["daily_report"]
hourly_backfill_hours = 48
llm_timeout_seconds = 45

[report.delivery]
instant_summary = "both"
daily_report = "inbox"
medium_signal = "notify"

[ai]
backend = "openai"

[cost]
monthly_budget_usd = 20.0
alert_thresholds = [0.5, 0.9]

[context_capture]
enabled = true
interval_seconds = 30
command_args_mode = "off"
capture_cwd = false

[vision]
enabled = true
interval_minutes = 15
max_per_hour = 4
max_per_day = 32
min_confidence = 0.65
allow_unpriced = true
estimated_input_tokens = 4096
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
        f.write(toml_content)
        f.flush()
        config = load_config(config_path=Path(f.name))

    os.unlink(f.name)

    assert config.analysis.deep_work_threshold_minutes == 30
    assert config.analysis.distraction_apps == ["youtube", "tiktok"]
    assert config.report.daily_report_time == "22:00"
    assert config.report.llm_timeout_seconds == 45
    assert config.report.notification_budget_exempt_kinds == ["daily_report"]
    assert config.report.hourly_backfill_hours == 48
    assert config.report.delivery.instant_summary == "both"
    assert config.report.delivery.daily_report == "inbox"
    assert config.report.delivery.medium_signal == "notify"
    assert config.ai.backend == "openai"
    assert config.cost.monthly_budget_usd == 20.0
    assert config.context_capture.interval_seconds == 30
    assert config.context_capture.command_args_mode == "off"
    assert config.context_capture.capture_cwd is False
    assert config.vision.interval_minutes == 15
    assert config.vision.max_per_hour == 4
    assert config.vision.max_per_day == 32
    assert config.vision.min_confidence == 0.65
    assert config.vision.allow_unpriced is True
    assert config.vision.estimated_input_tokens == 4096


def test_invalid_backend_raises():
    """Invalid backend value should raise a validation error."""
    from aw_coach.config import load_config

    toml_content = """
[ai]
backend = "invalid_backend"
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
        f.write(toml_content)
        f.flush()
        with pytest.raises(ValueError):
            load_config(config_path=Path(f.name))

    os.unlink(f.name)


def test_invalid_delivery_channel_raises():
    """Invalid delivery channel value should raise a validation error."""
    from aw_coach.config import load_config

    toml_content = """
[report.delivery]
instant_summary = "desktop"
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
        f.write(toml_content)
        f.flush()
        with pytest.raises(ValueError):
            load_config(config_path=Path(f.name))

    os.unlink(f.name)


def test_config_env_var_expansion():
    """Environment variables in api_key should be expandable."""
    from aw_coach.config import load_config

    os.environ["TEST_AW_COACH_KEY"] = "sk-test-123"
    toml_content = """
[ai]
backend = "openai"

[ai.openai]
api_key = "${TEST_AW_COACH_KEY}"
model = "gpt-4o-mini"
"""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
        f.write(toml_content)
        f.flush()
        config = load_config(config_path=Path(f.name))

    os.unlink(f.name)
    del os.environ["TEST_AW_COACH_KEY"]

    assert config.ai.openai.api_key == "sk-test-123"


def test_config_data_paths():
    """Config should provide correct data directory paths."""
    from aw_coach.config import Config

    config = Config()
    assert config.data_dir.name == "aw-watcher-ai-coach"
    assert config.reports_dir.name == "reports"
    assert config.db_path.name == "aw-coach.db"


@pytest.mark.parametrize(
    ("table", "key", "value"),
    [
        ("analysis", "work_hours_start", '"9:00"'),
        ("analysis", "deep_work_threshold_minutes", "0"),
        ("report", "llm_timeout_seconds", "-1"),
        ("report", "instant_summary_interval_hours", "0"),
        ("context_capture", "interval_seconds", "0"),
        ("cost", "monthly_budget_usd", "-0.01"),
    ],
)
def test_invalid_times_and_numeric_ranges_raise(tmp_path, table, key, value):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(f"[{table}]\n{key} = {value}\n", encoding="utf-8")

    with pytest.raises(ValueError):
        load_config(path)


def test_missing_env_disables_hybrid_remote_key(monkeypatch, tmp_path):
    from aw_coach.config import load_config

    monkeypatch.delenv("MISSING_AW_COACH_KEY", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        '[ai]\nbackend = "hybrid"\n[ai.openai]\n'
        'api_key = "${MISSING_AW_COACH_KEY}"\n',
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.ai.openai.api_key == ""
    assert config.missing_env_vars == ["MISSING_AW_COACH_KEY"]


def test_missing_env_is_error_for_explicit_openai(monkeypatch, tmp_path):
    from aw_coach.config import load_config

    monkeypatch.delenv("MISSING_AW_COACH_KEY", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        '[ai]\nbackend = "openai"\n[ai.openai]\n'
        'api_key = "${MISSING_AW_COACH_KEY}"\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="MISSING_AW_COACH_KEY"):
        load_config(path)


def test_expired_daily_task_override_is_ignored(tmp_path):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[tasks]\nuser_task_id = "user:old"\nuser_task_label = "Old goal"\n'
        'user_task_date = "2020-01-01"\n',
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.tasks.user_task_id == ""
    assert config.tasks.user_task_label == ""


@pytest.mark.skipif(os.name == "nt", reason="Unix permission bits are not supported on Windows")
def test_existing_config_permissions_are_restricted(tmp_path):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text('[ai]\nbackend = "hybrid"\n', encoding="utf-8")
    path.chmod(0o644)

    load_config(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_config_load_continues_when_chmod_is_unsupported(
    tmp_path, monkeypatch, caplog
):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text('[ai]\nbackend = "hybrid"\n', encoding="utf-8")

    def fail_chmod(self, mode):
        raise OSError("chmod unsupported")

    monkeypatch.setattr(Path, "chmod", fail_chmod)
    monkeypatch.setattr("aw_coach.private_permissions._is_windows", lambda: False)

    config = load_config(path)

    assert config.ai.backend == "hybrid"
    assert "Could not set config permissions" in caplog.text


def test_legacy_vision_cadence_moves_to_local_screenshot_config(tmp_path):
    from aw_coach.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[vision]\ninterval_minutes = 5\nmax_per_hour = 9\nmax_per_day = 90\n",
        encoding="utf-8",
    )

    config = load_config(path)

    assert config.screenshot.interval_minutes == 5
    assert config.screenshot.max_per_hour == 9
    assert config.screenshot.max_per_day == 90
    assert config.screenshot.consent_granted is False


def test_privacy_cli_records_and_revokes_versioned_consent(tmp_path, monkeypatch):
    from aw_coach.config import CURRENT_SCREENSHOT_CONSENT_VERSION, load_config

    path = tmp_path / "config.toml"
    monkeypatch.setattr("aw_coach.cli.DEFAULT_CONFIG_PATH", path)
    runner = CliRunner()

    accepted = runner.invoke(main, ["privacy", "review", "--accept"])
    assert accepted.exit_code == 0
    config = load_config(path)
    assert config.screenshot.enabled is True
    assert config.screenshot.consent_version == CURRENT_SCREENSHOT_CONSENT_VERSION

    revoked = runner.invoke(main, ["privacy", "revoke"])
    assert revoked.exit_code == 0
    config = load_config(path)
    assert config.screenshot.enabled is False
    assert config.screenshot.consent_granted is False
